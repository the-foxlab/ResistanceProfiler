"""Tests for the session-ownership foundation, isolation, Redis pooling, and log redaction."""

from __future__ import annotations

import base64
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from tests.backend.conftest import make_client, poll_job, upload_file
from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ
from web.backend.config import (
    redact_redis_text,
    redact_redis_url,
    sanitize_log_value,
    sanitize_redis_client_error,
)
from web.backend.main import create_app
from web.backend.services import session as session_service
from web.backend.services.session import (
    SESSION_COOKIE_NAME,
    SessionBackendError,
    claim_owned_record_field,
    create_session,
    delete_owned_record,
    fetch_owned_record,
    hash_session_token,
    owner_matches,
    record_artifact,
    record_job,
    record_upload,
    resolve_or_create_session,
    resolve_owned_path,
)
from web.backend.startup_config import StartupConfig, _validate_startup_policy


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _reset_session_stores_each_test() -> Any:
    session_service.reset_memory_stores()
    yield
    session_service.reset_memory_stores()


@pytest.fixture()
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeStrictRedis:
    server = fakeredis.FakeServer()
    client = fakeredis.FakeStrictRedis(server=server)
    monkeypatch.setattr(session_service, '_redis_connection', lambda: client)
    return client


class TestSessionIssuanceAndOwnedRecords:
    """Cookie flags, token entropy/hashing, rotation/preservation, and owned-record CRUD."""

    def test_cookie_flags_in_local_and_online_modes(
        self, fake_redis: fakeredis.FakeStrictRedis, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        del fake_redis
        local_client = TestClient(create_app(startup_config=replace(startup_config, deployment_mode='local')))
        local_cookie = local_client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []}).headers.get('set-cookie', '')
        assert SESSION_COOKIE_NAME in local_cookie
        assert 'HttpOnly' in local_cookie and 'SameSite=Lax' in local_cookie and 'Secure' not in local_cookie

        monkeypatch.setenv('RESPRO_WEB_TRUSTED_PROXIES', '127.0.0.1')
        monkeypatch.setenv('RESPRO_WEB_CORS_ORIGINS', 'https://respro.example.com')
        _validate_startup_policy(deployment_mode='online')
        online_client = TestClient(create_app(startup_config=replace(startup_config, deployment_mode='online')))
        online_cookie = online_client.get('/api/databases').headers.get('set-cookie', '')
        assert SESSION_COOKIE_NAME in online_cookie
        assert 'HttpOnly' in online_cookie and 'SameSite=Lax' in online_cookie and 'Secure' in online_cookie

    def test_token_entropy_hashing_and_cookie_tampering_or_preservation(
        self, fake_redis: fakeredis.FakeStrictRedis, startup_config: StartupConfig,
    ) -> None:
        session = create_session()
        decoded = base64.urlsafe_b64decode(session.token + '==' * (-len(session.token) % 4))
        assert len(decoded) >= 32  # >= 256 bits

        # Raw token must never appear in Redis keys or values; only its hash is stored.
        for key in fake_redis.scan_iter('*'):
            key_str = key.decode('utf-8') if isinstance(key, bytes) else str(key)
            assert session.token not in key_str
            for val in fake_redis.hgetall(key).values():
                val_str = val.decode('utf-8') if isinstance(val, bytes) else str(val)
                assert session.token not in val_str
        assert fake_redis.exists(f'respro:session:{hash_session_token(session.token)}') == 1

        app = create_app(startup_config=replace(startup_config, deployment_mode='local'))

        # Tampered or unknown cookies trigger issuance of a fresh session; valid cookie is preserved.
        for bad_cookie in (session.token + 'tampered', 'totally-unknown-value'):
            c = TestClient(app)
            c.cookies.set(SESSION_COOKIE_NAME, bad_cookie)
            sc = c.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []}).headers.get('set-cookie', '')
            assert SESSION_COOKIE_NAME in sc and bad_cookie not in sc

        valid_client = TestClient(app)
        valid_client.cookies.set(SESSION_COOKIE_NAME, session.token)
        preserved = valid_client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []}).headers.get('set-cookie', '')
        assert session.token in preserved

    def test_owned_record_crud_and_owner_matching(self, fake_redis: fakeredis.FakeStrictRedis) -> None:
        del fake_redis
        session_a = create_session()
        session_b = create_session()
        upload_id = record_upload(session_hash=session_a.session_hash, canonical_path=Path('/data/uploads/x.vcf'), file_type='vcf')

        rec = fetch_owned_record('upload', upload_id)
        assert rec is not None
        assert rec.owner == session_a.session_hash
        assert rec.canonical_path == '/data/uploads/x.vcf'
        assert rec.fields['file_type'] == 'vcf'
        assert owner_matches(rec, session_a.session_hash) is True
        assert owner_matches(rec, session_b.session_hash) is False
        assert owner_matches(None, session_a.session_hash) is False
        assert fetch_owned_record('upload', 'does-not-exist') is None


