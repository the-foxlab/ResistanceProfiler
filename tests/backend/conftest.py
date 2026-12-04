"""Shared fixtures and request helpers for web backend tests."""

from __future__ import annotations

import json
import shutil
import sqlite3
import textwrap
from pathlib import Path

import fakeredis
import pytest
from fastapi.testclient import TestClient
from rq import Queue
from rq.serializers import JSONSerializer

from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ
from web.backend.main import create_app
from web.backend.queue import get_batch_queue, get_queue
from web.backend.services.session import SESSION_COOKIE_NAME, hash_session_token
from web.backend.startup_config import StartupConfig, build_project_db_uuid_index


def upload_file(
    client: TestClient,
    file_path: Path,
    file_type: str,
    filename: str | None = None,
) -> str:
    """Upload a file and return its upload_id."""
    name = filename or file_path.name
    response = client.post(
        f'/api/upload/{file_type}',
        files={'file': (name, file_path.read_bytes(), 'application/octet-stream')},
    )
    assert response.status_code == 200, response.text
    return response.json()['upload_id']


def upload_bytes(
    client: TestClient,
    data: bytes,
    file_type: str,
    filename: str,
) -> str:
    """Upload raw bytes and return its upload_id."""
    response = client.post(
        f'/api/upload/{file_type}',
        files={'file': (filename, data, 'application/octet-stream')},
    )
    assert response.status_code == 200, response.text
    return response.json()['upload_id']


def poll_job(client: TestClient, job_id: str) -> dict:
    """Poll job status until succeeded/failed and return the full payload dict."""
    payload = None
    for _ in range(20):
        status = client.get(f'/api/jobs/{job_id}')
        assert status.status_code == 200, status.text
        payload = status.json()
        if payload['status'] in ('succeeded', 'failed'):
            break
    assert payload is not None
    return payload


def profile_vcf_result(
    client: TestClient,
    vcf_path: Path,
    ref_fasta_path: Path,
    *,
    sample: str,
    display_name: str,
) -> dict:
    """Run one VCF profile job and return its succeeded result payload."""
    vcf_id = upload_file(client, vcf_path, 'vcf')
    ref_id = upload_file(client, ref_fasta_path, 'fasta')
    submit = client.post(
        '/api/profile/vcf',
        json={
            'vcf_id': vcf_id,
            'reference_id': ref_id,
            'input_display_name': display_name,
            'sample': sample,
        },
    )
    assert submit.status_code == 200, submit.text

    payload = poll_job(client, submit.json()['job_id'])
    assert payload['status'] == 'succeeded'
    result = payload['result']
    assert isinstance(result, dict)
    return result


def download_artifact_json(client: TestClient, artifact_id: str) -> dict:
    """Download a .results.json artifact by ID and parse it."""
    response = client.get('/api/artifact', params={'artifact_id': artifact_id})
    assert response.status_code == 200, response.text
    return json.loads(response.content)


def establish_session(client: TestClient) -> str:
    """Issue a stateful request to establish the session cookie and return its hash."""
    response = client.post('/api/session/cleanup', json={'upload_ids': [], 'artifact_ids': []})
    assert response.status_code == 200, response.text
    cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert cookie is not None
    return hash_session_token(cookie)


def write_project_uuid(project_db: Path, project_uuid: str) -> None:
    """Assign a deterministic UUID in a copied project database for routing tests."""
    conn = sqlite3.connect(project_db)
    try:
        conn.execute('UPDATE project SET uuid = ? WHERE id = 1', (project_uuid,))
        conn.commit()
    finally:
        conn.close()


def default_db_name(config: StartupConfig) -> str:
    """Return the first sorted project database filename in startup config."""
    return sorted(config.project_databases_dir.glob('*.db'))[0].name


def make_client(
    config: StartupConfig,
    *,
    queue: Queue | None = None,
    raise_server_exceptions: bool = True,
) -> TestClient:
    """Create a TestClient backed by an in-process synchronous fakeredis RQ queue."""
    if queue is None:
        connection = fakeredis.FakeRedis()
        queue = Queue('profiling', connection=connection, is_async=False, serializer=JSONSerializer)
    app = create_app(startup_config=config)
    app.dependency_overrides[get_queue] = lambda: queue
    app.dependency_overrides[get_batch_queue] = lambda: queue
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


@pytest.fixture()
def sync_queue() -> Queue:
    """An in-process RQ queue backed by fakeredis that executes jobs synchronously."""
    connection = fakeredis.FakeRedis()
    return Queue('profiling', connection=connection, is_async=False, serializer=JSONSerializer)


@pytest.fixture()
def startup_config(project_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StartupConfig:
    """Startup config fixture for startup-managed path mode."""
    monkeypatch.setenv('RESPRO_WEB_CORS_ORIGINS', 'http://localhost:5173')
    data_dir = tmp_path / 'data'
    project_databases_dir = data_dir / 'project_databases'
    uploads_dir = data_dir / 'uploads'
    results_dir = data_dir / 'results'
    project_databases_dir.mkdir(parents=True, exist_ok=True)
    uploads_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    bundled_project_db = project_databases_dir / project_db.name
    shutil.copy2(project_db, bundled_project_db)

    return StartupConfig(
        project_databases_dir=project_databases_dir.resolve(),
        uploads_dir=uploads_dir.resolve(),
        results_dir=results_dir.resolve(),
        data_dir=data_dir.resolve(),
        allowed_roots=(project_databases_dir.resolve(), uploads_dir.resolve(), results_dir.resolve()),
        project_db_uuid_index=build_project_db_uuid_index(project_databases_dir.resolve()),
    )


@pytest.fixture()
def web_sample_vcf(startup_config: StartupConfig) -> Path:
    """Minimal VCF written inside uploads_dir so path confinement checks pass."""
    vcf_content = textwrap.dedent(f"""\
        ##fileformat=VCFv4.2
        ##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">
        ##INFO=<ID=DP,Number=1,Type=Integer,Description="Read Depth">
        #CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
        {TINY_REF_NAME}\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500
        {TINY_REF_NAME}\t10\t.\tT\tC\t80\tPASS\tAF=0.30;DP=200
    """)
    path = startup_config.uploads_dir / 'sample.vcf'
    path.write_text(vcf_content)
    return path


@pytest.fixture()
def web_sample_ref_fasta(startup_config: StartupConfig) -> Path:
    """Reference FASTA written inside uploads_dir so path confinement checks pass."""
    path = startup_config.uploads_dir / 'sample_ref.fasta'
    path.write_text(f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n')
    return path


@pytest.fixture()
def client(sync_queue: Queue, startup_config: StartupConfig, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """TestClient with default batch size and injected queue and startup config."""
    monkeypatch.delenv('RESPRO_WEB_MAX_BATCH_SIZE', raising=False)
    app = create_app(startup_config=startup_config)
    app.dependency_overrides[get_queue] = lambda: sync_queue
    app.dependency_overrides[get_batch_queue] = lambda: sync_queue
    return TestClient(app)
