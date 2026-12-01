"""Unit tests for queue factory, worker process/serializer lifecycle, subprocess guards, and rate limits."""

from __future__ import annotations

import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
import redis
from fastapi import HTTPException
from limits import parse
from limits.errors import ConfigurationError
from rq import Queue, SimpleWorker
from rq.job import Job
from rq.serializers import JSONSerializer
from slowapi.errors import RateLimitExceeded
from slowapi.wrappers import Limit
from starlette.requests import Request

from web.backend import jobs as jobs_module
from web.backend import queue as queue_module
from web.backend import rate_limit as rate_limit_module
from web.backend import worker as worker_module
from web.backend.config import WEB_BACKEND_CONFIG
from web.backend.queue import build_enqueue_job_options, get_batch_queue, get_queue
from web.backend.services import session as session_service


@pytest.fixture(autouse=True)
def _reset_queue_and_quota_state() -> Any:
    for fn in (
        session_service.reset_memory_stores,
        queue_module.reset_redis_pool,
        rate_limit_module.reset_redis_pool,
        worker_module.reset_redis_pool,
        rate_limit_module._SAMPLE_QUOTA_COUNTER.clear,
    ):
        fn()
    yield
    for fn in (
        session_service.reset_memory_stores,
        queue_module.reset_redis_pool,
        rate_limit_module.reset_redis_pool,
        worker_module.reset_redis_pool,
        rate_limit_module._SAMPLE_QUOTA_COUNTER.clear,
    ):
        fn()


def _fake_defaults() -> SimpleNamespace:
    return SimpleNamespace(
        redis_url='redis://default/0',
        profile_queue_name='profile-jobs',
        batch_queue_name='batch-jobs',
        job_timeout_seconds=123,
        job_retry_max=0,
        job_retry_intervals_seconds=(30,),
        result_ttl_seconds=86400,
    )


def _round_trip_job_func() -> str:
    """Module-level job function importable by RQ workers."""
    return 'worker-ran'


def _make_request(path: str = '/api/profile/fasta', client_host: str = '198.51.100.7') -> Request:
    return Request({
        'type': 'http',
        'method': 'POST',
        'path': path,
        'headers': [],
        'client': (client_host, 12345),
        'query_string': b'',
        'scheme': 'http',
        'server': ('testserver', 80),
    })


def _dead_pool_for(message: str) -> redis.ConnectionPool:
    class _DeadConn(redis.Connection):
        def connect(self) -> None:
            raise redis.ConnectionError(message)

    return redis.ConnectionPool(connection_class=_DeadConn)