class TestSessionIsolation:
    """Session B cannot inspect, cancel, download, bundle, or delete session A's resources."""

    def test_cross_session_isolation_across_all_resource_endpoints(
        self, fake_redis: fakeredis.FakeStrictRedis, startup_config: StartupConfig,
    ) -> None:
        del fake_redis
        client_a = make_client(startup_config)
        client_b = TestClient(client_a.app)

        fasta_path = startup_config.uploads_dir / 'isolation-test.fasta'
        fasta_path.write_text(f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n')
        fasta_id = upload_file(client_a, fasta_path, 'fasta')
        submit = client_a.post('/api/profile/fasta', json={'fasta_id': fasta_id, 'sample': 'iso-test'})
        assert submit.status_code == 200
        job_id = submit.json()['job_id']
        payload = poll_job(client_a, job_id)
        assert payload['status'] == 'succeeded'
        artifact_id = payload['result']['report_html_path']

        # Session B gets 404 on job status, job cancel, report, artifact, and artifact-bundle.
        assert client_b.get(f'/api/jobs/{job_id}').status_code == 404
        assert client_b.delete(f'/api/jobs/{job_id}').status_code == 404
        assert client_b.get('/api/report', params={'artifact_id': artifact_id}).status_code == 404
        assert client_b.get('/api/artifact', params={'artifact_id': artifact_id}).status_code == 404
        assert client_b.post('/api/artifact-bundle', json={'artifact_ids': [artifact_id]}).status_code == 404

        # Session B cleanup silently skips foreign IDs; session A's artifact remains intact.
        cleanup = client_b.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': [artifact_id]})
        assert cleanup.status_code == 200 and cleanup.json()['deleted_count'] == 0
        assert client_a.get('/api/report', params={'artifact_id': artifact_id}).status_code == 200

    def test_request_without_session_cookie_gets_fresh_empty_session(
        self, fake_redis: fakeredis.FakeStrictRedis, startup_config: StartupConfig,
    ) -> None:
        del fake_redis
        client = TestClient(create_app(startup_config=replace(startup_config, deployment_mode='local')))
        resp = client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []})
        assert SESSION_COOKIE_NAME in resp.headers.get('set-cookie', '')
        assert client.cookies.get(SESSION_COOKIE_NAME) is not None
        assert fetch_owned_record('upload', 'any-id') is None


