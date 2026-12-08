"""API tests for health, catalog, upload, single-profile, artifact, regenerate, and session cleanup routes."""

from __future__ import annotations

import importlib.metadata
import io
import json
import shutil
import sqlite3
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from rq import Queue
from rq.exceptions import NoSuchJobError
from rq.serializers import JSONSerializer

from tests.backend.conftest import (
    default_db_name,
    download_artifact_json,
    establish_session,
    make_client,
    poll_job,
    profile_vcf_result,
    upload_bytes,
    upload_file,
    write_project_uuid,
)
from tests.conftest import MINIMAL_BAM_BYTES, TINY_REF_NAME, TINY_REF_SEQ
from web.backend.artifact_kinds import ARTIFACT_KINDS, ARTIFACT_RESULT_FIELDS
from web.backend.config import WEB_BACKEND_CONFIG
from web.backend.main import create_app
from web.backend.routes.artifacts import _deduplicate_archive_name
from web.backend.services.browse import _extract_display_algorithms
from web.backend.services.session import (
    fetch_owned_record,
    record_artifact,
    record_job,
    reset_memory_stores,
)
from web.backend.startup_config import StartupConfig, build_project_db_uuid_index


@pytest.fixture(autouse=True)
def _reset_session_stores() -> Any:
    reset_memory_stores()
    yield
    reset_memory_stores()


