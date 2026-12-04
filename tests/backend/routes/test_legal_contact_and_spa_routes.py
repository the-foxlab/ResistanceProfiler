"""API tests for legal/imprint, contact e-mail, and SPA fallback routes."""

from __future__ import annotations

import dataclasses
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from rq import Queue

from tests.backend.conftest import make_client
from web.backend.config import WEB_ENV
from web.backend.main import create_app
from web.backend.startup_config import (
    ContactEmailConfig,
    ImprintConfig,
    StartupConfig,
    _resolve_contact_email,
    _resolve_imprint,
    load_startup_config,
)


class TestLegalRoute:
    """Legal notice / imprint route across disabled, local-file, and external-URL states."""

    def test_legal_route_states(
        self, client: TestClient, startup_config: StartupConfig, sync_queue: Queue, tmp_path: Path,
    ) -> None:
        # 1. Disabled by default: /legal returns 404, indicator disabled.
        assert client.get('/legal').status_code == 404
        disabled = client.get('/api/ui/legal').json()['data']
        assert disabled == {'enabled': False, 'kind': 'path'}

        # 2. Local HTML mode: /legal returns HTML, indicator enabled with kind='path'.
        imprint_html = '<!DOCTYPE html><html><body><h1>Impressum</h1></body></html>'
        (tmp_path / 'imprint.html').write_text(imprint_html, encoding='utf-8')
        path_client = make_client(replace(startup_config, imprint=ImprintConfig(kind='path', html=imprint_html)), queue=sync_queue)
        legal_html = path_client.get('/legal')
        assert legal_html.status_code == 200
        assert 'text/html' in legal_html.headers['content-type']
        assert legal_html.text == imprint_html
        assert path_client.get('/api/ui/legal').json()['data'] == {'enabled': True, 'kind': 'path'}

        # 3. External URL mode: /legal 302-redirects, indicator includes url.
        external_url = 'https://example.org/impressum'
        url_client = make_client(replace(startup_config, imprint=ImprintConfig(kind='url', url=external_url)), queue=sync_queue)
        redirect = url_client.get('/legal', follow_redirects=False)
        assert redirect.status_code == 302
        assert redirect.headers['location'] == external_url
        assert url_client.get('/api/ui/legal').json()['data'] == {'enabled': True, 'kind': 'url', 'url': external_url}

    def test_imprint_startup_resolution_and_fail_fast(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_IMPRINT', str(tmp_path / 'does-not-exist.html'))
        with pytest.raises(FileNotFoundError, match='RESPRO_WEB_IMPRINT'):
            load_startup_config()

        monkeypatch.setenv('RESPRO_WEB_IMPRINT', 'ftp://example.org/impressum')
        with pytest.raises(ValueError, match='RESPRO_WEB_IMPRINT'):
            load_startup_config()

        external_url = 'https://example.org/impressum'
        monkeypatch.setenv('RESPRO_WEB_IMPRINT', external_url)
        assert _resolve_imprint() == ImprintConfig(kind='url', url=external_url)


class TestContactEmailAndRoute:
    """``RESPRO_WEB_CONTACT_EMAIL`` startup resolver and public ``/api/ui/contact`` indicator."""

    def test_contact_email_resolver_and_startup_wiring(
        self, monkeypatch: pytest.MonkeyPatch, startup_config: StartupConfig,
    ) -> None:
        assert WEB_ENV.contact_email == 'RESPRO_WEB_CONTACT_EMAIL'

        fields = {f.name: f for f in dataclasses.fields(StartupConfig)}
        assert 'contact_email' in fields and fields['contact_email'].default is None
        sample = ContactEmailConfig(email='team@example.org')
        assert replace(startup_config, contact_email=sample).contact_email == sample

        monkeypatch.delenv('RESPRO_WEB_CONTACT_EMAIL', raising=False)
        assert _resolve_contact_email() is None

        monkeypatch.setenv('RESPRO_WEB_CONTACT_EMAIL', '   ')
        assert _resolve_contact_email() is None

        for raw in ('support@example.org', '  support@example.org  '):
            monkeypatch.setenv('RESPRO_WEB_CONTACT_EMAIL', raw)
            assert _resolve_contact_email() == ContactEmailConfig(email='support@example.org')

        monkeypatch.setenv('RESPRO_WEB_DATA_DIR', str(startup_config.data_dir))
        monkeypatch.setenv('RESPRO_WEB_CONTACT_EMAIL', 'team@example.org')
        assert load_startup_config().contact_email == ContactEmailConfig(email='team@example.org')

        monkeypatch.delenv('RESPRO_WEB_CONTACT_EMAIL', raising=False)
        assert load_startup_config().contact_email is None

    @pytest.mark.parametrize(
        'invalid',
        ['not-an-email', 'a@b c', '@no-local.example', 'no-domain@', 'Jonas Fuchs <jonas@example.org>'],
    )
    def test_contact_email_resolver_rejects_invalid_values(
        self, monkeypatch: pytest.MonkeyPatch, invalid: str,
    ) -> None:
        monkeypatch.setenv('RESPRO_WEB_CONTACT_EMAIL', invalid)
        with pytest.raises(ValueError, match='RESPRO_WEB_CONTACT_EMAIL'):
            _resolve_contact_email()

    def test_contact_route_disabled_and_enabled(
        self, client: TestClient, startup_config: StartupConfig, sync_queue: Queue,
    ) -> None:
        disabled = client.get('/api/ui/contact')
        assert disabled.status_code == 200
        assert disabled.json()['data'] == {'enabled': False, 'email': None}

        enabled_client = make_client(
            replace(startup_config, contact_email=ContactEmailConfig(email='support@example.org')),
            queue=sync_queue,
        )
        enabled = enabled_client.get('/api/ui/contact')
        assert enabled.status_code == 200
        assert enabled.json()['data'] == {'enabled': True, 'email': 'support@example.org'}


class TestSpaFallback:
    """Unknown frontend paths serve SPA index.html; API and reserved backend routes keep JSON/404 errors."""

    def test_spa_serves_index_assets_and_preserves_api_and_reserved_errors(
        self, startup_config: StartupConfig, tmp_path: Path,
    ) -> None:
        dist_dir = tmp_path / 'dist'
        (dist_dir / 'assets').mkdir(parents=True)
        (dist_dir / 'index.html').write_text('<!doctype html><title>SPA</title>')
        (dist_dir / 'assets' / 'app.js').write_text('console.log(1)')

        with patch('web.backend.main._frontend_dist_dir', return_value=dist_dir):
            spa_client = TestClient(create_app(startup_config=startup_config))
            online_client = TestClient(create_app(startup_config=replace(startup_config, deployment_mode='online')))

        for path in ('/', '/analysis', '/analysis/reports', '/databases/mutations', '/about'):
            resp = spa_client.get(path)
            assert resp.status_code == 200, path
            assert 'SPA' in resp.text

        asset = spa_client.get('/assets/app.js')
        assert asset.status_code == 200 and 'console.log(1)' in asset.text

        not_found = spa_client.get('/api/does-not-exist')
        assert not_found.status_code == 404 and not_found.json()['detail'] == 'Not Found'

        missing_param = spa_client.get('/api/report')
        assert missing_param.status_code == 422
        assert missing_param.json()['detail'][0]['loc'] == ['query', 'artifact_id']

        for reserved in ('/docs', '/redoc', '/openapi.json'):
            assert online_client.get(reserved).status_code == 404, reserved