class TestOwnedPathConfinementAndType:
    """Expected file_type checks, anti-type-oracle 404, and strict allowed_roots confinement."""

    def test_expected_file_type_enforcement_and_no_cross_session_type_oracle(
        self, fake_redis: fakeredis.FakeStrictRedis, tmp_path: Path,
    ) -> None:
        del fake_redis
        uploads_dir = tmp_path / 'uploads'
        uploads_dir.mkdir()
        vcf_file = uploads_dir / 'sample.vcf'
        vcf_file.write_text('##fileformat=VCFv4.2\n', encoding='utf-8')

        owner_a, owner_b = create_session(), create_session()
        up_id = record_upload(session_hash=owner_a.session_hash, canonical_path=vcf_file, file_type='vcf')

        assert resolve_owned_path(
            prefix='upload', record_id=up_id, session_hash=owner_a.session_hash, allowed_roots=(uploads_dir,), expected_file_type='vcf',
        ) == vcf_file.resolve()
        assert resolve_owned_path(
            prefix='upload', record_id=up_id, session_hash=owner_a.session_hash, allowed_roots=(uploads_dir,),
        ) == vcf_file.resolve()

        with pytest.raises(ValueError, match='Expected fasta upload, got vcf') as mismatch_exc:
            resolve_owned_path(
                prefix='upload', record_id=up_id, session_hash=owner_a.session_hash, allowed_roots=(uploads_dir,), expected_file_type='fasta',
            )
        assert str(uploads_dir) not in str(mismatch_exc.value)

        # Foreign session with mismatched type raises LookupError (404), never ValueError.
        with pytest.raises(LookupError):
            resolve_owned_path(
                prefix='upload', record_id=up_id, session_hash=owner_b.session_hash, allowed_roots=(uploads_dir,), expected_file_type='fasta',
            )

    def test_strict_allowed_roots_confinement_rejects_outside_symlink_root_and_empty(
        self, fake_redis: fakeredis.FakeStrictRedis, tmp_path: Path,
    ) -> None:
        del fake_redis
        uploads_dir, results_dir, outside_dir = tmp_path / 'uploads', tmp_path / 'results', tmp_path / 'outside'
        for d in (uploads_dir, results_dir, outside_dir):
            d.mkdir()
        secret = outside_dir / 'secret.txt'
        secret.write_text('secret', encoding='utf-8')
        escape_link = uploads_dir / 'escape.fasta'
        escape_link.symlink_to(secret)
        result_file = results_dir / 'out.html'
        result_file.write_text('<html></html>', encoding='utf-8')
        valid_file = uploads_dir / 'ok.fasta'
        valid_file.write_text('>s\nATGC\n', encoding='utf-8')

        sess = create_session()
        bad_ids = [
            record_upload(session_hash=sess.session_hash, canonical_path=p, file_type='fasta')
            for p in (escape_link, result_file, uploads_dir)
        ]
        valid_id = record_upload(session_hash=sess.session_hash, canonical_path=valid_file, file_type='fasta')

        for bad_id in bad_ids:
            with pytest.raises(ValueError, match='outside allowed directory') as exc:
                resolve_owned_path(prefix='upload', record_id=bad_id, session_hash=sess.session_hash, allowed_roots=(uploads_dir,))
            assert str(tmp_path) not in str(exc.value)

        with pytest.raises(ValueError, match='outside allowed directory'):
            resolve_owned_path(prefix='upload', record_id=valid_id, session_hash=sess.session_hash, allowed_roots=())


