"""Security, middleware, confinement, rate-limit, request-bounds, and lifecycle route tests."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import fakeredis
import pytest
import redis
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from rq import Queue

from tests.backend.conftest import (
    default_db_name,
    establish_session,
    make_client,
    profile_vcf_result,
    upload_bytes,
    upload_file,
)
from tests.conftest import MINIMAL_BAM_BYTES, TINY_REF_NAME, TINY_REF_SEQ
from web.backend import main as main_module
from web.backend import rate_limit as rate_limit_module
from web.backend.config import WEB_BACKEND_CONFIG
from web.backend.main import create_app
from web.backend.rate_limit import _SAMPLE_QUOTA_COUNTER, resolve_proxy_settings
from web.backend.services import session as session_service
from web.backend.services.session import (
    SESSION_COOKIE_NAME,
    SessionBackendError,
    record_artifact,
    record_upload,
    reset_memory_stores,
)
from web.backend.startup_config import ImprintConfig, StartupConfig, _validate_startup_policy


@pytest.fixture(autouse=True)
def _reset_state_each_test(monkeypatch: pytest.MonkeyPatch) -> Any:
    reset_memory_stores()
    _SAMPLE_QUOTA_COUNTER.clear()
    monkeypatch.setenv('RESPRO_WEB_MAINTAINED_BOOTSTRAP', 'false')
    yield
    reset_memory_stores()
    _SAMPLE_QUOTA_COUNTER.clear()


def _parse_csp_directives(header: str) -> dict[str, set[str]]:
    directives: dict[str, set[str]] = {}
    for part in header.split(';'):
        tokens = part.strip().split()
        if tokens:
            directives[tokens[0].lower()] = set(tokens[1:])
    return directives


class TestStartupPolicyAndNoApiToken:
    """No-API-token contract, deployment modes, proxy/port validation, and docs gating."""

    def test_no_api_token_surface_and_open_routes(
        self, startup_config: StartupConfig, sync_queue: Queue, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert not any(f.name == 'api_token' for f in dataclasses.fields(StartupConfig))
        assert not hasattr(main_module, 'require_api_token')
        assert not hasattr(main_module, '_extract_bearer_token')

        local_client = make_client(startup_config, queue=sync_queue)
        assert isinstance(local_client.get('/api/databases').json()['data']['items'], list)
        assert local_client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []}).status_code == 200

        fake_redis = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_redis)
        online_client = make_client(replace(startup_config, deployment_mode='online'), queue=sync_queue)
        online_resp = online_client.get('/api/databases')
        assert online_resp.status_code == 200
        assert isinstance(online_resp.json()['data']['items'], list)

    def test_startup_policy_modes_and_proxy_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _validate_startup_policy(deployment_mode='local')

        monkeypatch.delenv('RESPRO_WEB_TRUSTED_PROXIES', raising=False)
        assert resolve_proxy_settings() == (False, '')
        with pytest.raises(RuntimeError, match='RESPRO_WEB_TRUSTED_PROXIES'):
            _validate_startup_policy(deployment_mode='online')

        monkeypatch.setenv('RESPRO_WEB_TRUSTED_PROXIES', '127.0.0.1, 10.0.0.0/8')
        assert resolve_proxy_settings() == (True, '127.0.0.1,10.0.0.0/8')
        _validate_startup_policy(deployment_mode='online')

        for bad_mode in ('bogus', 'trusted-proxy', 'public-session'):
            with pytest.raises(RuntimeError, match='Unknown RESPRO_WEB_DEPLOYMENT_MODE'):
                _validate_startup_policy(deployment_mode=bad_mode)

        for bad_port in ('0', '65536', '-1', 'abc'):
            monkeypatch.setenv('RESPRO_WEB_PORT', bad_port)
            with pytest.raises(ValueError):
                main_module._resolve_web_port()

    def test_docs_mode_and_create_app_without_explicit_config(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        local_client = TestClient(create_app(startup_config=replace(startup_config, deployment_mode='local')))
        for path in ('/docs', '/redoc', '/openapi.json'):
            assert local_client.get(path).status_code != 404

        online_client = TestClient(create_app(startup_config=replace(startup_config, deployment_mode='online')))
        for path in ('/docs', '/redoc', '/openapi.json'):
            assert online_client.get(path).status_code == 404

        # create_app() with no argument wires the loaded StartupConfig into session middleware.
        monkeypatch.setattr(main_module, 'load_startup_config', lambda: replace(startup_config, deployment_mode='local'))
        default_client = TestClient(create_app())
        resp = default_client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []})
        assert resp.status_code == 200
        assert SESSION_COOKIE_NAME in resp.headers.get('set-cookie', '')


class TestCorsCookiesHeadersAndCsrf:
    """CORS placement/origins, stateless session exemptions, CSP headers, CSRF, and 500 handler."""

    @pytest.mark.parametrize(
        ('env_value', 'allowed_origin', 'blocked_origin'),
        [
            (None, 'http://localhost:5173', 'https://respro.example.com'),
            ('https://respro.example.com', 'https://respro.example.com', 'https://other.example.com'),
            ('https://respro.example.com, https://lab.example.com', 'https://lab.example.com', 'http://localhost:5173'),
        ],
    )
    def test_cors_origin_configuration(
        self,
        startup_config: StartupConfig,
        monkeypatch: pytest.MonkeyPatch,
        env_value: str | None,
        allowed_origin: str,
        blocked_origin: str,
    ) -> None:
        if env_value is None:
            monkeypatch.delenv('RESPRO_WEB_CORS_ORIGINS', raising=False)
        else:
            monkeypatch.setenv('RESPRO_WEB_CORS_ORIGINS', env_value)
        client = TestClient(create_app(startup_config=startup_config))

        allowed = client.options('/api/health', headers={'Origin': allowed_origin, 'Access-Control-Request-Method': 'GET'})
        blocked = client.options('/api/health', headers={'Origin': blocked_origin, 'Access-Control-Request-Method': 'GET'})
        assert allowed.status_code == 200
        assert allowed.headers['access-control-allow-origin'] == allowed_origin
        assert blocked.status_code == 400

    def test_cors_outermost_wraps_inner_errors_and_uses_explicit_methods(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_CORS_ORIGINS', 'https://app.example.org')
        monkeypatch.setattr(session_service, '_redis_connection', lambda: None)
        client = make_client(replace(startup_config, deployment_mode='online'), raise_server_exceptions=False)

        preflight = client.options(
            '/api/databases',
            headers={
                'Origin': 'https://app.example.org',
                'Access-Control-Request-Method': 'POST',
                'Access-Control-Request-Headers': 'Content-Type',
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get('access-control-allow-origin') == 'https://app.example.org'
        assert preflight.headers.get('access-control-allow-credentials') != 'true'
        methods = {m.strip() for m in preflight.headers.get('access-control-allow-methods', '').split(',')}
        assert methods == {'GET', 'POST', 'DELETE', 'OPTIONS'}
        assert '*' not in preflight.headers.get('access-control-allow-methods', '')

        err_503 = client.get('/api/databases', headers={'Origin': 'https://app.example.org'})
        assert err_503.status_code == 503
        assert err_503.headers.get('access-control-allow-origin') == 'https://app.example.org'

    def test_stateless_routes_mint_no_sessions_and_stateful_routes_append_cookies(
        self, startup_config: StartupConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_client = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_client)

        dist_dir = tmp_path / 'dist'
        (dist_dir / 'assets').mkdir(parents=True)
        (dist_dir / 'index.html').write_text('<!doctype html><html></html>', encoding='utf-8')
        (dist_dir / 'theme-init.js').write_text('console.log(1);', encoding='utf-8')
        (dist_dir / 'assets' / 'app.js').write_text('console.log(2);', encoding='utf-8')
        monkeypatch.setattr(main_module, '_frontend_dist_dir', lambda: dist_dir)

        cfg = replace(startup_config, imprint=ImprintConfig(kind='path', html='<p>Imprint</p>'))
        app = create_app(startup_config=cfg)

        @app.get('/api/_test_extra_cookie')
        def _extra_cookie() -> JSONResponse:
            resp = JSONResponse({'ok': True})
            resp.set_cookie('extra_cookie', 'val')
            return resp

        app.router.routes.insert(0, app.router.routes.pop())
        client = TestClient(app)

        for method, path in (
            ('OPTIONS', '/api/databases'),
            ('GET', '/api/health'),
            ('GET', '/api/readiness'),
            ('GET', '/api/ui/config'),
            ('GET', '/api/ui/legal'),
            ('GET', '/api/ui/contact'),
            ('GET', '/api/branding/logo.svg'),
            ('GET', '/legal'),
            ('GET', '/theme-init.js'),
            ('GET', '/assets/app.js'),
            ('GET', '/'),
            ('GET', '/api/does-not-exist'),
        ):
            r = client.request(method, path)
            assert SESSION_COOKIE_NAME not in r.headers.get('set-cookie', ''), f'{method} {path} set cookie'
        assert list(fake_client.scan_iter('respro:session:*')) == []

        extra = client.get('/api/_test_extra_cookie')
        assert extra.status_code == 200
        cookies = extra.headers.get_list('set-cookie')
        assert any('extra_cookie=val' in c for c in cookies)
        assert any(f'{SESSION_COOKIE_NAME}=' in c for c in cookies)

    def test_csp_headers_theme_init_legal_and_report_routes(
        self, startup_config: StartupConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        dist_dir = tmp_path / 'dist_no_assets'
        dist_dir.mkdir()
        (dist_dir / 'index.html').write_text('<!doctype html><html><body>SPA</body></html>', encoding='utf-8')
        (dist_dir / 'theme-init.js').write_text('window.__theme=1;', encoding='utf-8')
        monkeypatch.setattr(main_module, '_frontend_dist_dir', lambda: dist_dir)

        cfg = replace(startup_config, imprint=ImprintConfig(kind='path', html='<p>Legal</p>'))
        client = make_client(cfg)

        theme = client.get('/theme-init.js')
        assert theme.status_code == 200
        assert 'javascript' in theme.headers.get('content-type', '').lower()
        assert 'window.__theme=1;' in theme.text

        spa = client.get('/')
        assert spa.status_code == 200
        spa_directives = _parse_csp_directives(spa.headers.get('content-security-policy', ''))
        assert spa_directives.get('script-src') == {"'self'"}
        assert {
            'https://uni-freiburg.de',
            'https://*.uni-freiburg.de',
            'https://www.uniklinik-freiburg.de',
            'https://pubchem.ncbi.nlm.nih.gov',
        }.issubset(spa_directives.get('img-src', set()))
        assert spa.headers.get('x-content-type-options') == 'nosniff'
        assert spa.headers.get('referrer-policy') == 'no-referrer'
        assert spa.headers.get('x-frame-options') == 'DENY'

        legal = client.get('/legal')
        assert legal.status_code == 200
        assert "script-src 'none'" in legal.headers.get('content-security-policy', '')
        assert "frame-ancestors 'none'" in legal.headers.get('content-security-policy', '')
        assert legal.headers.get('x-frame-options') == 'DENY'

        session_hash = establish_session(client)
        report = startup_config.results_dir / 'sample.report.html'
        report.write_text('<html><body>Report</body></html>', encoding='utf-8')
        art_id = record_artifact(session_hash=session_hash, canonical_path=report, media_type='text/html')

        report_resp = client.get('/api/report', params={'artifact_id': art_id})
        assert report_resp.status_code == 200
        assert report_resp.headers.get('x-frame-options') == 'SAMEORIGIN'
        csp = report_resp.headers.get('content-security-policy', '')
        for token in (
            "frame-ancestors 'self'",
            'connect-src https://translate.googleapis.com',
            "form-action 'none'",
            "base-uri 'none'",
            "object-src 'none'",
            'https://pubchem.ncbi.nlm.nih.gov',
        ):
            assert token in csp
        assert "connect-src 'self'" not in csp

    def test_online_csrf_blocks_cross_site_and_allows_same_origin(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_client = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_client)
        monkeypatch.setenv('RESPRO_WEB_CORS_ORIGINS', 'https://respro.example.org')
        client = make_client(replace(startup_config, deployment_mode='online'))

        for bad_headers in (
            {'Sec-Fetch-Site': 'cross-site'},
            {'Sec-Fetch-Site': 'same-site'},
            {'Origin': 'https://evil.example'},
            {'Origin': 'null'},
            {'Referer': 'https://evil.example/attack'},
        ):
            resp = client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []}, headers=bad_headers)
            assert resp.status_code == 403, f'Expected 403 for {bad_headers}, got {resp.status_code}'

        ok = client.post(
            '/api/session/cleanup',
            json={'upload_ids': [], 'artifact_ids': []},
            headers={
                'Host': 'respro.example.org',
                'X-Forwarded-Proto': 'https',
                'Origin': 'https://respro.example.org',
                'Sec-Fetch-Site': 'same-origin',
            },
        )
        assert ok.status_code == 200
        assert client.get('/api/databases', headers={'Origin': 'https://evil.example'}).status_code == 200

    def test_unhandled_exception_handler_returns_static_generic_500(self, startup_config: StartupConfig) -> None:
        app = create_app(startup_config=startup_config)

        @app.get('/api/_test_boom')
        def _boom() -> dict[str, str]:
            raise RuntimeError(f'secret crash at {startup_config.data_dir}')

        app.router.routes.insert(0, app.router.routes.pop())
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get('/api/_test_boom')
        assert resp.status_code == 500
        assert resp.json() == {'detail': 'Internal server error.'}
        assert str(startup_config.data_dir) not in resp.text


class TestUploadAdmissionAndOutages:
    """Pre-parse multipart admission, session backend outage handling, and error redaction."""

    @pytest.mark.parametrize(
        ('endpoint', 'filename'),
        [
            ('/api/upload/fasta', 'big.fasta'),
            ('/api/upload/vcf', 'big.vcf'),
            ('/api/upload/json', 'big.json'),
            ('/api/upload/bam', 'big.bam'),
        ],
    )
    def test_oversized_uploads_rejected_before_save_upload_stream(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch, endpoint: str, filename: str,
    ) -> None:
        async def _spy_save(*_a: Any, **_kw: Any) -> tuple[Path, int]:
            raise AssertionError('save_upload_stream should not run for rejected oversized upload')

        monkeypatch.setattr('web.backend.routes.upload.save_upload_stream', _spy_save)
        monkeypatch.setitem(main_module._UPLOAD_LIMITS_BY_PATH, endpoint, 64)
        client = make_client(startup_config)

        resp = client.post(endpoint, files={'file': (filename, b'A' * 128, 'application/octet-stream')})
        assert resp.status_code == 413
        assert list(startup_config.uploads_dir.iterdir()) == []

    def test_declared_content_length_malformed_multipart_and_no_session_minting(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fake_client = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_client)

        async def _spy_save(*_a: Any, **_kw: Any) -> tuple[Path, int]:
            raise AssertionError('save_upload_stream should not run')

        monkeypatch.setattr('web.backend.routes.upload.save_upload_stream', _spy_save)
        client = make_client(startup_config)

        # Rejected by upload-admission middleware before session middleware: never mints a session.
        too_big_bam = WEB_BACKEND_CONFIG.defaults.upload_max_bam_size + (128 * 1024)
        bam_413 = client.post(
            '/api/upload/bam',
            content=b'not-even-sent',
            headers={'Content-Type': 'multipart/form-data; boundary=testbound', 'Content-Length': str(too_big_bam)},
        )
        assert bam_413.status_code == 413

        vcf_413 = client.post(
            '/api/upload/vcf',
            content=b'',
            headers={'Content-Type': 'multipart/form-data; boundary=abc', 'Content-Length': str(10 * 1024 * 1024)},
        )
        assert vcf_413.status_code == 413 and 'set-cookie' not in vcf_413.headers

        for bad_ct in ('application/json', 'text/plain'):
            resp = client.post('/api/upload/fasta', content=b'>s\nACGT\n', headers={'Content-Type': bad_ct})
            assert resp.status_code == 400
            assert 'set-cookie' not in resp.headers
        assert list(fake_client.scan_iter('respro:session:*')) == []

        # Malformed multipart bodies (multiple parts, extra field, wrong field) rejected 400 before save_upload_stream.
        malformed_multipart = [
            client.post(
                '/api/upload/fasta',
                files=[('file', ('a.fa', b'>s\nACGT\n', 'text/plain')), ('file', ('b.fa', b'>s\nACGT\n', 'text/plain'))],
            ),
            client.post('/api/upload/fasta', data={'extra': '1'}, files={'file': ('a.fa', b'>s\nACGT\n', 'text/plain')}),
            client.post('/api/upload/fasta', files={'other': ('a.fa', b'>s\nACGT\n', 'text/plain')}),
        ]
        for resp in malformed_multipart:
            assert resp.status_code == 400
        assert list(startup_config.uploads_dir.iterdir()) == []

    def test_online_redis_outage_503_and_upload_cleanup_on_record_error(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(session_service, '_redis_connection', lambda: None)
        online_client = make_client(replace(startup_config, deployment_mode='online'), raise_server_exceptions=False)
        assert online_client.get('/api/health').status_code == 200
        assert online_client.get('/api/databases').status_code == 503
        assert online_client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []}).status_code == 503

        local_client = make_client(startup_config, raise_server_exceptions=False)
        establish_session(local_client)

        def _raise_backend(**_kw: Any) -> str:
            raise SessionBackendError('Session store unavailable.')

        monkeypatch.setattr('web.backend.routes.upload.record_upload', _raise_backend)
        resp_503 = local_client.post(
            '/api/upload/fasta',
            files={'file': ('a.fa', f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode(), 'text/plain')},
        )
        assert resp_503.status_code == 503
        assert list(startup_config.uploads_dir.iterdir()) == []

        def _raise_runtime(**_kw: Any) -> str:
            raise RuntimeError(f'disk failure in {startup_config.uploads_dir}')

        monkeypatch.setattr('web.backend.routes.upload.record_upload', _raise_runtime)
        resp_500 = local_client.post(
            '/api/upload/fasta',
            files={'file': ('b.fa', f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode(), 'text/plain')},
        )
        assert resp_500.status_code == 500
        assert resp_500.json()['detail'] == 'The upload failed on the server.'
        assert str(startup_config.uploads_dir) not in resp_500.text
        assert list(startup_config.uploads_dir.iterdir()) == []

    def test_readiness_redacts_redis_credentials_and_catalog_sanitizes_sqlite_errors(
        self,
        startup_config: StartupConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        secret = 'very-secret-pw-1234'
        redis_url = f'redis://default:{secret}@127.0.0.1:6379/0'
        monkeypatch.setenv('REDIS_URL', redis_url)
        mock_client = Mock()
        mock_client.ping.side_effect = redis.ConnectionError(f'Connection failed to {redis_url}')
        monkeypatch.setattr('web.backend.routes.health.redis.Redis.from_url', lambda *_a, **_kw: mock_client)

        client = make_client(startup_config)
        with caplog.at_level(logging.DEBUG, logger='web.backend.routes.health'):
            resp = client.get('/api/readiness')
        assert resp.status_code == 503
        assert secret not in caplog.text and '***' in caplog.text

        def _raise_sqlite(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise sqlite3.OperationalError(f'no such table in {startup_config.project_databases_dir}/secret.db')

        monkeypatch.setattr('web.backend.routes.catalog.list_rules', _raise_sqlite)
        cat_resp = client.get('/api/rules')
        assert cat_resp.status_code == 400
        assert cat_resp.json()['detail'] == 'Project database is unavailable or corrupt.'
        assert str(startup_config.project_databases_dir) not in cat_resp.text


class TestCrossTypeAndRootConfinement:
    """WA-004 & WA-033: Expected file_type enforcement and narrowed allowed_roots."""

    def test_cross_type_upload_ids_rejected_with_400_on_all_routes(self, startup_config: StartupConfig) -> None:
        client = make_client(startup_config)
        db = default_db_name(startup_config)
        fasta_id = upload_bytes(client, f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode(), 'fasta', 's.fa')
        vcf_id = upload_bytes(client, b'##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n', 'vcf', 'v.vcf')
        bam_id = upload_bytes(client, MINIMAL_BAM_BYTES, 'bam', 'b.bam')

        responses = [
            client.post('/api/profile/fasta', json={'fasta_id': vcf_id, 'database_id': db}),
            client.post('/api/profile/vcf', json={'vcf_id': fasta_id, 'reference_id': fasta_id, 'database_id': db}),
            client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': vcf_id, 'database_id': db}),
            client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': fasta_id, 'bam_id': fasta_id, 'database_id': db}),
            client.post('/api/profile/batch/fasta', json={'fasta_ids': [bam_id], 'sample_names': ['S1'], 'db_path': db}),
            client.post('/api/profile/batch/vcf', json={'vcf_ids': [fasta_id], 'reference_id': fasta_id, 'sample_names': ['S1'], 'db_path': db}),
            client.post('/api/profile/batch/vcf', json={'vcf_ids': [vcf_id], 'reference_id': fasta_id, 'bam_ids': [vcf_id], 'sample_names': ['S1'], 'db_path': db}),
            client.post('/api/regenerate/json', json={'json_id': bam_id, 'database_id': db}),
            client.post('/api/regenerate/batch', json={'json_ids': [fasta_id], 'sample_names': ['S1'], 'database_id': db}),
        ]
        for resp in responses:
            assert resp.status_code == 400, resp.text
            assert str(startup_config.data_dir) not in resp.text

    def test_upload_in_results_dir_and_artifact_in_uploads_dir_rejected_400(self, startup_config: StartupConfig) -> None:
        client = make_client(startup_config)
        session_hash = establish_session(client)
        db = default_db_name(startup_config)

        misplaced_upload = startup_config.results_dir / 'wrong_root.fasta'
        misplaced_upload.write_text(f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n')
        bad_upload_id = record_upload(session_hash=session_hash, canonical_path=misplaced_upload, file_type='fasta')

        misplaced_artifact = startup_config.uploads_dir / 'wrong_root.report.html'
        misplaced_artifact.write_text('<html></html>')
        bad_artifact_id = record_artifact(session_hash=session_hash, canonical_path=misplaced_artifact, media_type='text/html')

        assert client.post('/api/profile/fasta', json={'fasta_id': bad_upload_id, 'database_id': db}).status_code == 400
        assert client.get('/api/report', params={'artifact_id': bad_artifact_id}).status_code == 400
        assert client.get('/api/artifact', params={'artifact_id': bad_artifact_id}).status_code == 400


class TestRateLimitsAndQuotas:
    """Per-IP upload/API rate limits and validation-before-quota-burn invariants."""

    def test_upload_and_api_route_rate_limits(
        self, startup_config: StartupConfig, sync_queue: Queue, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_UPLOAD_RATE_LIMIT', '1/minute')
        monkeypatch.setenv('RESPRO_WEB_API_RATE_LIMIT', '2/minute')
        client = make_client(startup_config, queue=sync_queue)

        fa = f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode()
        assert client.post('/api/upload/fasta', files={'file': ('a.fa', fa, 'text/plain')}).status_code == 200
        second = client.post('/api/upload/fasta', files={'file': ('b.fa', fa, 'text/plain')})
        assert second.status_code == 429
        assert int(second.headers['retry-after']) >= 1
        assert second.json()['detail'] == 'Upload rate limit exceeded. Try again later.'

        statuses = [client.get('/api/jobs/nonexistent-id').status_code for _ in range(5)]
        assert statuses[0] == 404
        assert 429 in statuses

    def test_validation_runs_before_quota_burn_and_regenerate_enforces_quota(
        self,
        startup_config: StartupConfig,
        sync_queue: Queue,
        web_sample_vcf: Path,
        web_sample_ref_fasta: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(rate_limit_module, '_current_window_minute', lambda: 1_000_000)
        monkeypatch.setenv('RESPRO_WEB_MAX_BATCH_SIZE', '1')
        client = make_client(startup_config, queue=sync_queue)

        fasta_id = upload_bytes(client, f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n'.encode(), 'fasta', 'q.fa')
        vcf_id = upload_file(client, web_sample_vcf, 'vcf')
        ref_id = upload_file(client, web_sample_ref_fasta, 'fasta')
        bad_fp_json = json.dumps({
            'format_version': 2,
            'run': {
                'sample_name': 's',
                'project_name': 'Demo',
                'reference_name': TINY_REF_NAME,
                'vcf_path': 'sample.vcf',
                'total_variants': 0,
                'variants_in_cds': 0,
                'resistance_hits': 0,
                'respro_version': '0.1.0',
                'created_at': '2026-04-21T10:00:00',
                'project_fingerprint': 'unknown-fp',
            },
            'variant_result': [],
            'coverage_gap': [],
            'formula_rule_hit': [],
            'sample_classification': [],
        }).encode('utf-8')
        bad_json_id = upload_bytes(client, bad_fp_json, 'json', 'bad_fp.results.json')

        # All 6 invalid requests fail 400 without consuming the 1-sample/min budget.
        assert client.post('/api/profile/fasta', json={'fasta_id': fasta_id, 'database_id': 'missing.db'}).status_code == 400
        assert client.post('/api/profile/vcf', json={'vcf_id': vcf_id, 'reference_id': ref_id, 'database_id': 'missing.db'}).status_code == 400
        assert client.post('/api/profile/batch/fasta', json={'fasta_ids': [fasta_id], 'sample_names': ['s1'], 'db_path': 'missing.db'}).status_code == 400
        assert client.post('/api/profile/batch/vcf', json={'vcf_ids': [vcf_id], 'reference_id': ref_id, 'sample_names': ['s1'], 'db_path': 'missing.db'}).status_code == 400
        assert client.post('/api/regenerate/json', json={'json_id': bad_json_id}).status_code == 400
        assert client.post('/api/regenerate/batch', json={'json_ids': [bad_json_id], 'sample_names': ['s1']}).status_code == 400

        # The 1 valid sample succeeds and consumes the minute budget.
        result = profile_vcf_result(client, web_sample_vcf, web_sample_ref_fasta, sample='q', display_name='q.vcf')
        json_bytes = client.get('/api/artifact', params={'artifact_id': result['report_json_path']}).content
        json_id = upload_bytes(client, json_bytes, 'json', 'q.results.json')

        # Subsequent /api/regenerate/json hits 429 + Retry-After.
        over = client.post('/api/regenerate/json', json={'json_id': json_id})
        assert over.status_code == 429
        assert int(over.headers['retry-after']) >= 1


class TestRequestFieldBoundsAndNoPathLeakage:
    """Request body/query/path bounds return 422 and error responses never leak server paths."""

    @pytest.mark.parametrize(
        ('endpoint', 'body'),
        [
            ('/api/profile/fasta', {'fasta_id': 'some-id', 'threads': WEB_BACKEND_CONFIG.defaults.profile_max_threads + 1}),
            ('/api/profile/fasta', {'fasta_id': 'some-id', 'threads': 0}),
            ('/api/profile/vcf', {'vcf_id': 'some-id', 'reference_id': 'some-id', 'threads': WEB_BACKEND_CONFIG.defaults.profile_max_threads + 1}),
            ('/api/profile/fasta', {'fasta_id': 'some-id', 'sample': 'x' * (WEB_BACKEND_CONFIG.defaults.sample_name_max_length + 1)}),
            ('/api/profile/fasta', {'fasta_id': 'some-id', 'sample': '--verbose'}),
            ('/api/profile/batch/vcf', {'vcf_ids': ['some-id'], 'sample_names': ['-s'], 'reference_id': 'some-id', 'db_path': 'x.db'}),
            ('/api/profile/fasta', {'fasta_id': 'some-id', 'input_display_name': 'x' * (WEB_BACKEND_CONFIG.defaults.display_name_max_length + 1)}),
            (
                '/api/profile/batch/vcf',
                {
                    'vcf_ids': [f'id-{i}' for i in range(WEB_BACKEND_CONFIG.defaults.path_list_max_length + 1)],
                    'sample_names': [f's{i}' for i in range(WEB_BACKEND_CONFIG.defaults.path_list_max_length + 1)],
                    'reference_id': 'some-id',
                    'db_path': 'x.db',
                },
            ),
            ('/api/profile/batch/fasta', {'fasta_ids': ['some-id'], 'sample_names': ['s'], 'db_path': 'x.db', 'threads': WEB_BACKEND_CONFIG.defaults.profile_max_threads + 1}),
            ('/api/compare', {'artifact_ids': [f'id-{i}' for i in range(WEB_BACKEND_CONFIG.defaults.path_list_max_length + 1)]}),
            ('/api/session/cleanup', {'upload_ids': [f'id-{i}' for i in range(WEB_BACKEND_CONFIG.defaults.path_list_max_length + 1)]}),
            ('/api/profile/fasta', {'fasta_id': 'x' * (WEB_BACKEND_CONFIG.defaults.opaque_id_max_length + 1)}),
            ('/api/profile/vcf', {'vcf_id': 'some-id', 'reference_id': 'some-ref', 'min_depth': WEB_BACKEND_CONFIG.defaults.min_depth_max + 1}),
        ],
    )
    def test_request_body_field_bounds_return_422(
        self, client: TestClient, endpoint: str, body: dict[str, Any],
    ) -> None:
        assert client.post(endpoint, json=body).status_code == 422

    def test_query_and_path_max_length_bounds_return_422(self, startup_config: StartupConfig) -> None:
        client = make_client(startup_config)
        too_long_id = 'a' * 257
        too_long_ids = 'db.db,' * 800

        assert client.get('/api/report', params={'artifact_id': too_long_id}).status_code == 422
        assert client.get('/api/artifact', params={'artifact_id': too_long_id}).status_code == 422
        assert client.get(f'/api/jobs/{too_long_id}').status_code == 422
        assert client.delete(f'/api/jobs/{too_long_id}').status_code == 422
        assert client.get('/api/rules', params={'database_id': too_long_id}).status_code == 422
        assert client.get('/api/rules', params={'reference': too_long_id}).status_code == 422
        assert client.get('/api/mutations', params={'database_id': too_long_id}).status_code == 422
        assert client.get('/api/databases/shared-references', params={'ids': too_long_ids}).status_code == 422
        assert client.get('/api/databases/reference-accessions', params={'ids': too_long_ids}).status_code == 422

    def test_error_responses_never_leak_server_paths(
        self, client: TestClient, startup_config: StartupConfig,
    ) -> None:
        responses = [
            (client.get('/api/rules', params={'database_id': 'does-not-exist.db'}), {400}),
            (client.get('/api/databases/shared-references', params={'ids': 'missing.db'}), {400}),
            (client.get('/api/databases/reference-accessions', params={'ids': 'missing.db'}), {400}),
            (client.post('/api/databases/compare', json={'database_ids': ['missing.db', 'also-missing.db'], 'accession': 'ACC1'}), {400}),
            (client.get('/api/report', params={'artifact_id': 'no-such-id'}), {400, 404}),
        ]
        # Empty project_databases_dir triggers FileNotFoundError in resolve_project_db_path.
        for db_file in startup_config.project_databases_dir.glob('*.db'):
            db_file.unlink()
        responses.append((client.get('/api/rules'), {400}))

        roots = startup_config.allowed_roots
        parent_prefix = str(roots[0]).rsplit('/', 1)[0]
        for resp, allowed_statuses in responses:
            assert resp.status_code in allowed_statuses
            body = resp.text
            for root in roots:
                assert str(root) not in body
            for match in re.findall(r'(?:/[\w.-]+){3,}', body):
                assert not match.startswith(parent_prefix)


class TestLifespanGracefulShutdown:
    """WA-018: Lifespan starts background threads and stops/joins them on shutdown."""

    def test_lifespan_signals_stop_event_and_joins_background_threads(
        self, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_MAINTAINED_BOOTSTRAP', 'true')
        monkeypatch.setenv('RESPRO_WEB_MAINTAINED_DB_UPDATE_INTERVAL_SECONDS', '3600')
        def _is_app_thread(thread: threading.Thread) -> bool:
            name = thread.name.lower()
            return 'portal' not in name and 'anyio' not in name

        before = set(threading.enumerate())
        app = create_app(startup_config=startup_config)
        with TestClient(app) as client:
            assert client.get('/api/health').status_code == 200
            live_bg = [
                t
                for t in threading.enumerate()
                if t not in before and t.is_alive() and _is_app_thread(t)
            ]
            assert len(live_bg) >= 2
        assert [t for t in live_bg if t.is_alive()] == []
        assert [
            t
            for t in threading.enumerate()
            if t not in before and t.is_alive() and _is_app_thread(t)
        ] == []