def _wait_for_dead(pids: list[int], timeout: float = 1.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(worker_module._is_process_alive(p) for p in pids):
        time.sleep(0.02)
    for pid in pids:
        assert not worker_module._is_process_alive(pid)


class TestQueueFactoryAndEnqueueOptions:
    """Queue construction, shared pool reset/redaction, and explicit TTL enqueue options."""

    def test_queue_names_shared_pool_reset_and_redacted_errors(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr('web.backend.queue.WEB_BACKEND_CONFIG', SimpleNamespace(defaults=_fake_defaults()))
        monkeypatch.delenv('REDIS_URL', raising=False)
        captured: list[tuple[str, dict[str, Any]]] = []
        created_pools: list[Any] = []

        def _fake_from_url(cls: Any, url: str, **kwargs: Any) -> Any:
            pool = fakeredis.FakeStrictRedis().connection_pool
            captured.append((url, kwargs))
            created_pools.append(pool)
            return pool

        monkeypatch.setattr(redis.ConnectionPool, 'from_url', classmethod(_fake_from_url))

        q1 = get_queue()
        q2 = get_batch_queue()
        assert q1.name == 'profile-jobs' and q2.name == 'batch-jobs'
        assert q1.connection.connection_pool is q2.connection.connection_pool
        assert captured == [('redis://default/0', {'socket_connect_timeout': 2.0, 'socket_timeout': 2.0})]

        queue_module.reset_redis_pool()
        q3 = get_queue()
        assert q3.connection.connection_pool is not q1.connection.connection_pool
        assert len(created_pools) == 2

        queue_module.reset_redis_pool()
        monkeypatch.setenv('REDIS_URL', 'redis://default:queue-secret@127.0.0.1:6379/0')
        monkeypatch.setattr(
            redis.ConnectionPool,
            'from_url',
            classmethod(lambda cls, url, **_kw: (_ for _ in ()).throw(redis.ConnectionError(f'connect failed for {url}'))),
        )
        with caplog.at_level(logging.WARNING, logger='web.backend.queue'):
            with pytest.raises(redis.ConnectionError):
                get_queue()
        assert 'queue-secret' not in caplog.text and '***' in caplog.text

    def test_enqueue_options_track_result_ttl_and_reject_non_positive(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr('web.backend.queue.WEB_BACKEND_CONFIG', SimpleNamespace(defaults=_fake_defaults()))
        for key in ('RESPRO_WEB_JOB_TIMEOUT', 'RESPRO_WEB_JOB_RETRY_MAX', 'RESPRO_WEB_JOB_RETRY_INTERVALS'):
            monkeypatch.delenv(key, raising=False)

        for ttl_val in (86400, 60):
            monkeypatch.setenv('RESPRO_WEB_RESULT_TTL', str(ttl_val))
            opts = build_enqueue_job_options()
            assert opts['ttl'] == ttl_val and opts['result_ttl'] == ttl_val and opts['failure_ttl'] == ttl_val
            assert opts['job_timeout'] == 123

        monkeypatch.setenv('RESPRO_WEB_RESULT_TTL', '0')
        with pytest.raises(ValueError, match='RESPRO_WEB_RESULT_TTL'):
            build_enqueue_job_options()


class TestWorkerBehavior:
    """Worker JSONSerializer, queue draining, separate Redis pool, horse kill escalation, and error redaction."""

    def test_run_worker_uses_json_serializer_drains_queues_and_deduplicates(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert callable(worker_module.run_worker)
        conn = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(worker_module, '_resolve_redis_connection', lambda *_a, **_kw: conn)

        captured: dict[str, Any] = {}
        original_worker = worker_module.Worker

        class _CapturingWorker(original_worker):  # type: ignore[misc, valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                captured['serializer'] = kwargs.get('serializer')
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(worker_module, 'Worker', _CapturingWorker)
        worker_module.run_worker(burst=True)
        assert captured['serializer'] is JSONSerializer
        monkeypatch.undo()

        # Round-trip enqueue -> SimpleWorker execution across distinct profile & batch queues.
        distinct = replace(WEB_BACKEND_CONFIG.defaults, profile_queue_name='q-profile', batch_queue_name='q-batch')
        monkeypatch.setattr(worker_module, 'WEB_BACKEND_CONFIG', SimpleNamespace(defaults=distinct))
        j1 = Queue('q-profile', connection=conn, serializer=JSONSerializer).enqueue(_round_trip_job_func)
        j2 = Queue('q-batch', connection=conn, serializer=JSONSerializer).enqueue(_round_trip_job_func)
        drained = worker_module.run_worker(connection=conn, burst=True, worker_class=SimpleWorker)
        assert [q.name for q in drained.queues] == ['q-profile', 'q-batch']
        assert Job.fetch(j1.id, connection=conn, serializer=JSONSerializer).return_value() == 'worker-ran'
        assert Job.fetch(j2.id, connection=conn, serializer=JSONSerializer).return_value() == 'worker-ran'

        same = replace(WEB_BACKEND_CONFIG.defaults, profile_queue_name='q-shared', batch_queue_name='q-shared')
        monkeypatch.setattr(worker_module, 'WEB_BACKEND_CONFIG', SimpleNamespace(defaults=same))
        assert [q.name for q in worker_module.run_worker(connection=conn, burst=True, worker_class=SimpleWorker).queues] == ['q-shared']

    def test_worker_pool_uses_unbounded_socket_timeout_and_does_not_share_api_pool(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:6379/9')
        api_pool = session_service.get_redis_pool()
        worker_conn = worker_module._resolve_redis_connection()

        assert worker_conn.connection_pool is not api_pool
        assert api_pool.connection_kwargs.get('socket_timeout') == 2.0
        assert worker_conn.connection_pool.connection_kwargs.get('socket_timeout') is None
        assert worker_conn.connection_pool.connection_kwargs.get('socket_connect_timeout') == 2.0
        assert worker_module._resolve_redis_connection().connection_pool is worker_conn.connection_pool
        worker_module.reset_redis_pool()
        assert worker_module._resolve_redis_connection().connection_pool is not worker_conn.connection_pool

    def test_worker_kill_horse_sigterm_then_sigkill_and_grace_escalation(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = fakeredis.FakeStrictRedis()
        instance = worker_module.Worker(['profiling'], connection=conn)
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)
        sent_signals: list[int] = []
        orig_killpg = os.killpg
        try:
            monkeypatch.setattr(worker_module.os, 'killpg', lambda pgid, sig: sent_signals.append(sig) or orig_killpg(pgid, sig))
            instance._horse_pid = proc.pid
            instance.kill_horse()
            proc.wait(timeout=2.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
        assert proc.returncode == -signal.SIGTERM
        assert sent_signals == [signal.SIGTERM, signal.SIGKILL]

        # Stubborn process triggers SIGKILL after grace period.
        stubborn_signals: list[tuple[int, int]] = []
        monkeypatch.setattr(worker_module, '_HORSE_TERMINATE_GRACE_SECONDS', 0.05)
        monkeypatch.setattr(worker_module.os, 'getpgid', lambda pid: pid)
        monkeypatch.setattr(worker_module.os, 'killpg', lambda pgid, sig: stubborn_signals.append((pgid, sig)))
        monkeypatch.setattr(worker_module, '_is_process_alive', lambda _pid: True)
        instance._horse_pid = 424242
        instance.kill_horse()
        assert stubborn_signals == [(424242, signal.SIGTERM), (424242, signal.SIGKILL)]

    def test_worker_kill_horse_cleans_sigterm_ignoring_descendants_and_early_exit(self, tmp_path: Path) -> None:
        assert worker_module._HORSE_TERMINATE_GRACE_SECONDS >= jobs_module._SUBPROCESS_TERMINATE_GRACE_SECONDS + 2.0

        # Case 1: Horse running _run_respro_command cleans SIGTERM-ignoring child + grandchild.
        ready_path, status_path, post_path = tmp_path / 'horse_ready.txt', tmp_path / 'horse_status.txt', tmp_path / 'post_cancel.txt'
        inner_script = (
            'import os, signal, subprocess, sys, time; '
            'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
            'gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"]); '
            f'open({str(ready_path)!r}, "w").write(f"{{os.getpid()}} {{gc.pid}}"); '
            'time.sleep(30); '
            f'open({str(post_path)!r}, "w").write("leaked")'
        )
        horse_script = (
            'import sys\nfrom web.backend import jobs\ntry:\n'
            f'    jobs._run_respro_command([sys.executable, "-c", {inner_script!r}])\n'
            'except RuntimeError as exc:\n    if "canceled" in str(exc):\n'
            f'        open({str(status_path)!r}, "w").write("canceled")\n        sys.exit(0)\n    raise\n'
        )
        instance = worker_module.Worker(['profiling'], connection=fakeredis.FakeStrictRedis())
        horse_proc = subprocess.Popen([sys.executable, '-c', horse_script], start_new_session=True)
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not ready_path.is_file():
                time.sleep(0.02)
            assert ready_path.is_file()
            instance._horse_pid = horse_proc.pid
            instance.kill_horse()
            horse_proc.wait(timeout=2.0)
        finally:
            if horse_proc.poll() is None:
                horse_proc.kill()
                horse_proc.wait(timeout=2.0)
        assert horse_proc.returncode == 0 and status_path.read_text() == 'canceled'
        _wait_for_dead([int(p) for p in ready_path.read_text().split()])
        assert not post_path.exists()

        # Case 2: Horse exits immediately on SIGTERM while grandchild ignores SIGTERM -> SIGKILL reaps grandchild.
        gc_path = tmp_path / 'gc_pid.txt'
        early_script = (
            'import os, signal, subprocess, sys, time; '
            'gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"]); '
            'signal.signal(signal.SIGTERM, lambda _s, _f: os._exit(0)); '
            f'open({str(gc_path)!r}, "w").write(str(gc.pid)); time.sleep(30)'
        )
        early_proc = subprocess.Popen([sys.executable, '-c', early_script], start_new_session=True)
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not gc_path.is_file():
                time.sleep(0.02)
            assert gc_path.is_file()
            gc_pid = int(gc_path.read_text().strip())
            instance._horse_pid = early_proc.pid
            instance.kill_horse()
            early_proc.wait(timeout=2.0)
        finally:
            if early_proc.poll() is None:
                early_proc.kill()
                early_proc.wait(timeout=2.0)
        assert early_proc.returncode == 0
        _wait_for_dead([gc_pid])

    def test_run_worker_startup_errors_redact_credentials_and_clear_pools(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        secret = 'StartupSecret!42'
        redis_url = f'redis://workeruser:{secret}@127.0.0.1:{closed_port}/0'
        monkeypatch.setenv('REDIS_URL', redis_url)

        with caplog.at_level(logging.ERROR, logger='web.backend.worker'):
            with pytest.raises((redis.RedisError, OSError)):
                worker_module.run_worker(burst=True)
        assert secret not in caplog.text and 'Worker Redis failure' in caplog.text
        assert worker_module._WORKER_POOLS == {}

        # Multi-arg custom RedisError -> reraised as sanitized RuntimeError without __cause__.
        class _MultiArgRedisError(redis.RedisError):
            def __init__(self, code: int, detail: str) -> None:
                super().__init__(f'{code}: {detail}')

        class _FailWorker(worker_module.Worker):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs
                raise _MultiArgRedisError(42, redis_url)

        caplog.clear()
        with caplog.at_level(logging.ERROR, logger='web.backend.worker'):
            with pytest.raises(RuntimeError) as exc_info:
                worker_module.run_worker(connection=fakeredis.FakeStrictRedis(), burst=True, worker_class=_FailWorker)
        assert secret not in caplog.text and '***' in caplog.text
        assert secret not in str(exc_info.value) and '***' in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert worker_module._WORKER_POOLS == {}


class TestJobsSubprocessAndBamGuard:
    """BAM flag omission/inclusion and process-group termination on timeout & SIGTERM."""

    @pytest.mark.parametrize('bam_value', [None, ''])
    def test_run_profile_vcf_omits_bam_flag_when_absent_or_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bam_value: str | None,
    ) -> None:
        captured: list[list[str]] = []
        ref_fasta = tmp_path / 'ref.fasta'
        ref_fasta.write_text('>ref1\nATGC\n')
        vcf_file = tmp_path / 'sample.vcf'
        vcf_file.write_text('##fileformat=VCFv4.2\n')
        monkeypatch.setattr(jobs_module, '_run_respro_command', captured.append)
        monkeypatch.setattr(
            jobs_module, 'artifact_paths_for_html', lambda h: {'report_html_path': h, 'report_json_path': h.with_suffix('.json')},
        )
        monkeypatch.setattr(jobs_module, '_load_run_payload', lambda _p: {'sample_name': 'S1', 'created_at': '', 'reference_name': 'ref1'})

        for bam in (bam_value, str(tmp_path / 'reads.bam')):
            jobs_module.run_profile_vcf(
                project_db=str(tmp_path / 'db.sqlite'),
                output_dir=str(tmp_path / 'out'),
                vcf_path=str(vcf_file),
                ref_fasta_path=str(ref_fasta),
                sample='S1',
                min_af=0.05,
                min_depth=10,
                bam_path=bam,
                threads=1,
            )
        assert '--bam' not in captured[0] and '--bam' in captured[1]

    def test_run_respro_command_kills_process_group_on_timeout_and_sigterm(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 1. Timeout kills child process group & grandchild.
        info_path = tmp_path / 'pgid_info.txt'
        timeout_script = (
            'import os, subprocess, sys, time; '
            'gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]); '
            f'open({str(info_path)!r}, "w").write(f"{{os.getpgid(0)}} {{gc.pid}}"); time.sleep(30)'
        )
        monkeypatch.setattr(jobs_module, 'resolve_subprocess_timeout_seconds', lambda: 0.4)
        with pytest.raises(RuntimeError, match='timed out'):
            jobs_module._run_respro_command([sys.executable, '-c', timeout_script])
        child_pgid, gc_pid = (int(x) for x in info_path.read_text().split())
        assert child_pgid != os.getpgid(0)
        _wait_for_dead([gc_pid])

        # 2. SIGTERM to parent escalates to SIGKILL on stubborn process group & restores handler.
        ready_path, post_path = tmp_path / 'ready.txt', tmp_path / 'should_not_exist.txt'
        stubborn_script = (
            'import os, signal, subprocess, sys, time; '
            'signal.signal(signal.SIGTERM, signal.SIG_IGN); '
            'gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"]); '
            f'open({str(ready_path)!r}, "w").write(str(gc.pid)); time.sleep(30); '
            f'open({str(post_path)!r}, "w").write("leaked")'
        )
        monkeypatch.setattr(jobs_module, '_SUBPROCESS_TERMINATE_GRACE_SECONDS', 0.15)
        monkeypatch.setattr(jobs_module, 'resolve_subprocess_timeout_seconds', lambda: 30)

        def _send_sigterm() -> None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not ready_path.is_file():
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGTERM)

        prev_handler = signal.getsignal(signal.SIGTERM)
        timer = threading.Timer(0.05, _send_sigterm)
        timer.start()
        try:
            with pytest.raises(RuntimeError, match='canceled'):
                jobs_module._run_respro_command([sys.executable, '-c', stubborn_script])
        finally:
            timer.join(timeout=2.0)

        assert signal.getsignal(signal.SIGTERM) is prev_handler
        _wait_for_dead([int(ready_path.read_text().strip())])
        assert not post_path.exists()


class TestRateLimitAndSampleQuota:
    """In-memory and Redis/Lua sample quotas, fail-closed online behavior, and limiter config."""

    def test_consume_sample_quota_skips_redis_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv('REDIS_URL', raising=False)
        monkeypatch.setattr(rate_limit_module, '_current_window_minute', lambda: 1_000_000)
        from_url_calls: list[str] = []
        monkeypatch.setattr(redis.ConnectionPool, 'from_url', classmethod(lambda cls, url, **_kw: from_url_calls.append(url)))
        req = _make_request()

        rate_limit_module.consume_sample_quota(req, sample_count=2, sample_limit_per_minute=3)
        with pytest.raises(HTTPException) as exc:
            rate_limit_module.consume_sample_quota(req, sample_count=2, sample_limit_per_minute=3)
        assert exc.value.status_code == 429 and exc.value.headers and int(exc.value.headers['Retry-After']) >= 1
        assert from_url_calls == []

    @pytest.mark.parametrize('use_lua_emulator', [False, True])
    def test_consume_sample_quota_over_limit_does_not_poison_remaining_quota(
        self, monkeypatch: pytest.MonkeyPatch, use_lua_emulator: bool,
    ) -> None:
        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:6379/0')
        monkeypatch.setattr(rate_limit_module, '_current_window_minute', lambda: 1_000_000)
        fake_client = fakeredis.FakeStrictRedis()
        if use_lua_emulator:
            def _emulated_eval(
                self_client: redis.Redis, _script: str | bytes, _numkeys: int,
                key: str, sample_count: int, limit: int, ttl: int,
            ) -> list[int]:
                raw_cur = self_client.get(key)
                cur = int(raw_cur) if raw_cur is not None else 0
                if cur + int(sample_count) > int(limit):
                    return [0, cur]
                updated = int(self_client.incrby(key, int(sample_count)))
                self_client.expire(key, int(ttl))
                return [1, updated]

            monkeypatch.setattr(redis.Redis, 'eval', _emulated_eval)
        monkeypatch.setattr(rate_limit_module, 'get_redis_client', lambda _url: fake_client)
        req = _make_request()

        rate_limit_module.consume_sample_quota(req, sample_count=2, sample_limit_per_minute=3)
        with pytest.raises(HTTPException) as rejected:
            rate_limit_module.consume_sample_quota(req, sample_count=2, sample_limit_per_minute=3)
        assert rejected.value.status_code == 429 and rejected.value.headers and int(rejected.value.headers['Retry-After']) >= 1
        rate_limit_module.consume_sample_quota(req, sample_count=1, sample_limit_per_minute=3)

    def test_consume_sample_quota_redis_errors_redact_and_fail_closed_online(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret = 'quota-secret-pw-9911'
        redis_url = f'redis://default:{secret}@127.0.0.1:1/0'
        monkeypatch.setenv('REDIS_URL', redis_url)
        monkeypatch.setattr(
            redis.ConnectionPool, 'from_url', classmethod(lambda cls, _url, **_kw: _dead_pool_for(f'dial failed for {redis_url}')),
        )
        req = _make_request()

        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'local')
        with caplog.at_level(logging.DEBUG, logger='web.backend.rate_limit'):
            rate_limit_module.consume_sample_quota(req, sample_count=1, sample_limit_per_minute=2)
        assert secret not in caplog.text and '***' in caplog.text
        assert session_service._REDIS_POOL is None

        caplog.clear()
        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'online')
        with caplog.at_level(logging.DEBUG, logger='web.backend.rate_limit'):
            with pytest.raises(HTTPException) as exc:
                rate_limit_module.consume_sample_quota(req, sample_count=1, sample_limit_per_minute=2)
        assert exc.value.status_code == 503 and secret not in caplog.text

        # Non-eval ResponseError (WRONGTYPE) invalidates pool and returns 503 online.
        session_service.reset_memory_stores()
        rate_limit_module._SAMPLE_QUOTA_COUNTER.clear()
        fake_pool = fakeredis.FakeStrictRedis().connection_pool
        monkeypatch.setattr(redis.ConnectionPool, 'from_url', classmethod(lambda cls, _url, **_kw: fake_pool))
        monkeypatch.setattr(
            redis.Redis,
            'eval',
            lambda *_a, **_kw: (_ for _ in ()).throw(
                redis.ResponseError('WRONGTYPE Operation against a key holding the wrong kind of value'),
            ),
        )
        with pytest.raises(HTTPException) as wt_exc:
            rate_limit_module.consume_sample_quota(req, sample_count=1, sample_limit_per_minute=5)
        assert wt_exc.value.status_code == 503
        assert session_service._REDIS_POOL is None and rate_limit_module._SAMPLE_QUOTA_COUNTER == {}

    def test_create_rate_limiter_fallback_schemes_and_error_redaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:6379/0')
        limiter = rate_limit_module.create_rate_limiter()
        assert limiter._in_memory_fallback_enabled is True
        assert limiter._storage_options.get('socket_connect_timeout') == 2.0
        assert limiter._storage_options.get('socket_timeout') == 2.0

        exc = RateLimitExceeded(Limit(parse('5/minute'), lambda: 'k', None, False, None, None, None, 1, False))
        upload_resp = rate_limit_module.handle_rate_limit_exceeded(_make_request('/api/upload/fasta'), exc)
        assert upload_resp.status_code == 429 and b'Upload rate limit exceeded. Try again later.' in upload_resp.body
        assert int(upload_resp.headers['Retry-After']) >= 1

        api_resp = rate_limit_module.handle_rate_limit_exceeded(_make_request('/api/jobs/job-1'), exc)
        assert api_resp.status_code == 429 and b'API rate limit exceeded. Try again later.' in api_resp.body
        assert int(api_resp.headers['Retry-After']) >= 1

        monkeypatch.setenv('REDIS_URL', 'unix://user:topsecret@/tmp/test.sock')
        unix_limiter = rate_limit_module.create_rate_limiter()
        assert unix_limiter._storage_uri == 'redis+unix://user:topsecret@/tmp/test.sock'
        assert 'topsecret' not in repr(unix_limiter._storage)

        for bad_url, secret in (
            ('badscheme://user:topsecret@127.0.0.1:6379/0', 'topsecret'),
            ('redis+sentinel://user:p@ssword@127.0.0.1/mymaster', 'p@ssword'),
        ):
            monkeypatch.setenv('REDIS_URL', bad_url)
            with pytest.raises(ConfigurationError) as cfg_exc:
                rate_limit_module.create_rate_limiter()
            assert secret not in str(cfg_exc.value) and '***' in str(cfg_exc.value)
            assert cfg_exc.value.__cause__ is None

        monkeypatch.setenv('REDIS_URL', 'redis://user:pw@127.0.0.1:notaport/0')
        with pytest.raises(ValueError, match="Port could not be cast to integer value as 'notaport'"):
            rate_limit_module.create_rate_limiter()

    def test_live_caplog_redacts_redis_credentials_across_rate_limit_queue_and_worker(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        error_message = "ConnectionError('redis://user:topsecret@127.0.0.1:6379/0')"
        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:1/0')
        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'local')

        monkeypatch.setattr(redis.ConnectionPool, 'from_url', classmethod(lambda cls, _url, **_kw: _dead_pool_for(error_message)))
        with caplog.at_level(logging.DEBUG, logger='web.backend.rate_limit'):
            rate_limit_module.consume_sample_quota(_make_request(), sample_count=1, sample_limit_per_minute=2)
        assert '***' in caplog.text and 'topsecret' not in caplog.text

        class _FailingInitWorker(worker_module.Worker):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                del args, kwargs
                raise redis.ConnectionError(error_message)

        caplog.clear()
        with caplog.at_level(logging.ERROR, logger='web.backend.worker'):
            with pytest.raises(redis.ConnectionError):
                worker_module.run_worker(connection=fakeredis.FakeStrictRedis(), burst=True, worker_class=_FailingInitWorker)
        assert '***' in caplog.text and 'topsecret' not in caplog.text

        queue_module.reset_redis_pool()
        monkeypatch.setattr(
            redis.ConnectionPool, 'from_url', classmethod(lambda cls, _url, **_kw: (_ for _ in ()).throw(redis.ConnectionError(error_message))),
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger='web.backend.queue'):
            with pytest.raises(redis.ConnectionError):
                queue_module.get_queue()
        assert '***' in caplog.text and 'topsecret' not in caplog.text