class TestRedisPoolSlidingTtlAndOnlineFailClosed:
    """Shared pool lifecycle, mid-run local fallback, online fail-closed, and sliding TTL."""

    def test_shared_pool_reused_across_threads_recreated_on_url_change_and_invalidated(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:6379/1')
        pools: list[redis.ConnectionPool] = []
        barrier = threading.Barrier(6)

        def _grab() -> None:
            barrier.wait()
            pools.append(session_service.get_redis_pool())

        threads = [threading.Thread(target=_grab) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert len(pools) == 6 and len({id(p) for p in pools}) == 1
        assert pools[0].connection_kwargs.get('socket_connect_timeout') == 2.0
        assert pools[0].connection_kwargs.get('socket_timeout') == 2.0

        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:6379/2')
        new_pool = session_service.get_redis_pool()
        assert new_pool is not pools[0]
        session_service.invalidate_redis_pool(new_pool, mark_unavailable=False)
        assert session_service._REDIS_POOL is None

    def test_mid_run_redis_drop_falls_back_in_local_mode_and_fails_closed_online(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret = 'session-secret-pw-4242'
        redis_url = f'redis://default:{secret}@127.0.0.1:1/0'
        monkeypatch.setenv('REDIS_URL', redis_url)
        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'local')

        class _FlakyRedis(fakeredis.FakeStrictRedis):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.fail_ops = False

            def pipeline(self, transaction: bool = True, shard_hint: Any = None) -> Any:
                if self.fail_ops:
                    raise redis.ConnectionError(f'broken pipe to {redis_url}')
                return super().pipeline(transaction=transaction, shard_hint=shard_hint)

            def expire(self, name: Any, time: Any, **kwargs: Any) -> Any:
                if self.fail_ops:
                    raise redis.ConnectionError(f'broken pipe to {redis_url}')
                return super().expire(name, time, **kwargs)

            def hgetall(self, name: Any) -> Any:
                if self.fail_ops:
                    raise redis.ConnectionError(f'broken pipe to {redis_url}')
                return super().hgetall(name)

        flaky = _FlakyRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: flaky)
        s1 = create_session()
        assert hash_session_token(s1.token) not in session_service._MEMORY_STORE

        flaky.fail_ops = True
        with caplog.at_level(logging.DEBUG, logger='web.backend.services.session'):
            s2 = create_session()
            assert resolve_or_create_session(s1.token).token != s1.token
            up_id = record_upload(session_hash=s2.session_hash, canonical_path=Path('/tmp/a.fa'), file_type='fasta')
            assert fetch_owned_record('upload', up_id) is not None
        assert secret not in caplog.text
        assert hash_session_token(s2.token) in session_service._MEMORY_STORE

        # Online mode must fail closed across all 6 session/owned-record APIs with secret redaction.
        session_service.reset_memory_stores()
        caplog.clear()
        monkeypatch.undo()
        monkeypatch.setenv('REDIS_URL', redis_url)
        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'online')

        class _DeadConn(redis.Connection):
            def connect(self) -> None:
                raise redis.ConnectionError(f'unreachable {redis_url}')

        monkeypatch.setattr(
            redis.ConnectionPool, 'from_url', classmethod(lambda cls, _url, **_kw: redis.ConnectionPool(connection_class=_DeadConn)),
        )
        with caplog.at_level(logging.DEBUG, logger='web.backend.services.session'):
            for call in (
                lambda: create_session(),
                lambda: resolve_or_create_session('existing-tok', deployment_mode='online'),
                lambda: record_upload(session_hash='h1', canonical_path=Path('/tmp/a.fa'), file_type='fasta'),
                lambda: fetch_owned_record('upload', 'up-1'),
                lambda: claim_owned_record_field('job', 'job-1', 'artifact_ids', 'a1'),
                lambda: delete_owned_record('upload', 'up-1'),
            ):
                with pytest.raises(SessionBackendError):
                    call()
        assert secret not in caplog.text and '***' in caplog.text
        assert session_service._MEMORY_STORE == {} and session_service._MEMORY_OWNED_STORE == {}

    def test_session_exists_slides_redis_and_memory_ttl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv('RESPRO_WEB_SESSION_TTL', '100')
        fake_client = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_client)

        sess = create_session()
        key = session_service._session_key(sess.session_hash)
        fake_client.expire(key, 10)
        assert fake_client.ttl(key) <= 10
        assert resolve_or_create_session(sess.token).session_hash == sess.session_hash
        assert fake_client.ttl(key) > 50

        clock = _FakeClock(1000.0)
        monkeypatch.setattr(session_service, 'time', clock)
        monkeypatch.setattr(session_service, '_redis_connection', lambda: None)
        mem_sess = create_session()
        clock.now = 1060.0
        assert resolve_or_create_session(mem_sess.token).session_hash == mem_sess.session_hash
        assert session_service._MEMORY_STORE[mem_sess.session_hash] == pytest.approx(1160.0)