class TestHealthAndUiConfig:
    """Health, readiness, root mount coexistence, and UI config endpoints."""

    def test_client_uses_default_batch_size_with_ambient_override(
        self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_MAX_BATCH_SIZE', '100')
        test_client = request.getfixturevalue('client')
        assert test_client.get('/api/ui/config').json()['data']['batch_max_samples'] == (
            WEB_BACKEND_CONFIG.defaults.max_batch_size
        )

    def test_health_and_root_do_not_shadow_api(self, startup_config: StartupConfig) -> None:
        client = TestClient(create_app(startup_config=startup_config))
        root_resp = client.get('/')
        api_resp = client.get('/api/health')

        assert api_resp.status_code == 200
        assert api_resp.json()['status'] == 'ok'
        if root_resp.status_code == 200:
            assert 'text/html' in root_resp.headers['content-type']
        else:
            assert root_resp.status_code == 404

    def test_readiness_ok_unreachable_and_malformed_redis_url(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        redis_client = Mock()
        redis_client.ping.return_value = True
        monkeypatch.setattr('web.backend.routes.health.redis.Redis.from_url', lambda *_a, **_kw: redis_client)
        client = TestClient(create_app(startup_config=startup_config))

        ok = client.get('/api/readiness')
        assert ok.status_code == 200
        payload = ok.json()
        assert payload['status'] == 'ok'
        assert payload['data']['redis']['connected'] is True
        assert payload['data']['project_databases']['ready'] is True
        assert payload['data']['project_databases']['count'] >= 1

        redis_client.ping.side_effect = RuntimeError('redis connection failed')
        down = client.get('/api/readiness')
        assert down.status_code == 503
        down_payload = down.json()
        assert down_payload['status'] == 'error'
        assert down_payload['data']['redis']['connected'] is False
        assert down_payload['data']['project_databases']['ready'] is True
        assert 'redis_unreachable' in down_payload['data']['diagnostics']

        monkeypatch.undo()
        monkeypatch.setenv('REDIS_URL', 'not-a-valid-redis-url')
        bad_url = client.get('/api/readiness')
        assert bad_url.status_code == 503
        assert 'redis_unreachable' in bad_url.json()['data']['diagnostics']

    def test_ui_config_reports_version_and_respects_batch_size_override(
        self, startup_config: StartupConfig, sync_queue: Queue, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_MAX_BATCH_SIZE', '7')
        client = make_client(startup_config, queue=sync_queue)

        resp = client.get('/api/ui/config')
        assert resp.status_code == 200
        data = resp.json()['data']
        assert data['cli_version'] == importlib.metadata.version('respro')
        assert data['batch_max_samples'] == 7
        assert data['sample_limit_per_minute'] == 7
        assert data['artifact_bundle_max_artifacts'] == min(
            len(ARTIFACT_KINDS) * 7,
            WEB_BACKEND_CONFIG.defaults.path_list_max_length,
        )


class TestJobStatusAndCancel:
    """Job polling status mapping and cancellation routes."""

    @pytest.mark.parametrize(
        ('rq_status', 'expected_api_status'),
        [
            ('queued', 'queued'),
            ('deferred', 'queued'),
            ('scheduled', 'queued'),
            ('started', 'running'),
            ('finished', 'succeeded'),
            ('failed', 'failed'),
            ('stopped', 'failed'),
            ('canceled', 'failed'),
            ('unknown', 'queued'),
        ],
    )
    def test_job_status_maps_rq_statuses_to_stable_api_contract(
        self,
        client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        rq_status: str,
        expected_api_status: str,
    ) -> None:
        session_hash = establish_session(client)
        record_job(session_hash=session_hash, upload_ids=[], job_id='test-job-id')

        job = Mock()
        job.get_status.return_value = rq_status
        job.return_value.return_value = {'report_html_path': '/tmp/example.report.html'}
        monkeypatch.setattr('web.backend.routes.jobs.Job.fetch', lambda *_a, **_kw: job)

        resp = client.get('/api/jobs/test-job-id')
        assert resp.status_code == 200
        payload = resp.json()
        assert payload['job_id'] == 'test-job-id'
        assert payload['status'] == expected_api_status
        if expected_api_status == 'succeeded':
            assert isinstance(payload['result'], dict)
            assert payload['result']['report_html_path']
        else:
            assert payload['result'] is None

    def test_job_status_failed_without_exc_info_and_missing_id(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session_hash = establish_session(client)
        record_job(session_hash=session_hash, upload_ids=[], job_id='test-job-id')

        job = Mock()
        job.get_status.return_value = 'failed'
        job.return_value.return_value = None
        monkeypatch.setattr('web.backend.routes.jobs.Job.fetch', lambda *_a, **_kw: job)
        failed = client.get('/api/jobs/test-job-id')
        assert failed.status_code == 200
        assert failed.json()['status'] == 'failed'
        assert failed.json()['error'] == 'The operation failed on the server.'

        def _raise_missing(*_a: Any, **_kw: Any) -> Any:
            raise NoSuchJobError('missing')

        monkeypatch.setattr('web.backend.routes.jobs.Job.fetch', _raise_missing)
        missing = client.get('/api/jobs/missing-job-id')
        assert missing.status_code == 404
        assert missing.json() == {'detail': 'Job not found.'}

    def test_cancel_job_unknown_queued_and_started(
        self, client: TestClient, sync_queue: Queue, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        unknown = client.delete('/api/jobs/does-not-exist')
        assert unknown.status_code == 404
        assert unknown.json()['detail'] == 'Job not found.'

        session_hash = establish_session(client)
        record_job(session_hash=session_hash, upload_ids=[], job_id='test-job-id')

        queued_job = Mock()
        queued_job.get_status.return_value = 'queued'
        monkeypatch.setattr('web.backend.routes.jobs.Job.fetch', lambda *_a, **_kw: queued_job)
        assert client.delete('/api/jobs/test-job-id').status_code == 204
        queued_job.cancel.assert_called_once_with()

        started_job = Mock()
        started_job.get_status.return_value = 'started'
        stop_mock = Mock()
        monkeypatch.setattr('web.backend.routes.jobs.Job.fetch', lambda *_a, **_kw: started_job)
        monkeypatch.setattr('web.backend.routes.jobs.send_stop_job_command', stop_mock)
        assert client.delete('/api/jobs/test-job-id').status_code == 204
        stop_mock.assert_called_once_with(sync_queue.connection, 'test-job-id', serializer=JSONSerializer)


class TestCatalogRoutes:
    """Rules, mutations, databases metadata, and algorithm display helpers."""

    def test_rules_and_undefined_reference_filter(self, client: TestClient) -> None:
        resp = client.get('/api/rules')
        assert resp.status_code == 200
        rules = resp.json()['data']['items']
        assert len(rules) >= 1
        assert rules[0]['feature'] == 'gag'

        undef = client.get('/api/rules', params={'reference': 'undefined'})
        assert undef.status_code == 200
        assert undef.json()['data']['count'] >= 1

    def test_databases_metadata_and_example_flag(
        self, client: TestClient, startup_config: StartupConfig,
    ) -> None:
        initial = client.get('/api/databases')
        assert initial.status_code == 200
        payload = initial.json()['data']
        assert payload['count'] == 1
        db_item = payload['items'][0]
        assert db_item['display_name']
        assert 'created_at' in db_item
        assert 'supported_organisms' in db_item
        assert db_item['has_example'] is False
        assert db_item['metadata']['tags'] == []

        project_db = sorted(startup_config.project_databases_dir.glob('*.db'))[0]
        with sqlite3.connect(project_db) as conn:
            conn.execute(
                'UPDATE project SET metadata_maintainers = ?, metadata_contact = ?, '
                'metadata_license = ?, metadata_tags = ?, example_fasta = ? WHERE id = 1',
                ('Alice; Bob', 'team@example.org', 'MIT', 'HIV; clinical', '>example\nATGAAAGCT\n'),
            )

        updated = client.get('/api/databases').json()['data']['items'][0]
        assert updated['metadata']['maintainers'] == 'Alice; Bob'
        assert updated['metadata']['contact'] == 'team@example.org'
        assert updated['metadata']['license'] == 'MIT'
        assert updated['metadata']['tags'] == ['HIV', 'clinical']
        assert updated['has_example'] is True

    def test_mutations_endpoint_alias_and_drug_groups(
        self, client: TestClient, startup_config: StartupConfig,
    ) -> None:
        project_db = sorted(startup_config.project_databases_dir.glob('*.db'))[0]
        with sqlite3.connect(project_db) as conn:
            conn.execute('UPDATE drug SET name = ?, alias = ? WHERE id = 1', ('Acyclovir', 'ACV'))
            conn.execute(
                'INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) VALUES (?, ?, ?)',
                (1, 'drug_groups', json.dumps({'name': 'drug_groups', 'groups': {'Nucleoside analogues': ['Acyclovir']}})),
            )

        resp = client.get('/api/mutations')
        assert resp.status_code == 200
        payload = resp.json()['data']
        assert payload['count'] >= 1
        assert {'formula_items', 'formula_count', 'formula_columns'}.issubset(payload)
        assert payload['items'][0]['drug'] == 'Acyclovir'
        assert payload['items'][0]['drug_group'] == 'Nucleoside analogues'
        assert payload['plot_meta']['drug_aliases']['acyclovir'] == 'ACV'
        assert payload['plot_meta']['drug_groups']['acyclovir'] == 'Nucleoside analogues'
        if payload['formula_count'] > 0:
            assert 'normalized_expression' in payload['formula_columns']

    def test_extract_display_algorithms_drug_thresholds(self) -> None:
        with_dt = _extract_display_algorithms([{
            'name': 'drug_interpretation',
            'method': 'by_score',
            'thresholds': {'resistant': 1},
            'drug_thresholds': [{'reference': 'ref1', 'drug': 'ACV', 'thresholds': {'resistant': 2}}],
        }])
        assert with_dt['drug_interpretation'][0]['drug_thresholds'] == [
            {'reference': 'ref1', 'drug': 'ACV', 'thresholds': {'resistant': 2}},
        ]

        without_dt = _extract_display_algorithms([
            {'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}},
        ])
        assert 'drug_thresholds' not in without_dt['drug_interpretation'][0]


class TestUploadRoutes:
    """Valid and invalid uploads across FASTA, VCF, BAM, and results JSON."""

    @pytest.mark.parametrize(
        ('file_type', 'filename', 'content', 'mime'),
        [
            ('fasta', 'sample.fasta', b'>seq1\nATCGATCG\n>seq2\nATCGATCG\n', 'text/plain'),
            ('vcf', 'sample.vcf', b'##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\n', 'text/plain'),
            ('bam', 'sample.bam', MINIMAL_BAM_BYTES, 'application/octet-stream'),
            (
                'json',
                'sample.results.json',
                json.dumps({
                    'format_version': 2,
                    'run': {
                        'project_name': 'demo',
                        'reference_name': 'tiny_ref',
                        'sample_name': 'sample1',
                        'vcf_path': 'sample.vcf',
                        'total_variants': 0,
                        'variants_in_cds': 0,
                        'resistance_hits': 0,
                        'created_at': '2026-04-21T10:00:00',
                    },
                    'variant_result': [],
                    'coverage_gap': [],
                    'formula_rule_hit': [],
                    'sample_classification': [],
                }).encode('utf-8'),
                'application/json',
            ),
        ],
    )
    def test_upload_valid_files_success(
        self,
        client: TestClient,
        startup_config: StartupConfig,
        file_type: str,
        filename: str,
        content: bytes,
        mime: str,
    ) -> None:
        resp = client.post(f'/api/upload/{file_type}', files={'file': (filename, content, mime)})
        assert resp.status_code == 200
        payload = resp.json()
        assert payload['file_type'] == file_type
        assert payload['size_bytes'] == len(content)
        assert payload['upload_id']
        uploaded = list(startup_config.uploads_dir.iterdir())
        assert any(f.is_file() and (file_type == 'json' or f.read_bytes() == content) for f in uploaded)

    @pytest.mark.parametrize(
        ('file_type', 'filename', 'content', 'mime', 'expected_detail'),
        [
            ('fasta', 'empty.fasta', b'', 'text/plain', 'empty'),
            ('fasta', 'invalid.fasta', b'>seq\nATCG\x00ATCG\n', 'text/plain', 'Unsupported FASTA format. Upload a plain-text FASTA file.'),
            ('vcf', 'invalid.vcf', b'this is not a valid vcf file\n', 'text/plain', 'Unsupported VCF format. Upload a VCF with standard headers such as ##fileformat and #CHROM.'),
            ('vcf', 'nochrom.vcf', b'##fileformat=VCFv4.2\n1\t10\t.\tA\tG\n', 'text/plain', 'Unsupported VCF format. Upload a VCF with standard headers such as ##fileformat and #CHROM.'),
            ('vcf', 'bin.vcf', b'##fileformat=VCFv4.2\n#CHROM\tPOS\x00\n', 'text/plain', 'Unsupported VCF format. Upload a plain-text VCF file.'),
            (
                'vcf',
                'long.vcf',
                f'##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\n1\t10\t.\tA\t{"A" * 100_001}\n'.encode(),
                'text/plain',
                'Unsupported VCF format. Input contains an excessively long line.',
            ),
            ('bam', 'bad-magic.bam', b'\xff\xff' + b'\x00' * 100, 'application/octet-stream', 'Unsupported BAM format. Upload a BGZF-compressed BAM file.'),
            ('bam', 'bad-bgzf.bam', b'\x1f\x8b\x08\x00' + b'\x00' * 64, 'application/octet-stream', 'Unsupported BAM format. Upload a BGZF-compressed BAM file.'),
            ('json', 'invalid.results.json', b'{"run": {}}', 'application/json', 'Unsupported JSON format'),
        ],
    )
    def test_upload_invalid_files_rejected(
        self,
        client: TestClient,
        file_type: str,
        filename: str,
        content: bytes,
        mime: str,
        expected_detail: str,
    ) -> None:
        resp = client.post(f'/api/upload/{file_type}', files={'file': (filename, content, mime)})
        assert resp.status_code == 400
        assert expected_detail.lower() in resp.json()['detail'].lower()


class TestSingleProfileAndArtifacts:
    """Single FASTA/VCF profiling, artifact downloads, bundles, and error paths."""

    def test_profile_fasta_and_example_modes(
        self, client: TestClient, startup_config: StartupConfig, web_sample_ref_fasta: Path,
    ) -> None:
        fasta_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        submit = client.post(
            '/api/profile/fasta',
            json={'fasta_id': fasta_id, 'input_display_name': 'original-upload.fasta', 'sample': 'web-fasta'},
        )
        assert submit.status_code == 200
        payload = poll_job(client, submit.json()['job_id'])
        assert payload['status'] == 'succeeded'
        result = payload['result']
        default_db = default_db_name(startup_config)
        assert result['database_id'] == default_db
        assert result['sample_name'] == 'web-fasta'
        assert result['run_id'] is None
        for redacted in ('database_path', 'input_path', 'reference_fasta_path'):
            assert redacted not in result
        assert result['report_html_path'] and result['report_json_path'] and result['report_pdf_path']

        report_resp = client.get('/api/report', params={'artifact_id': result['report_html_path']})
        assert report_resp.status_code == 200
        assert report_resp.headers['content-type'].startswith('text/html')
        assert report_resp.content.lstrip()[:5].lower().startswith(b'<html') or b'<!doctype' in report_resp.content.lower()
        assert download_artifact_json(client, result['report_json_path'])['run']['vcf_path'] == 'original-upload.fasta'

        # use_example=True fails cleanly when no example is stored.
        missing_ex = client.post('/api/profile/fasta', json={'use_example': True, 'sample': 'web-example'})
        assert missing_ex.status_code == 200
        missing_payload = poll_job(client, missing_ex.json()['job_id'])
        assert missing_payload['status'] == 'failed'
        assert 'example' in (missing_payload.get('error') or '').lower()

        # Storing an example enables use_example=True without an uploaded FASTA.
        project_db = startup_config.project_databases_dir / default_db
        with sqlite3.connect(project_db) as conn:
            conn.execute('UPDATE project SET example_fasta = ? WHERE id = 1', (f'>stored_example\n{TINY_REF_SEQ}\n',))
        ok_ex = client.post('/api/profile/fasta', json={'use_example': True, 'sample': 'web-example'})
        assert ok_ex.status_code == 200, ok_ex.text
        ok_payload = poll_job(client, ok_ex.json()['job_id'])
        assert ok_payload['status'] == 'succeeded', ok_payload
        assert ok_payload['result']['database_id'] == default_db
        assert ok_payload['result']['sample_name'] == 'web-example'

    def test_profile_vcf_artifacts_bundle_and_registry_drift_guard(
        self,
        client: TestClient,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
    ) -> None:
        result = profile_vcf_result(
            client, web_sample_vcf, web_sample_ref_fasta, sample='web-vcf', display_name='original-upload.vcf',
        )
        assert result['sample_name'] == 'web-vcf'
        assert result['run_id'] is None
        assert result['database_id'] == default_db_name(startup_config)
        for redacted in ('database_path', 'input_path', 'reference_fasta_path'):
            assert redacted not in result

        # Registry drift guard: every *_path field matches ARTIFACT_RESULT_FIELDS and artifact_ids order.
        assert {k for k in result if k.endswith('_path')} == set(ARTIFACT_RESULT_FIELDS)
        assert result['artifact_ids'] == [result[kind.result_field] for kind in ARTIFACT_KINDS]
        for artifact_id in result['artifact_ids']:
            assert client.get('/api/artifact', params={'artifact_id': artifact_id}).status_code == 200

        # HTML report + JSON + PDF + TSV downloads.
        assert client.get('/api/report', params={'artifact_id': result['report_html_path']}).status_code == 200
        assert download_artifact_json(client, result['report_json_path'])['run']['vcf_path'] == 'original-upload.vcf'

        pdf = client.get('/api/artifact', params={'artifact_id': result['report_pdf_path']})
        assert pdf.status_code == 200
        assert pdf.headers['content-type'].startswith('application/pdf')
        assert 'filename="original-upload.pdf"' in pdf.headers['content-disposition']
        assert pdf.content.startswith(b'%PDF')

        tsv = client.get('/api/artifact', params={'artifact_id': result['report_tsv_path']})
        assert tsv.status_code == 200
        assert tsv.headers['content-type'].startswith('text/tab-separated-values')
        assert 'filename="original-upload.tsv"' in tsv.headers['content-disposition']
        tsv_text = tsv.content.decode('utf-8')
        assert tsv_text.splitlines()[0].startswith('reference\tgene\tnt_mut')
        assert 'TestDrug' in tsv_text

        # Multi-artifact ZIP bundle + duplicate ID deduplication.
        bundle = client.post(
            '/api/artifact-bundle',
            json={
                'artifact_ids': [
                    result['report_json_path'],
                    result['report_pdf_path'],
                    result['report_tsv_path'],
                    result['report_json_path'],
                ],
            },
        )
        assert bundle.status_code == 200
        assert bundle.headers['content-type'] == 'application/zip'
        assert 'respro-batch-artifacts.zip' in bundle.headers['content-disposition']
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            assert set(archive.namelist()) == {'original-upload.json', 'original-upload.pdf', 'original-upload.tsv'}
            assert len(archive.namelist()) == 3
            assert json.loads(archive.read('original-upload.json').decode('utf-8'))['run']['sample_name'] == 'web-vcf'

    def test_profile_vcf_repeated_runs_and_alternate_database(
        self,
        client: TestClient,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
    ) -> None:
        primary_db = startup_config.project_databases_dir / default_db_name(startup_config)
        alternate_db = startup_config.project_databases_dir / 'alternate.db'
        shutil.copy2(primary_db, alternate_db)

        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        first = poll_job(
            client,
            client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': ref_id, 'sample': 'repeat'}).json()['job_id'],
        )['result']
        second = poll_job(
            client,
            client.post(
                '/api/profile/vcf',
                json={'vcf_id': vcf_id, 'reference_id': ref_id, 'database_id': alternate_db.name, 'sample': 'repeat'},
            ).json()['job_id'],
        )['result']

        assert second['database_id'] == alternate_db.name
        for field in ('report_html_path', 'report_json_path', 'report_pdf_path'):
            assert first[field] != second[field]
        assert client.get('/api/report', params={'artifact_id': first['report_html_path']}).status_code == 200
        assert client.get('/api/report', params={'artifact_id': second['report_html_path']}).status_code == 200

    def test_profile_vcf_reference_mismatch_error(
        self, client: TestClient, startup_config: StartupConfig, web_sample_ref_fasta: Path,
    ) -> None:
        mismatch_vcf = startup_config.uploads_dir / 'mismatch.vcf'
        mismatch_vcf.write_text(
            '##fileformat=VCFv4.2\n'
            '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">\n'
            '##INFO=<ID=DP,Number=1,Type=Integer,Description="Read Depth">\n'
            '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
            'other_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n',
        )
        vcf_id = upload_file(client, mismatch_vcf, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        submit = client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': ref_id, 'sample': 'mismatch'})
        assert submit.status_code == 200

        payload = poll_job(client, submit.json()['job_id'])
        assert payload['status'] == 'failed'
        assert payload['error'] == (
            'VCF CHROM(s) have no matching reference FASTA record: other_ref. '
            "VCF CHROMs=['other_ref'], FASTA records=['tiny_ref']. "
            'Provide a reference FASTA whose record headers cover every VCF CHROM.'
        )

    def test_profile_vcf_enqueues_with_timeout_and_retry_defaults(
        self, startup_config: StartupConfig, web_sample_vcf: Path, web_sample_ref_fasta: Path,
    ) -> None:
        queue = Mock()
        queue.enqueue.return_value = Mock(id='test-job-id')
        client = make_client(startup_config, queue=queue)

        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        resp = client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': ref_id, 'sample': 'queue-defaults'})
        assert resp.status_code == 200
        _args, kwargs = queue.enqueue.call_args
        assert kwargs['job_timeout'] == WEB_BACKEND_CONFIG.defaults.job_timeout_seconds
        if WEB_BACKEND_CONFIG.defaults.job_retry_max > 0:
            assert kwargs['retry'].max == WEB_BACKEND_CONFIG.defaults.job_retry_max
        else:
            assert 'retry' not in kwargs

    def test_profile_and_artifact_not_found_errors(
        self, client: TestClient, web_sample_vcf: Path,
    ) -> None:
        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        cases = [
            (client.post('/api/profile/fasta', json={'fasta_id': 'nonexistent-id'}), 'FASTA file not found'),
            (client.post('/api/profile/vcf', json={'vcf_id': 'nonexistent-id', 'reference_id': 'nonexistent-id'}), 'VCF file not found'),
            (client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': 'nonexistent-id'}), 'Reference FASTA file not found'),
            (client.get('/api/artifact', params={'artifact_id': 'nonexistent-artifact-id'}), 'Artifact not found.'),
            (client.get('/api/report', params={'artifact_id': 'nonexistent-artifact-id'}), 'Report not found.'),
            (client.post('/api/artifact-bundle', json={'artifact_ids': ['nonexistent-artifact-id']}), 'Artifact not found.'),
        ]
        for resp, expected_detail in cases:
            assert resp.status_code == 404
            assert expected_detail in resp.json()['detail']

    def test_artifact_bundle_full_batch_parts_ownership_and_caps(
        self, client: TestClient, startup_config: StartupConfig, tmp_path: Path,
    ) -> None:
        session_hash = establish_session(client)

        # Full default batch fits in a single bundle request.
        full_batch_ids = []
        expected_files = {}
        for sample in range(WEB_BACKEND_CONFIG.defaults.max_batch_size):
            for kind in ARTIFACT_KINDS:
                path = startup_config.results_dir / f'sample-{sample}{kind.internal_suffix}'
                content = f'sample-{sample}-{kind.download_suffix}'
                path.write_text(content)
                expected_files[f'sample-{sample}{kind.download_suffix}'] = content
                full_batch_ids.append(record_artifact(
                    session_hash=session_hash, canonical_path=path, media_type=kind.media_type,
                ))
        assert len(set(full_batch_ids)) == len(full_batch_ids)
        full_bundle = client.post('/api/artifact-bundle', json={'artifact_ids': full_batch_ids})
        assert full_bundle.status_code == 200, full_bundle.text
        with zipfile.ZipFile(io.BytesIO(full_bundle.content)) as archive:
            assert set(archive.namelist()) == set(expected_files)
            for name, content in expected_files.items():
                assert archive.read(name).decode() == content

        # Multi-part bundles never overwrite conflicting names and are deterministic across retries.
        filenames = [
            'sample.results.json', 'sample.results.json', 'sample_1.results.json',
            'sample.results.json', 'sample_1.results.json', 'part1-sample.results.json',
            'part2-sample.results.json', 'sample.results.json',
        ]
        part_ids = []
        for idx, filename in enumerate(filenames):
            subdir = startup_config.results_dir / str(idx)
            subdir.mkdir()
            path = subdir / filename
            path.write_text(f'artifact-{idx}')
            part_ids.append(record_artifact(session_hash=session_hash, canonical_path=path, media_type='application/json'))

        extracted = tmp_path / 'extracted'
        all_names: list[str] = []
        for part, start in enumerate(range(0, len(part_ids), 3), start=1):
            body = {'artifact_ids': part_ids[start:start + 3]}
            resp = client.post('/api/artifact-bundle', params={'part': part}, json=body)
            assert resp.status_code == 200, resp.text
            with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
                names = archive.namelist()
                all_names.extend(names)
                archive.extractall(extracted)
            retry = client.post('/api/artifact-bundle', params={'part': part}, json=body)
            assert retry.status_code == 200
            with zipfile.ZipFile(io.BytesIO(retry.content)) as archive:
                assert archive.namelist() == names

        assert all_names == [
            'part1-sample.json', 'part1-sample_1.json', 'part1-sample_1_1.json',
            'part2-sample.json', 'part2-sample_1.json', 'part2-part1-sample.json',
            'part3-part2-sample.json', 'part3-sample.json',
        ]
        assert {name: (extracted / name).read_text() for name in all_names} == {
            name: f'artifact-{idx}' for idx, name in enumerate(all_names)
        }

        # Invalid part params -> 422; another session's artifact -> 404.
        for bad_part in ('../other', '0', '-1'):
            assert client.post('/api/artifact-bundle', params={'part': bad_part}, json={'artifact_ids': ['unknown']}).status_code == 422

        private_path = startup_config.results_dir / 'private.results.json'
        private_path.write_text('private')
        other_id = record_artifact(session_hash='another-session', canonical_path=private_path, media_type='application/json')
        assert client.post('/api/artifact-bundle', params={'part': 1}, json={'artifact_ids': [other_id]}).status_code == 404

        # Derived cap: exactly cap passes validation (404 unresolved), cap + 1 returns 400.
        cap = min(len(ARTIFACT_KINDS) * WEB_BACKEND_CONFIG.defaults.max_batch_size, WEB_BACKEND_CONFIG.defaults.path_list_max_length)
        assert client.post('/api/artifact-bundle', json={'artifact_ids': [f'id-{i}' for i in range(cap)]}).status_code == 404
        over = client.post('/api/artifact-bundle', json={'artifact_ids': [f'id-{i}' for i in range(cap + 1)]})
        assert over.status_code == 400
        assert str(cap + 1) in over.json()['detail'] and str(cap) in over.json()['detail']

        # Multidot archive suffix deduplication.
        used: set[str] = set()
        assert _deduplicate_archive_name('sample.v1.html', used) == 'sample.v1.html'
        assert _deduplicate_archive_name('sample.v1.html', used) == 'sample.v1_1.html'


class TestRegenerateJson:
    """Single /api/regenerate/json end-to-end and UUID-based database routing."""

    def test_regenerate_from_json_end_to_end_and_uuid_routing(
        self,
        sync_queue: Queue,
        startup_config: StartupConfig,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
    ) -> None:
        primary_db = startup_config.project_databases_dir / default_db_name(startup_config)
        alternate_db = startup_config.project_databases_dir / 'z-regenerate-alt.db'
        shutil.copy2(primary_db, alternate_db)
        alternate_uuid = str(uuid4())
        write_project_uuid(alternate_db, alternate_uuid)

        reindexed_config = replace(
            startup_config,
            project_db_uuid_index=build_project_db_uuid_index(startup_config.project_databases_dir),
        )
        client = make_client(reindexed_config, queue=sync_queue)

        # Profile against alternate DB, then re-upload JSON bytes.
        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        profile_submit = client.post(
            '/api/profile/vcf',
            json={'vcf_id': vcf_id, 'reference_id': ref_id, 'database_id': alternate_db.name, 'sample': 'regen-src'},
        )
        assert profile_submit.status_code == 200
        profile_result = poll_job(client, profile_submit.json()['job_id'])['result']
        source_bytes = client.get('/api/artifact', params={'artifact_id': profile_result['report_json_path']}).content
        json_id = upload_bytes(client, source_bytes, 'json', 'sample.results.json')

        # 1. Auto-selects alternate DB by UUID when database_id omitted; produces HTML/JSON/PDF.
        regen1 = client.post('/api/regenerate/json', json={'json_id': json_id})
        assert regen1.status_code == 200
        res1 = poll_job(client, regen1.json()['job_id'])['result']
        assert res1['mode'] == 'regenerate-json'
        assert client.get('/api/report', params={'artifact_id': res1['report_html_path']}).status_code == 200
        assert client.get('/api/artifact', params={'artifact_id': res1['report_pdf_path']}).status_code == 200
        assert download_artifact_json(client, res1['report_json_path'])['run']['project_fingerprint'] == alternate_uuid

        # 2. Ignores mismatched database_id when JSON carries a known UUID.
        regen2 = client.post('/api/regenerate/json', json={'json_id': json_id, 'database_id': primary_db.name})
        assert regen2.status_code == 200
        res2 = poll_job(client, regen2.json()['job_id'])['result']
        assert download_artifact_json(client, res2['report_json_path'])['run']['project_fingerprint'] == alternate_uuid

        # 3. Unknown project_fingerprint returns 400.
        tampered = json.loads(source_bytes.decode('utf-8'))
        tampered['run']['project_fingerprint'] = 'missing-uuid-in-startup-index'
        tampered_id = upload_bytes(client, json.dumps(tampered).encode('utf-8'), 'json', 'tampered.results.json')
        bad = client.post('/api/regenerate/json', json={'json_id': tampered_id})
        assert bad.status_code == 400
        assert 'No project database found for JSON project_fingerprint' in bad.json()['detail']


class TestSessionCleanup:
    """Session cleanup removes uploads, artifacts, BAMs + confined .bai while protecting symlinks & unlink errors."""

    def test_session_cleanup_deletes_uploads_artifacts_bam_and_handles_bai_symlinks_and_unlink_errors(
        self,
        client: TestClient,
        startup_config: StartupConfig,
        web_sample_ref_fasta: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 1. Uploaded FASTA + generated HTML report are deleted and return 404 afterwards.
        fasta_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        submit = client.post(
            '/api/profile/fasta',
            json={'fasta_id': fasta_id, 'input_display_name': 'cleanup.fasta', 'sample': 'cleanup-fasta'},
        )
        assert submit.status_code == 200
        artifact_id = poll_job(client, submit.json()['job_id'])['result']['report_html_path']
        assert client.get('/api/report', params={'artifact_id': artifact_id}).status_code == 200

        cleanup = client.post('/api/session/cleanup', json={'upload_ids': [fasta_id], 'artifact_ids': [artifact_id]})
        assert cleanup.status_code == 200
        assert cleanup.json()['deleted_count'] == 2
        assert client.post('/api/profile/fasta', json={'fasta_id': fasta_id}).status_code == 404
        assert client.get('/api/report', params={'artifact_id': artifact_id}).status_code == 404

        # 2. Uploaded BAM + confined .bai deleted; subsequent VCF profile citing that BAM returns 404.
        bam1_id = upload_bytes(client, MINIMAL_BAM_BYTES, 'bam', 'one.bam')
        rec1 = fetch_owned_record('upload', bam1_id)
        assert rec1 is not None and rec1.canonical_path is not None
        bai1 = Path(f'{rec1.canonical_path}.bai')
        bai1.write_bytes(b'BAI')

        resp1 = client.post('/api/session/cleanup', json={'upload_ids': [bam1_id], 'artifact_ids': []})
        assert resp1.status_code == 200 and resp1.json()['deleted_count'] == 1
        assert not bai1.exists()

        vcf_id = upload_bytes(client, b'##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\n', 'vcf', 'x.vcf')
        ref_id = upload_bytes(client, b'>tiny_ref\nACGT\n', 'fasta', 'x.fasta')
        missing_bam = client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': ref_id, 'bam_id': bam1_id})
        assert missing_bam.status_code == 404
        assert 'BAM file not found' in missing_bam.json()['detail']

        # 3. Symlink .bai pointing outside uploads_dir is never unlinked.
        bam2_id = upload_bytes(client, MINIMAL_BAM_BYTES, 'bam', 'two.bam')
        rec2 = fetch_owned_record('upload', bam2_id)
        assert rec2 is not None and rec2.canonical_path is not None
        outside_bai = tmp_path / 'outside.bai'
        outside_bai.write_bytes(b'KEEP')
        bai2 = Path(f'{rec2.canonical_path}.bai')
        bai2.symlink_to(outside_bai)

        resp2 = client.post('/api/session/cleanup', json={'upload_ids': [bam2_id], 'artifact_ids': []})
        assert resp2.status_code == 200 and resp2.json()['deleted_count'] == 1
        assert bai2.is_symlink() and outside_bai.read_bytes() == b'KEEP'
        bai2.unlink(missing_ok=True)

        # 4. Unlink OSError preserves ownership record and reports deleted_count=0.
        fa_id = upload_bytes(client, f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode(), 'fasta', 'keep.fa')
        fa_rec = fetch_owned_record('upload', fa_id)
        assert fa_rec is not None and fa_rec.canonical_path is not None
        fa_path = Path(fa_rec.canonical_path)
        orig_unlink = Path.unlink

        def _fail_unlink(self_path: Path, missing_ok: bool = False) -> None:
            if self_path == fa_path:
                raise OSError('EACCES')
            orig_unlink(self_path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, 'unlink', _fail_unlink)
        resp3 = client.post('/api/session/cleanup', json={'upload_ids': [fa_id], 'artifact_ids': []})
        assert resp3.status_code == 200 and resp3.json()['deleted_count'] == 0
        assert fetch_owned_record('upload', fa_id) is not None
