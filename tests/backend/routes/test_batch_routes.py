"""API tests for batch profiling (/api/profile/batch/*) and batch regenerate (/api/regenerate/batch)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import fakeredis
import pytest
import redis as redis_pkg
from fastapi.testclient import TestClient
from rq import Queue

from tests.backend.conftest import (
    default_db_name,
    make_client,
    poll_job,
    profile_vcf_result,
    upload_bytes,
    upload_file,
)
from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ, write_minimal_bam
from web.backend import rate_limit as rate_limit_module
from web.backend.config import WEB_BACKEND_CONFIG
from web.backend.rate_limit import _SAMPLE_QUOTA_COUNTER
from web.backend.services.session import fetch_owned_record, reset_memory_stores
from web.backend.startup_config import StartupConfig


@pytest.fixture(autouse=True)
def _reset_batch_state() -> Any:
    _SAMPLE_QUOTA_COUNTER.clear()
    reset_memory_stores()
    yield
    _SAMPLE_QUOTA_COUNTER.clear()
    reset_memory_stores()


def _spy_enqueue(sync_queue: Queue, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Wrap sync_queue.enqueue to capture every call's kwargs."""
    captured: list[dict[str, Any]] = []
    original = sync_queue.enqueue

    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        captured.append(dict(kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(sync_queue, 'enqueue', _wrapper)
    return captured


class TestBatchProfileEndpoints:
    """Batch VCF and FASTA submission, BAM wiring, validation, and quota behaviour."""

    def test_batch_vcf_fasta_submit_and_duplicate_display_name_bundle(
        self,
        client: TestClient,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
    ) -> None:
        db = default_db_name(startup_config)
        vcf2 = startup_config.uploads_dir / 'sample2.vcf'
        vcf2.write_text(web_sample_vcf.read_text())
        fasta2 = startup_config.uploads_dir / 'sample2.fasta'
        fasta2.write_text(web_sample_ref_fasta.read_text())

        vcf_a = upload_file(client, web_sample_vcf, 'vcf')
        vcf_b = upload_file(client, vcf2, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        fasta_b = upload_file(client, fasta2, 'fasta')

        # Batch VCF submit with duplicate display names -> disambiguated in ZIP bundle.
        vcf_resp = client.post(
            '/api/profile/batch/vcf',
            json={
                'vcf_ids': [vcf_a, vcf_b],
                'sample_names': ['sample-a', 'sample-b'],
                'input_display_names': ['duplicate-name.vcf', 'duplicate-name.vcf'],
                'reference_id': ref_id,
                'db_path': db,
            },
        )
        assert vcf_resp.status_code == 200
        vcf_data = vcf_resp.json()
        assert vcf_data['total'] == 2 and len(vcf_data['samples']) == 2
        assert all(s['job_id'] and s['status'] == 'queued' for s in vcf_data['samples'])

        artifact_ids = []
        for sample in vcf_data['samples']:
            payload = poll_job(client, sample['job_id'])
            assert payload['status'] == 'succeeded'
            artifact_ids.append(payload['result']['report_json_path'])

        bundle = client.post('/api/artifact-bundle', json={'artifact_ids': artifact_ids})
        assert bundle.status_code == 200
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            assert {'duplicate-name.json', 'duplicate-name_1.json'}.issubset(archive.namelist())

        # Batch FASTA submit.
        fasta_resp = client.post(
            '/api/profile/batch/fasta',
            json={
                'fasta_ids': [ref_id, fasta_b],
                'sample_names': ['fasta-a', 'fasta-b'],
                'input_display_names': ['batch-a.fasta', 'batch-b.fasta'],
                'db_path': db,
            },
        )
        assert fasta_resp.status_code == 200
        fasta_data = fasta_resp.json()
        assert fasta_data['total'] == 2 and len(fasta_data['samples']) == 2
        assert all(s['job_id'] and s['status'] == 'queued' for s in fasta_data['samples'])

    @pytest.mark.parametrize(
        ('endpoint', 'payload_kind', 'expected_status', 'expected_substr'),
        [
            ('/api/profile/batch/vcf', 'vcf_oversize', 422, '25'),
            ('/api/profile/batch/vcf', 'vcf_mismatch', 422, ''),
            ('/api/profile/batch/vcf', 'bam_mismatch', 422, 'bam_ids and vcf_ids must have the same length.'),
            ('/api/profile/batch/fasta', 'fasta_oversize', 422, '25'),
            ('/api/profile/batch/vcf', 'missing_vcf', 404, "VCF file not found for sample 'sample-b'."),
            ('/api/profile/batch/fasta', 'missing_fasta', 404, "FASTA file not found for sample 'fasta-b'."),
            ('/api/profile/batch/vcf', 'missing_bam', 404, 'BAM file not found.'),
        ],
    )
    def test_batch_validation_errors_reject_before_enqueue(
        self,
        client: TestClient,
        sync_queue: Queue,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
        monkeypatch: pytest.MonkeyPatch,
        endpoint: str,
        payload_kind: str,
        expected_status: int,
        expected_substr: str,
    ) -> None:
        db = default_db_name(startup_config)
        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        enqueued = _spy_enqueue(sync_queue, monkeypatch)

        payloads: dict[str, dict[str, Any]] = {
            'vcf_oversize': {
                'vcf_ids': [vcf_id] * 26,
                'sample_names': [f's-{i}' for i in range(26)],
                'reference_id': 'nonexistent-ref-id',
                'db_path': db,
            },
            'vcf_mismatch': {
                'vcf_ids': [vcf_id, vcf_id],
                'sample_names': ['only-one'],
                'reference_id': 'nonexistent-ref-id',
                'db_path': db,
            },
            'bam_mismatch': {
                'vcf_ids': [vcf_id, vcf_id],
                'sample_names': ['sample-a', 'sample-b'],
                'reference_id': 'nonexistent-ref-id',
                'db_path': db,
                'bam_ids': ['nonexistent-bam-id'],
            },
            'fasta_oversize': {
                'fasta_ids': [ref_id] * 26,
                'sample_names': [f'f-{i}' for i in range(26)],
                'db_path': db,
            },
            'missing_vcf': {
                'vcf_ids': [vcf_id, 'nonexistent-missing-vcf-id'],
                'sample_names': ['sample-a', 'sample-b'],
                'reference_id': ref_id,
                'db_path': db,
            },
            'missing_fasta': {
                'fasta_ids': [ref_id, 'nonexistent-missing-fasta-id'],
                'sample_names': ['fasta-a', 'fasta-b'],
                'db_path': db,
            },
            'missing_bam': {
                'vcf_ids': [vcf_id],
                'sample_names': ['sample-a'],
                'reference_id': ref_id,
                'db_path': db,
                'bam_ids': ['nonexistent-bam-id'],
            },
        }
        resp = client.post(endpoint, json=payloads[payload_kind])
        assert resp.status_code == expected_status
        if expected_substr:
            assert expected_substr in str(resp.json())
        assert enqueued == []

    def test_batch_vcf_max_batch_size_uses_env_override(
        self,
        startup_config: StartupConfig,
        sync_queue: Queue,
        web_sample_vcf: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_MAX_BATCH_SIZE', '1')
        client = make_client(startup_config, queue=sync_queue)
        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        resp = client.post(
            '/api/profile/batch/vcf',
            json={
                'vcf_ids': [vcf_id, vcf_id],
                'sample_names': ['sample-a', 'sample-b'],
                'reference_id': 'nonexistent-ref-id',
                'db_path': default_db_name(startup_config),
            },
        )
        assert resp.status_code == 422
        assert 'maximum of 1 samples per batch' in resp.json()['detail']

    def test_batch_vcf_bam_id_wiring_and_job_record_tracking(
        self,
        client: TestClient,
        sync_queue: Queue,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db = default_db_name(startup_config)
        vcf2 = startup_config.uploads_dir / 'sample2.vcf'
        vcf2.write_text(web_sample_vcf.read_text())
        bam1 = write_minimal_bam(startup_config.uploads_dir / 'sample.bam')
        bam2 = write_minimal_bam(startup_config.uploads_dir / 'sample2.bam')

        vcf_a = upload_file(client, web_sample_vcf, 'vcf')
        vcf_b = upload_file(client, vcf2, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        bam_a = upload_file(client, bam1, 'bam')
        bam_b = upload_file(client, bam2, 'bam')
        captured = _spy_enqueue(sync_queue, monkeypatch)

        # 1. Full-length bam_ids wires distinct uploaded BAM paths to each sample.
        r1 = client.post(
            '/api/profile/batch/vcf',
            json={
                'vcf_ids': [vcf_a, vcf_b],
                'sample_names': ['s1', 's2'],
                'reference_id': ref_id,
                'db_path': db,
                'bam_ids': [bam_a, bam_b],
            },
        )
        assert r1.status_code == 200
        paths1 = [call.get('bam_path') for call in captured]
        assert len(paths1) == 2 and all(p and Path(p).parent == startup_config.uploads_dir for p in paths1)
        assert paths1[0] != paths1[1]

        # 2. Mixed [bam_a, None] wires selectively and records only non-None bam_id on job record (WA-041).
        captured.clear()
        r2 = client.post(
            '/api/profile/batch/vcf',
            json={
                'vcf_ids': [vcf_a, vcf_b],
                'sample_names': ['s1', 's2'],
                'reference_id': ref_id,
                'db_path': db,
                'bam_ids': [bam_a, None],
            },
        )
        assert r2.status_code == 200
        assert captured[0].get('bam_path') is not None
        assert Path(captured[0]['bam_path']).parent == startup_config.uploads_dir
        assert captured[1].get('bam_path') is None
        samples2 = r2.json()['samples']
        rec1 = fetch_owned_record('job', samples2[0]['job_id'])
        rec2 = fetch_owned_record('job', samples2[1]['job_id'])
        assert rec1 is not None and bam_a in rec1.fields.get('upload_ids', '').split(',')
        assert rec2 is not None and bam_a not in rec2.fields.get('upload_ids', '').split(',')

        # 3. Omitting bam_ids passes bam_path=None for every job.
        captured.clear()
        r3 = client.post(
            '/api/profile/batch/vcf',
            json={'vcf_ids': [vcf_a, vcf_a], 'sample_names': ['s1', 's2'], 'reference_id': ref_id, 'db_path': db},
        )
        assert r3.status_code == 200
        assert [call.get('bam_path') for call in captured] == [None, None]

    def test_batch_fasta_sample_quota_skips_redis_when_env_missing_and_uses_configured_url(
        self, client: TestClient, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db = default_db_name(startup_config)
        fasta_id = upload_bytes(client, f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode(), 'fasta', 'quota.fasta')
        pool_urls: list[str] = []

        class _FakePool:
            def __init__(self, url: str) -> None:
                self.url = url
                self.connection_kwargs: dict[str, object] = {}

            def disconnect(self) -> None:
                pass

        fake_redis = fakeredis.FakeStrictRedis()

        def _fake_from_url(cls: Any, url: str, **_kw: Any) -> _FakePool:
            pool_urls.append(url)
            return _FakePool(url)

        monkeypatch.delenv('REDIS_URL', raising=False)
        monkeypatch.setattr(rate_limit_module, '_current_window_minute', lambda: 1_000_000)
        monkeypatch.setattr(redis_pkg.ConnectionPool, 'from_url', classmethod(_fake_from_url))
        monkeypatch.setattr('web.backend.services.session.redis.Redis', lambda **_kw: fake_redis)

        assert client.post(
            '/api/profile/batch/fasta',
            json={'fasta_ids': ['nonexistent-fasta-id'], 'sample_names': ['a'], 'db_path': db},
        ).status_code == 404
        assert pool_urls == []

        assert client.post(
            '/api/profile/batch/fasta',
            json={'fasta_ids': [fasta_id], 'sample_names': ['a'], 'db_path': db},
        ).status_code == 200
        assert pool_urls == []

        configured_url = 'redis://127.0.0.1:6379/5'
        monkeypatch.setenv('REDIS_URL', configured_url)
        assert client.post(
            '/api/profile/batch/fasta',
            json={'fasta_ids': [fasta_id], 'sample_names': ['b'], 'db_path': db},
        ).status_code == 200
        assert pool_urls == [configured_url]

    def test_failed_enqueue_rolls_back_job_record(self, startup_config: StartupConfig) -> None:
        recorded_job_ids: list[str] = []

        class _FailingQueue:
            def enqueue(self, *_args: Any, **kwargs: Any) -> Any:
                recorded_job_ids.append(kwargs['job_id'])
                raise RuntimeError('broker down')

        client = make_client(startup_config, queue=_FailingQueue(), raise_server_exceptions=False)  # type: ignore[arg-type]
        resp = client.post('/api/profile/fasta', json={'use_example': True, 'sample': 'fail'})
        assert resp.status_code == 500
        assert len(recorded_job_ids) == 1
        assert fetch_owned_record('job', recorded_job_ids[0]) is None


class TestBatchRegenerateEndpoints:
    """Batch regenerate-from-JSON endpoint: /api/regenerate/batch."""

    def _results_json_upload_id(
        self, client: TestClient, web_sample_vcf: Path, web_sample_ref_fasta: Path, sample_name: str,
    ) -> str:
        result = profile_vcf_result(
            client, web_sample_vcf, web_sample_ref_fasta, sample=sample_name, display_name=f'{sample_name}.vcf',
        )
        raw = client.get('/api/artifact', params={'artifact_id': result['report_json_path']}).content
        return upload_bytes(client, raw, 'json', f'{sample_name}.results.json')

    def test_batch_regenerate_submit_and_resolve_artifacts(
        self,
        client: TestClient,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
    ) -> None:
        json_a = self._results_json_upload_id(client, web_sample_vcf, web_sample_ref_fasta, 'batch-regen-a')
        json_b = self._results_json_upload_id(client, web_sample_vcf, web_sample_ref_fasta, 'batch-regen-b')

        resp = client.post(
            '/api/regenerate/batch',
            json={
                'json_ids': [json_a, json_b],
                'sample_names': ['regen-a', 'regen-b'],
                'input_display_names': ['sample-a.results.json', 'sample-b.results.json'],
                'database_id': default_db_name(startup_config),
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data['total'] == 2 and len(data['samples']) == 2
        for entry in data['samples']:
            assert entry['job_id'] and entry['status'] == 'queued'
            payload = poll_job(client, entry['job_id'])
            assert payload['status'] == 'succeeded', payload
            res = payload['result']
            assert res['mode'] == 'regenerate-json'
            assert res['report_html_path'] and res['report_json_path'] and res['report_pdf_path']

    def test_batch_regenerate_validation_errors_and_rate_limit(
        self,
        client: TestClient,
        sync_queue: Queue,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db = default_db_name(startup_config)
        json_id = self._results_json_upload_id(client, web_sample_vcf, web_sample_ref_fasta, 'batch-regen-val')
        enqueued = _spy_enqueue(sync_queue, monkeypatch)

        mismatch = client.post(
            '/api/regenerate/batch',
            json={'json_ids': [json_id, json_id], 'sample_names': ['only-one'], 'database_id': db},
        )
        assert mismatch.status_code == 422
        assert 'json_ids and sample_names must have the same length.' in mismatch.json()['detail']

        oversize = client.post(
            '/api/regenerate/batch',
            json={'json_ids': [json_id] * 26, 'sample_names': [f'r-{i}' for i in range(26)], 'database_id': db},
        )
        assert oversize.status_code == 422
        assert '25' in str(oversize.json())

        missing = client.post(
            '/api/regenerate/batch',
            json={'json_ids': [json_id, 'nonexistent-json-id'], 'sample_names': ['a', 'b'], 'database_id': db},
        )
        assert missing.status_code == 404
        assert 'JSON file not found for sample' in missing.json()['detail']
        assert enqueued == []

        # Exhaust per-minute sample quota -> 429.
        monkeypatch.delenv('REDIS_URL', raising=False)
        monkeypatch.setattr(rate_limit_module, '_rate_limit_key', lambda _req: 'ip:testclient')
        monkeypatch.setattr(rate_limit_module, '_current_window_minute', lambda: 1_000_000)
        _SAMPLE_QUOTA_COUNTER.clear()
        _SAMPLE_QUOTA_COUNTER[('ip:testclient', 1_000_000)] = WEB_BACKEND_CONFIG.defaults.max_batch_size

        limited = client.post(
            '/api/regenerate/batch',
            json={'json_ids': [json_id], 'sample_names': ['regen-ratelimit'], 'database_id': db},
        )
        assert limited.status_code == 429