class TestAtomicOwnershipAndMemoryTtl:
    """Atomic field claims (Lua/WATCH/lock), TTL healing, memory sweeps, and online error handling."""

    def test_claim_does_not_resurrect_missing_keys_heals_ttl_and_uses_lua(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_RESULT_TTL', '120')
        monkeypatch.setenv('RESPRO_WEB_SESSION_TTL', '300')
        fake_client = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_client)

        assert claim_owned_record_field('job', 'missing-job', 'artifact_ids', 'a1') is False
        assert fake_client.exists('respro:job:missing-job') == 0

        job_id = record_job(session_hash='owner-1', upload_ids=['u1'])
        art_id = record_artifact(session_hash='owner-1', canonical_path=Path('/tmp/r.html'), media_type='text/html')
        up_id = record_upload(session_hash='owner-1', canonical_path=Path('/tmp/u.fa'), file_type='fasta')
        assert 1 <= fake_client.ttl(f'respro:job:{job_id}') <= 120
        assert 1 <= fake_client.ttl(f'respro:artifact:{art_id}') <= 120
        assert 120 < fake_client.ttl(f'respro:upload:{up_id}') <= 300

        fake_client.persist(f'respro:job:{job_id}')
        assert fake_client.ttl(f'respro:job:{job_id}') == -1
        assert claim_owned_record_field('job', job_id, 'artifact_ids', art_id) is True
        assert 1 <= fake_client.ttl(f'respro:job:{job_id}') <= 120
        assert claim_owned_record_field('job', job_id, 'artifact_ids', 'other-id') is False
        rec = fetch_owned_record('job', job_id)
        assert rec is not None and rec.fields['artifact_ids'] == art_id

        lua_calls: list[str] = []

        def _spy_eval(_self: redis.Redis, script: str | bytes, _numkeys: int, *_args: Any) -> int:
            lua_calls.append(str(script))
            return 1

        monkeypatch.setattr(redis.Redis, 'eval', _spy_eval)
        assert claim_owned_record_field('job', 'j-lua', 'artifact_ids', 'a1,a2') is True
        assert len(lua_calls) == 1 and 'HSETNX' in lua_calls[0]

    def test_concurrent_claim_only_allows_one_winner_in_redis_and_memory(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _race(job_id: str, prefix: str) -> list[bool]:
            barrier = threading.Barrier(8)
            results: list[bool] = []
            lock = threading.Lock()

            def _worker(idx: int) -> None:
                barrier.wait()
                won = claim_owned_record_field('job', job_id, 'artifact_ids', f'{prefix}-{idx}')
                with lock:
                    results.append(won)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            return results

        server = fakeredis.FakeServer()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fakeredis.FakeStrictRedis(server=server))
        redis_res = _race(record_job(session_hash='owner-1', upload_ids=[]), 'art')
        assert redis_res.count(True) == 1 and redis_res.count(False) == 7

        monkeypatch.setattr(session_service, '_redis_connection', lambda: None)
        mem_res = _race(record_job(session_hash='owner-1', upload_ids=[]), 'mem')
        assert mem_res.count(True) == 1 and mem_res.count(False) == 7

    def test_online_non_eval_response_error_and_ping_failure_fail_closed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv('REDIS_URL', 'redis://127.0.0.1:6379/0')
        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'online')
        fake_pool = fakeredis.FakeStrictRedis().connection_pool
        monkeypatch.setattr(redis.ConnectionPool, 'from_url', classmethod(lambda cls, _url, **_kw: fake_pool))
        monkeypatch.setattr(
            redis.Redis,
            'eval',
            lambda *_a, **_kw: (_ for _ in ()).throw(
                redis.ResponseError('WRONGTYPE Operation against a key holding the wrong kind of value'),
            ),
        )
        with pytest.raises(SessionBackendError):
            claim_owned_record_field('job', 'j-wrongtype', 'artifact_ids', 'a1')
        assert session_service._REDIS_POOL is None
        assert session_service._MEMORY_STORE == {} and session_service._MEMORY_OWNED_STORE == {}

        monkeypatch.delenv('RESPRO_WEB_DEPLOYMENT_MODE', raising=False)
        monkeypatch.setattr(
            redis.Redis, 'ping', lambda _self: (_ for _ in ()).throw(ConnectionError('redis down')),
        )
        with caplog.at_level(logging.DEBUG, logger='web.backend.services.session'):
            with pytest.raises(SessionBackendError):
                session_service._redis_client_for_mode('online')
        assert session_service._REDIS_UNAVAILABLE_UNTIL is None
        assert 'using in-memory fallback' not in caplog.text

    def test_memory_owned_store_enforces_ttl_and_periodic_sweep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = _FakeClock(1_700_000_000.0)
        monkeypatch.setattr(session_service, 'time', clock)
        monkeypatch.setattr(session_service, '_redis_connection', lambda: None)
        monkeypatch.setenv('RESPRO_WEB_SESSION_TTL', '5')
        monkeypatch.setenv('RESPRO_WEB_RESULT_TTL', '5')

        s1 = create_session()
        up1 = record_upload(session_hash=s1.session_hash, canonical_path=Path('/tmp/u1.fa'), file_type='fasta')
        up2 = record_upload(session_hash=s1.session_hash, canonical_path=Path('/tmp/u2.fa'), file_type='fasta')
        assert f'respro:upload:{up1}' in session_service._MEMORY_OWNED_STORE

        clock.now += 6.0
        assert fetch_owned_record('upload', up1) is None
        assert claim_owned_record_field('upload', up1, 'claimed', '1') is False
        assert delete_owned_record('upload', up1) is False

        clock.now += 65.0
        s2 = create_session()
        record_upload(session_hash=s2.session_hash, canonical_path=Path('/tmp/u3.fa'), file_type='fasta')
        assert s1.session_hash not in session_service._MEMORY_STORE
        assert f'respro:upload:{up2}' not in session_service._MEMORY_OWNED_STORE


