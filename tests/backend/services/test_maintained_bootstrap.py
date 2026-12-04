"""Tests for maintained-database bootstrap, auto-update, background threads, and startup hardening."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from respro.db.schema import create_schema
from web.backend.background import (
    _resolve_sweep_ttl_seconds,
    resolve_maintained_db_update_interval,
    start_maintained_db_update_thread,
    start_ttl_sweep_thread,
)
from web.backend.services.maintained_bootstrap import (
    _read_local_tsv_checksum,
    _resolve_confined_db_path,
    bootstrap_missing_maintained_databases,
    check_and_update_maintained_databases,
)
from web.backend.startup_config import StartupConfig, load_startup_config

_MANIFEST = [('beta_db', 'sha256:beta-v2'), ('alpha_db', 'sha256:alpha-v1')]


def _make_files(tmp_path: Path, *, tsv_checksum: str = 'sha256:abc123') -> dict[str, Any]:
    gb = tmp_path / 'X04770.gb'
    gb.write_bytes(b'LOCUS       X04770    1000 bp    DNA     linear   VRL 01-JAN-2000\n//\n')
    rules = tmp_path / 'rules.tsv'
    rules.write_text('feature\tposition\tref_aa\tmut_aa\tphenotype\treference_identifier\n')
    metadata = tmp_path / 'metadata.json'
    metadata.write_text(json.dumps({'tsv_checksum': tsv_checksum}))
    return {'rules': rules, 'metadata': metadata, 'formula_rules': None, 'example': None, 'genbank': [gb]}


def _make_project_db(db_path: Path, *, name: str = 'alpha_db', tsv_checksum: str = '') -> Path:
    conn = create_schema(db_path)
    try:
        conn.execute('INSERT INTO project (name, schema_version, uuid) VALUES (?, ?, ?)', (name, 6, f'test-uuid-{name}'))
        if tsv_checksum:
            conn.execute('UPDATE project SET metadata_tsv_checksum = ? WHERE id = 1', (tsv_checksum,))
        conn.commit()
    finally:
        conn.close()
    return db_path


def _fake_init_writer(remote_checksum: str, calls: list[Path] | None = None) -> Callable[..., Path]:
    def _fake_init(
        *, db_path: Path, name: str, genbank_paths: Any, rules_tsv: Any, formula_rules_tsv: Any,
        metadata_json: Any, overwrite: bool = False, additional_info: bool = True, example_fasta: Any = None,
    ) -> Path:
        del genbank_paths, rules_tsv, formula_rules_tsv, metadata_json, overwrite, additional_info, example_fasta
        _make_project_db(db_path, name=name, tsv_checksum=remote_checksum)
        if calls is not None:
            calls.append(db_path)
        return db_path

    return _fake_init


class _SignalingAppState:
    def __init__(self, initial: dict[str, Path] | None = None) -> None:
        self._index: dict[str, Path] = initial if initial is not None else {}
        self.updated = threading.Event()

    @property
    def project_db_uuid_index(self) -> dict[str, Path]:
        return self._index

    @project_db_uuid_index.setter
    def project_db_uuid_index(self, value: dict[str, Path]) -> None:
        self._index = value
        self.updated.set()


class TestReadLocalTsvChecksumAndUpdate:
    """Checksum reading and maintained DB update / bootstrap flows."""

    def test_read_local_tsv_checksum_stored_unset_and_empty_project(self, tmp_path: Path) -> None:
        assert _read_local_tsv_checksum(_make_project_db(tmp_path / 'a.db', tsv_checksum='sha256:stored')) == 'sha256:stored'
        assert _read_local_tsv_checksum(_make_project_db(tmp_path / 'b.db')) == ''
        empty = tmp_path / 'empty.db'
        create_schema(empty).close()
        assert _read_local_tsv_checksum(empty) == ''

    @pytest.mark.parametrize(
        ('local_name', 'local_checksum', 'manifest', 'manifest_error'),
        [
            ('alpha_db', 'sha256:alpha-v1', _MANIFEST, None),       # matching checksum + absent beta_db
            ('my_custom', 'sha256:mine', _MANIFEST, None),          # user DB not in manifest
            ('alpha_db', 'sha256:old', None, RuntimeError('down')),  # manifest fetch fails soft
            ('alpha_db', 'sha256:old', [('alpha_db', '')], None),    # manifest lacks checksum
        ],
    )
    def test_check_and_update_noops_and_fail_soft(
        self,
        tmp_path: Path,
        local_name: str,
        local_checksum: str,
        manifest: list[tuple[str, str]] | None,
        manifest_error: Exception | None,
    ) -> None:
        db = _make_project_db(tmp_path / f'{local_name}.db', name=local_name, tsv_checksum=local_checksum)
        list_kwargs: dict[str, Any] = {'side_effect': manifest_error} if manifest_error else {'return_value': manifest}
        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases_with_checksums', **list_kwargs),
            patch('web.backend.services.maintained_bootstrap.download_database_files') as dl_mock,
        ):
            check_and_update_maintained_databases(tmp_path)
        assert dl_mock.call_count == 0
        assert _read_local_tsv_checksum(db) == local_checksum

    def test_rebuilds_on_mismatch_cleans_wal_and_isolates_per_db_failures(self, tmp_path: Path) -> None:
        alpha = _make_project_db(tmp_path / 'alpha_db.db', name='alpha_db', tsv_checksum='sha256:old')
        beta = _make_project_db(tmp_path / 'beta_db.db', name='beta_db', tsv_checksum='sha256:old')
        Path(f'{beta}-wal').write_bytes(b'stale-wal')
        Path(f'{beta}-shm').write_bytes(b'stale-shm')

        def _dl(name: str, dest_dir: Path) -> dict[str, Any]:
            if name == 'alpha_db':
                raise RuntimeError('alpha download blows up')
            return _make_files(dest_dir)

        with (
            patch(
                'web.backend.services.maintained_bootstrap.list_maintained_databases_with_checksums',
                return_value=[('alpha_db', 'sha256:alpha-new'), ('beta_db', 'sha256:beta-v2')],
            ),
            patch('web.backend.services.maintained_bootstrap.download_database_files', side_effect=_dl),
            patch('web.backend.services.maintained_bootstrap.init_project', side_effect=_fake_init_writer('sha256:beta-v2')),
        ):
            check_and_update_maintained_databases(tmp_path)

        # alpha untouched; beta atomically rebuilt with DELETE journal mode and WAL sidecars cleaned.
        assert _read_local_tsv_checksum(alpha) == 'sha256:old'
        assert _read_local_tsv_checksum(beta) == 'sha256:beta-v2'
        assert not (tmp_path / 'beta_db.db.tmp').exists()
        assert not Path(f'{beta}-wal').exists() and not Path(f'{beta}-shm').exists()
        with sqlite3.connect(beta) as conn:
            assert str(conn.execute('PRAGMA journal_mode').fetchone()[0]).lower() == 'delete'

    def test_bootstrap_downloads_missing_atomically_and_skips_existing(self, tmp_path: Path) -> None:
        init_calls: list[Path] = []
        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases', return_value=['alpha_db']),
            patch('web.backend.services.maintained_bootstrap.download_database_files', return_value=_make_files(tmp_path)),
            patch('web.backend.services.maintained_bootstrap.init_project', side_effect=_fake_init_writer('sha256:v1', init_calls)),
        ):
            bootstrap_missing_maintained_databases(tmp_path)

        assert (tmp_path / 'alpha_db.db').is_file()
        assert not (tmp_path / 'alpha_db.db.tmp').exists()
        assert init_calls and init_calls[-1].name == 'alpha_db.db.tmp'
        assert init_calls[-1].parent.parent == tmp_path and init_calls[-1].parent.name.startswith('.alpha_db.db.')
        assert not init_calls[-1].exists()

        # Re-running skips existing valid DB without downloading.
        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases', return_value=['alpha_db']),
            patch('web.backend.services.maintained_bootstrap.download_database_files') as dl_mock,
        ):
            bootstrap_missing_maintained_databases(tmp_path)
        assert dl_mock.call_count == 0


class TestMaintainedBootstrapSecurityAndConcurrency:
    """Path traversal, symlink, partial-failure isolation, and flock serialization guards."""

    @pytest.mark.parametrize('bad_name', ['../escape', 'a/b', 'a\\b', '.', '..', '.hidden', 'bad name'])
    def test_resolve_confined_db_path_rejects_unsafe_names(self, tmp_path: Path, bad_name: str) -> None:
        with pytest.raises(ValueError):
            _resolve_confined_db_path(tmp_path, bad_name)

    def test_unsafe_name_and_symlink_targets_or_sidecars_refused(self, tmp_path: Path) -> None:
        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases', return_value=['../evil', 'ok_db']),
            patch('web.backend.services.maintained_bootstrap.download_database_files') as dl_mock,
        ):
            with pytest.raises(ValueError):
                bootstrap_missing_maintained_databases(tmp_path)
        dl_mock.assert_not_called()
        assert not (tmp_path.parent / 'evil.db').exists()

        outside = _make_project_db(tmp_path / 'outside.db', name='sym_db', tsv_checksum='sha256:old')
        pd_dir = tmp_path / 'pds'
        pd_dir.mkdir()
        sym_db = pd_dir / 'sym_db.db'
        sym_db.symlink_to(outside)

        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases', return_value=['sym_db']),
            patch('web.backend.services.maintained_bootstrap.download_database_files') as dl1,
        ):
            with pytest.raises(ValueError, match='symlink'):
                bootstrap_missing_maintained_databases(pd_dir)
        dl1.assert_not_called()

        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases_with_checksums', return_value=[('sym_db', 'sha256:new')]),
            patch('web.backend.services.maintained_bootstrap.download_database_files') as dl2,
        ):
            check_and_update_maintained_databases(pd_dir)
        dl2.assert_not_called()
        assert sym_db.is_symlink() and _read_local_tsv_checksum(outside) == 'sha256:old'

        real_db = _make_project_db(pd_dir / 'real_db.db', name='real_db', tsv_checksum='sha256:old')
        (pd_dir / 'real_db.db-wal').symlink_to(tmp_path / 'outside-wal')
        with pytest.raises(ValueError, match='symlink'):
            _resolve_confined_db_path(pd_dir, 'real_db')
        assert real_db.is_file()

    def test_bootstrap_preserves_invalid_stub_on_failure_and_isolates_per_db_errors(self, tmp_path: Path) -> None:
        stub = tmp_path / 'alpha_db.db'
        stub.write_bytes(b'incomplete-stub')

        def _dl(name: str, dest_dir: Path) -> dict[str, Any]:
            if name == 'alpha_db':
                raise RuntimeError('alpha failed')
            return _make_files(dest_dir)

        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases', return_value=['alpha_db', 'beta_db']),
            patch('web.backend.services.maintained_bootstrap.download_database_files', side_effect=_dl),
            patch('web.backend.services.maintained_bootstrap.init_project', side_effect=_fake_init_writer('sha256:beta')),
        ):
            with pytest.raises(RuntimeError, match='alpha failed'):
                bootstrap_missing_maintained_databases(tmp_path)

        assert stub.is_file() and stub.read_bytes() == b'incomplete-stub'
        assert _read_local_tsv_checksum(tmp_path / 'beta_db.db') == 'sha256:beta'

    def test_concurrent_bootstrap_serialized_by_flock_rebuilds_only_once(self, tmp_path: Path) -> None:
        build_count = 0
        count_lock = threading.Lock()
        entered_first, release_first = threading.Event(), threading.Event()
        errors: list[Exception] = []

        def _slow_init(**kwargs: Any) -> Path:
            nonlocal build_count
            with count_lock:
                build_count += 1
                current = build_count
            if current == 1:
                entered_first.set()
                release_first.wait(timeout=5)
            return _fake_init_writer('sha256:v1')(**kwargs)

        def _run() -> None:
            try:
                bootstrap_missing_maintained_databases(tmp_path)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with (
            patch('web.backend.services.maintained_bootstrap.list_maintained_databases', return_value=['alpha_db']),
            patch('web.backend.services.maintained_bootstrap.download_database_files', side_effect=lambda _n, d: _make_files(d)),
            patch('web.backend.services.maintained_bootstrap.init_project', side_effect=_slow_init),
        ):
            t1, t2 = threading.Thread(target=_run), threading.Thread(target=_run)
            t1.start()
            assert entered_first.wait(timeout=3)
            t2.start()
            time.sleep(0.05)
            release_first.set()
            t1.join(timeout=5)
            t2.join(timeout=5)

        assert errors == [] and build_count == 1 and (tmp_path / 'alpha_db.db').is_file()


class TestBackgroundThreadsAndStartupPolicy:
    """Weekly update thread, atomic UUID rebind, TTL sweep thread, and startup policy ordering."""

    def test_update_thread_interval_resolver_atomic_rebind_and_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv('RESPRO_WEB_MAINTAINED_DB_UPDATE_INTERVAL_SECONDS', raising=False)
        assert resolve_maintained_db_update_interval() == 604800
        for raw, expected in (('123', 123), ('0', 0), ('not-a-number', 604800), ('-5', 604800)):
            monkeypatch.setenv('RESPRO_WEB_MAINTAINED_DB_UPDATE_INTERVAL_SECONDS', raw)
            assert resolve_maintained_db_update_interval() == expected

        # Interval 0 -> does not start loop.
        with patch('web.backend.background._maintained_db_update_loop') as loop_mock:
            start_maintained_db_update_thread(tmp_path, 0, MagicMock())
        time.sleep(0.02)
        assert loop_mock.call_count == 0

        # Long interval waits before first tick and exits promptly on stop_event.
        stop_wait = threading.Event()
        with patch('web.backend.background.check_and_update_maintained_databases') as check_wait:
            t_wait = start_maintained_db_update_thread(tmp_path, 60.0, _SignalingAppState(), stop_event=stop_wait)
            assert t_wait is not None
            time.sleep(0.03)
            stop_wait.set()
            t_wait.join(timeout=2)
            assert not t_wait.is_alive() and check_wait.call_count == 0

        # Short positive interval runs check and atomically rebinds project_db_uuid_index without mutating stale snapshot.
        stale = {'old-uuid': tmp_path / 'old.db'}
        refreshed = {'new-uuid': tmp_path / 'new.db'}
        app_state = _SignalingAppState(stale)
        stop_run = threading.Event()
        thread = None
        try:
            with (
                patch('web.backend.background.check_and_update_maintained_databases') as check_mock,
                patch('web.backend.background.build_project_db_uuid_index', return_value=refreshed),
            ):
                thread = start_maintained_db_update_thread(tmp_path, 0.01, app_state, stop_event=stop_run)
                assert app_state.updated.wait(timeout=2)
                assert check_mock.call_count >= 1
            assert app_state.project_db_uuid_index is not stale
            assert app_state.project_db_uuid_index == refreshed
            assert stale == {'old-uuid': tmp_path / 'old.db'}
        finally:
            stop_run.set()
            if thread is not None:
                thread.join(timeout=2)

    def test_ttl_sweep_thread_and_invalid_ttl_handling(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        results_dir, uploads_dir = tmp_path / 'results', tmp_path / 'uploads'
        results_dir.mkdir()
        uploads_dir.mkdir()
        fresh = results_dir / 'fresh.json'
        fresh.write_text('keep', encoding='utf-8')

        for bad_val in ('0', '-10', 'not-an-int'):
            caplog.clear()
            monkeypatch.setenv('RESPRO_WEB_RESULT_TTL', bad_val)
            with caplog.at_level(logging.WARNING, logger='web.backend.background'):
                assert _resolve_sweep_ttl_seconds() > 0
            assert any('RESPRO_WEB_RESULT_TTL' in r.message for r in caplog.records)

        expired = uploads_dir / 'expired.txt'
        expired.write_text('old', encoding='utf-8')
        old_mtime = time.time() - 120
        os.utime(expired, (old_mtime, old_mtime))
        monkeypatch.setenv('RESPRO_WEB_RESULT_TTL', '30')

        stop_event = threading.Event()
        thread = start_ttl_sweep_thread(results_dir, uploads_dir, stop_event=stop_event)
        try:
            deadline = time.monotonic() + 2.0
            while expired.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not expired.exists() and fresh.is_file()
        finally:
            stop_event.set()
            thread.join(timeout=2)
        assert not thread.is_alive()

    def test_startup_validates_online_policy_before_bootstrap_and_fails_soft_with_local_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_dir = tmp_path / 'data'
        pd_dir = data_dir / 'project_databases'
        pd_dir.mkdir(parents=True)
        _make_project_db(pd_dir / 'local.db', name='local')

        monkeypatch.setenv('RESPRO_WEB_DATA_DIR', str(data_dir))
        monkeypatch.setenv('RESPRO_WEB_MAINTAINED_BOOTSTRAP', 'true')
        monkeypatch.setenv('RESPRO_WEB_DEPLOYMENT_MODE', 'online')
        monkeypatch.delenv('RESPRO_WEB_TRUSTED_PROXIES', raising=False)

        boot_mock = MagicMock()
        monkeypatch.setattr('web.backend.startup_config.bootstrap_missing_maintained_databases', boot_mock)
        with pytest.raises(RuntimeError, match='RESPRO_WEB_TRUSTED_PROXIES'):
            load_startup_config()
        boot_mock.assert_not_called()

        # Valid online policy + failing bootstrap & update check -> local DB keeps startup alive.
        monkeypatch.setenv('RESPRO_WEB_TRUSTED_PROXIES', '127.0.0.1')
        monkeypatch.setenv('RESPRO_WEB_CORS_ORIGINS', 'https://respro.example.org')
        monkeypatch.setattr(
            'web.backend.startup_config.bootstrap_missing_maintained_databases',
            MagicMock(side_effect=RuntimeError('github unreachable')),
        )
        monkeypatch.setattr(
            'web.backend.startup_config.check_and_update_maintained_databases',
            MagicMock(side_effect=RuntimeError('update check exploded')),
        )
        cfg = load_startup_config()
        assert isinstance(cfg, StartupConfig)
        assert cfg.project_databases_dir == pd_dir.resolve()
        assert len(cfg.project_db_uuid_index) == 1