class TestRedactRedisUrl:
    """Credential redaction and log-injection sanitization helpers."""

    @pytest.mark.parametrize(
        ('raw_url', 'expected'),
        [
            ('redis://user:secret@127.0.0.1:6379/0', 'redis://user:***@127.0.0.1:6379/0'),
            ('rediss://:secret@redis.example.com:6380/1', 'rediss://:***@redis.example.com:6380/1'),
            ('redis://user:p@ss/w?o#rd@127.0.0.1:6379/0', 'redis://user:***@127.0.0.1:6379/0'),
            ('redis://u:p@127.0.0.1:6379/0?password=s1&token=s2', 'redis://u:***@127.0.0.1:6379/0?password=***&token=***'),
            ('redis://127.0.0.1:6379/0?pass%77ord=s1&auth=s2', 'redis://127.0.0.1:6379/0?pass%77ord=***&auth=***'),
            ('unix:///tmp/a@b.sock', 'unix:///tmp/a@b.sock'),
            ('unix://user:pw@/tmp/redis.sock', 'unix://user:***@/tmp/redis.sock'),
            ('redis+unix://user:pw@/tmp/redis.sock', 'redis+unix://user:***@/tmp/redis.sock'),
            ('redis://user:pw@[::1]:6379/0', 'redis://user:***@[::1]:6379/0'),
            ('redis://localhost:6379/0?user=a@b', 'redis://localhost:6379/0?user=a@b'),
            ('redis://localhost:6379/0#a@b', 'redis://localhost:6379/0#a@b'),
            ('user:pw@127.0.0.1:6379/0', 'user:***@127.0.0.1:6379/0'),
            ('', ''),
        ],
    )
    def test_redact_redis_url_cases(self, raw_url: str, expected: str) -> None:
        assert redact_redis_url(raw_url) == expected

    @pytest.mark.parametrize(
        ('raw_text', 'expected'),
        [
            ("ConnectionError('redis://user:topsecret@127.0.0.1:6379/0')", "ConnectionError('redis://user:***@127.0.0.1:6379/0')"),
            ('Failed connecting to rediss://:mysecret@redis.internal:6380/0: refused', 'Failed connecting to rediss://:***@redis.internal:6380/0: refused'),
            ('Failed on unix:///var/run/redis.sock: Permission denied', 'Failed on unix:///var/run/redis.sock: Permission denied'),
        ],
    )
    def test_redact_redis_text_embedded_urls(self, raw_text: str, expected: str) -> None:
        assert redact_redis_text(raw_text) == expected

    def test_sanitize_errors_linear_scaling_and_log_injection_stripping(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        sanitized = sanitize_redis_client_error(
            "Port could not be cast to integer value as 'topsecret'",
            'redis://user:p:topsecret@127.0.0.1:6379/0',
        )
        assert 'topsecret' not in sanitized and '***' in sanitized

        benign_msg = "Port could not be cast to integer value as 'notaport'"
        assert sanitize_redis_client_error(benign_msg, 'redis://user:pw@127.0.0.1:notaport/0') == benign_msg

        payload = 'redis://user:secret@127.0.0.1:6379/0 ' + ('a ' * 40_000)
        t0 = time.perf_counter()
        redacted = redact_redis_text(payload)
        assert time.perf_counter() - t0 < 0.5
        assert 'secret' not in redacted and 'redis://user:***@127.0.0.1:6379/0' in redacted

        assert sanitize_log_value('respro:artifact:abc\r\nWARNING forged\x1b[31m\x00') == 'respro:artifact:abcWARNING forged[31m'

        class _FailingRedis:
            connection_pool = None

            def hgetall(self, _key: str) -> dict[str, str]:
                raise redis.ConnectionError('boom\r\nforged-exc')

            def eval(self, *_args: Any) -> int:
                raise redis.ConnectionError('boom\nforged-eval')

        monkeypatch.setattr(session_service, '_redis_connection', lambda: _FailingRedis())
        injected_id = 'abc\r\nWARNING forged log entry'
        with caplog.at_level(logging.DEBUG, logger=session_service.logger.name):
            assert fetch_owned_record('artifact', injected_id, deployment_mode='local') is None
            assert not claim_owned_record_field('upload', injected_id, 'job_id', 'j1', deployment_mode='local')
        messages = [rec.getMessage() for rec in caplog.records if 'Owned record' in rec.getMessage()]
        assert len(messages) == 2 and all('\n' not in m and '\r' not in m for m in messages)
