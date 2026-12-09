"""Tests for the maintained-db IO client and `respro databases` CLI command."""

from __future__ import annotations

import dataclasses
import http.client
import http.server
import io
import json
import socketserver
import threading
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from respro.cli.main import app
from respro.config import cli_settings
from respro.io import maintained_db
from respro.io.maintained_db import (
    _fetch_genbank_records,
    _parse_reference_identifiers,
    download_database_files,
    fetch_database_metadata,
    list_maintained_databases,
    list_maintained_databases_with_checksums,
    list_output_files,
    validate_maintained_db_name,
)
from tests.helpers.cli import strip_ansi

# ── Helpers & fixtures ────────────────────────────────────────────────────────

_METADATA = {
    'maintainers': ['Daehne, Theo'],
    'contact': 'test@example.com',
    'description': 'HSV resistance database.',
    'license': 'CC-BY-4.0',
    'maintainer_update': '2026-04-23',
    'publication_pmid': '12345678',
    'website': 'https://example.com',
    'tsv_checksum': 'sha256:abc123',
}

_MANIFEST = {
    'databases': [
        {
            'source_name': 'hsv_daehne_jaki',
            'metadata_path': 'databases/hsv_daehne_jaki/output/metadata.json',
            'rules_path': 'databases/hsv_daehne_jaki/output/rules.tsv',
            'formula_rules_path': 'databases/hsv_daehne_jaki/output/formula-rules.tsv',
            'metadata': _METADATA,
        },
        {
            'source_name': 'hiv_hivdb',
            'metadata_path': 'databases/hiv_hivdb/output/metadata.json',
            'rules_path': 'databases/hiv_hivdb/output/rules.tsv',
            'formula_rules_path': 'databases/hiv_hivdb/output/formula-rules.tsv',
            'metadata': {'description': 'HIV resistance database.', 'license': 'CC-BY-4.0'},
        },
    ],
}

_EXAMPLE_FASTA_CONTENT = b'>example_sample\nATGAAAGCTTTTGGCCCC\n'
_RULES_TSV_CONTENT = (
    'feature\tposition\tref_aa\tmut_aa\tphenotype\treference_identifier\n'
    'UL23\t168\tA\tT\tresistant\tX04770\n'
    'UL30\t700\tL\tM\tresistant\tX04771\n'
    'UL23\t200\tR\tW\tresistant\tX04770\n'  # duplicate accession — must deduplicate
)
_GENBANK_CONTENT = b'LOCUS       X04770    1000 bp    DNA     linear   VRL 01-JAN-2000\n//\n'
runner = CliRunner()


def _bytes_mock(content: bytes) -> MagicMock:
    buf = io.BytesIO(content)
    resp = MagicMock(read=MagicMock(side_effect=buf.read))

    def _enter(*_args: Any) -> MagicMock:
        buf.seek(0)
        return resp

    mock = MagicMock()
    mock.__enter__ = MagicMock(side_effect=_enter)
    mock.__exit__ = MagicMock(return_value=False)
    return mock


def _json_mock(payload: object) -> MagicMock:
    return _bytes_mock(json.dumps(payload).encode())


def _http_error(code: int, msg: str, headers: dict | None = None) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url='', code=code, msg=msg, hdrs=headers, fp=None)  # type: ignore[arg-type]


def _manifest_copy(*, entry0_updates: dict[str, Any] | None = None, **top_updates: Any) -> dict[str, Any]:
    manifest = json.loads(json.dumps(_MANIFEST))
    if entry0_updates:
        manifest['databases'][0].update(entry0_updates)
    manifest.update(top_updates)
    return manifest


def _seq_side_effect(responses: list[MagicMock]):
    """Serve responses sequentially, clamping on overflow against stray background threads."""
    idx = [0]

    def _se(*_args: Any, **_kwargs: Any) -> MagicMock:
        i = idx[0]
        idx[0] += 1
        return responses[min(i, len(responses) - 1)]

    return _se


def _fake_download_files(tmp_path: Path, *, genbank: bool = True) -> dict[str, Any]:
    gb_list: list[Path] = []
    if genbank:
        gb = tmp_path / 'X04770.gb'
        gb.write_bytes(_GENBANK_CONTENT)
        gb_list = [gb]
    return {
        'rules': tmp_path / 'rules.tsv',
        'metadata': tmp_path / 'metadata.json',
        'formula_rules': None,
        'example': None,
        'genbank': gb_list,
    }


# ── Manifest listing & metadata queries ──────────────────────────────────────

class TestManifestQueries:
    def test_list_maintained_databases_sorted(self) -> None:
        with patch('urllib.request.urlopen', return_value=_json_mock(_MANIFEST)):
            assert list_maintained_databases() == ['hiv_hivdb', 'hsv_daehne_jaki']

    def test_list_with_checksums_handles_present_and_missing(self) -> None:
        with patch('urllib.request.urlopen', return_value=_json_mock(_MANIFEST)):
            assert list_maintained_databases_with_checksums() == [
                ('hiv_hivdb', ''),
                ('hsv_daehne_jaki', 'sha256:abc123'),
            ]
        manifest = _manifest_copy(entry0_updates={'metadata': {'description': 'no checksum'}})
        manifest['databases'][1]['metadata'] = {'tsv_checksum': 'sha256:def456'}
        with patch('urllib.request.urlopen', return_value=_json_mock(manifest)):
            assert list_maintained_databases_with_checksums() == [
                ('hiv_hivdb', 'sha256:def456'),
                ('hsv_daehne_jaki', ''),
            ]

    def test_fetch_database_metadata_and_list_output_files(self) -> None:
        with patch('urllib.request.urlopen', return_value=_json_mock(_MANIFEST)):
            meta = fetch_database_metadata('hsv_daehne_jaki')
            files = list_output_files('hsv_daehne_jaki')
        assert meta['description'] == 'HSV resistance database.'
        assert meta['license'] == 'CC-BY-4.0'
        assert {e['name'] for e in files} == {'rules.tsv', 'metadata.json', 'formula-rules.tsv'}

    @pytest.mark.parametrize(
        'fn,args,exc,match',
        [
            (list_maintained_databases, (), _http_error(403, 'Forbidden'), 'HTTP 403'),
            (list_maintained_databases, (), OSError('no network'), 'Network error'),
            (list_maintained_databases_with_checksums, (), OSError('no network'), 'Network error'),
            (fetch_database_metadata, ('no_such_db',), _http_error(404, 'Not Found'), 'HTTP 404'),
            (list_output_files, ('hsv_daehne_jaki',), _http_error(500, 'Server Error'), 'HTTP 500'),
        ],
    )
    def test_query_errors_raise_runtime_error(self, fn: Any, args: tuple, exc: Exception, match: str) -> None:
        with patch('urllib.request.urlopen', side_effect=exc):
            with pytest.raises(RuntimeError, match=match):
                fn(*args)

    @pytest.mark.parametrize(
        'example_path,expected_present',
        [
            (None, False),
            ('', False),
            ('databases/hsv_daehne_jaki/output/example.fasta', True),
        ],
    )
    def test_example_fasta_path_listing_and_validation(
        self, example_path: str | None, expected_present: bool,
    ) -> None:
        manifest = _manifest_copy() if example_path is None else _manifest_copy(
            entry0_updates={'example_fasta_path': example_path},
        )
        with patch('urllib.request.urlopen', return_value=_json_mock(manifest)):
            assert 'hsv_daehne_jaki' in list_maintained_databases()
            names = {e['name'] for e in list_output_files('hsv_daehne_jaki')}
        assert ('example.fasta' in names) is expected_present

    def test_non_string_example_fasta_path_rejected(self) -> None:
        manifest = _manifest_copy(entry0_updates={'example_fasta_path': 123})
        with patch('urllib.request.urlopen', return_value=_json_mock(manifest)):
            with pytest.raises(RuntimeError, match='example_fasta_path must be a string'):
                list_maintained_databases()


# ── respro_version compatibility check ───────────────────────────────────────

class TestResproVersionCompatibility:
    @pytest.mark.parametrize(
        'spec,installed',
        [
            (None, '0.1.3'),           # absent field allowed (back-compat)
            ('>=0.0.1', '0.1.3'),
            ('>=0.1.3', '0.1.3.dev1'), # PEP 440 dev release (AUD-002)
            ('>=0.2.0', '0.2.0a1'),    # PEP 440 alpha release (AUD-002)
        ],
    )
    def test_compatible_versions_pass(self, spec: str | None, installed: str) -> None:
        manifest = _manifest_copy() if spec is None else _manifest_copy(respro_version=spec)
        with (
            patch('urllib.request.urlopen', return_value=_json_mock(manifest)),
            patch('respro.io.maintained_db.__version__', installed),
        ):
            assert list_maintained_databases() == ['hiv_hivdb', 'hsv_daehne_jaki']

    @pytest.mark.parametrize(
        'spec,installed,match',
        [
            ('>=0.2.0', '0.1.3', 'incompatible'),
            ('>=0.1.3', '0.1.2.dev1', 'incompatible'),
            ('not-a-version', '0.1.3', 'respro_version must be'),
            (123, '0.1.3', 'respro_version must be a non-empty string'),
        ],
    )
    def test_incompatible_or_invalid_specs_raise(
        self, spec: object, installed: str, match: str,
    ) -> None:
        manifest = _manifest_copy(respro_version=spec)
        with (
            patch('urllib.request.urlopen', return_value=_json_mock(manifest)),
            patch('respro.io.maintained_db.__version__', installed),
        ):
            with pytest.raises(RuntimeError, match=match) as exc_info:
                list_maintained_databases()
        if match == 'incompatible':
            msg = str(exc_info.value)
            assert installed in msg and str(spec) in msg and 'upgrade' in msg.lower()

    def test_download_and_cli_commands_enforce_version_check(self, tmp_path: Path) -> None:
        manifest = _manifest_copy(respro_version='>=0.9.0')
        with (
            patch('urllib.request.urlopen', return_value=_json_mock(manifest)),
            patch('respro.io.maintained_db.__version__', '0.1.3'),
        ):
            with pytest.raises(RuntimeError, match='incompatible'):
                download_database_files('hsv_daehne_jaki', tmp_path)
            for argv in (
                ['databases', '--list'],
                ['databases', '--download', 'hsv_daehne_jaki', '--output', str(tmp_path / 'out.db')],
            ):
                res = runner.invoke(app, argv)
                assert res.exit_code != 0
                assert 'incompatible' in strip_ansi(res.output + str(res.exception or ''))


# ── _parse_reference_identifiers & _fetch_genbank_records ────────────────────

class TestGenbankFetching:
    @pytest.mark.parametrize(
        'tsv_text,expected',
        [
            (_RULES_TSV_CONTENT, ['X04770', 'X04771']),
            ('feature\tposition\n', []),
            ('feature\treference_identifier\nUL23\t\nUL30\tX04770\n', ['X04770']),
        ],
    )
    def test_parse_reference_identifiers(self, tmp_path: Path, tsv_text: str, expected: list[str]) -> None:
        tsv = tmp_path / 'rules.tsv'
        tsv.write_text(tsv_text)
        assert _parse_reference_identifiers(tsv) == expected

    @pytest.mark.parametrize('accessions', [['X04770'], ['X04770.1'], ['X04770', 'X04771', 'X04772']])
    def test_writes_gb_files_and_paces_between_accessions(
        self, tmp_path: Path, accessions: list[str],
    ) -> None:
        with patch('urllib.request.urlopen', return_value=_bytes_mock(_GENBANK_CONTENT)), \
             patch('time.sleep') as mock_sleep:
            paths = _fetch_genbank_records(accessions, tmp_path)
        assert [p.name for p in paths] == [f'{a}.gb' for a in accessions]
        assert all(p.read_bytes() == _GENBANK_CONTENT for p in paths)
        assert mock_sleep.call_count == len(accessions) - 1
        assert all(
            c.args[0] == cli_settings.CLI_CONFIG.timeouts.genbank_request_interval
            for c in mock_sleep.call_args_list
        )

    @pytest.mark.parametrize('bad_acc', ['../../etc/x', 'sub/dir/X04770'])
    def test_rejects_traversal_and_separator_accessions(self, tmp_path: Path, bad_acc: str) -> None:
        dest = tmp_path / 'genbank'
        dest.mkdir()
        with patch('urllib.request.urlopen', return_value=_bytes_mock(_GENBANK_CONTENT)):
            with pytest.raises(ValueError, match='accession'):
                _fetch_genbank_records([bad_acc], dest)
        assert list(dest.iterdir()) == [] and not (tmp_path / 'x.gb').exists()

    def test_invalid_content_and_permanent_4xx_not_retried(self, tmp_path: Path) -> None:
        with patch('urllib.request.urlopen', return_value=_bytes_mock(b'<html>error</html>')):
            with pytest.raises(RuntimeError, match='not a valid GenBank record'):
                _fetch_genbank_records(['X04770'], tmp_path)

        with patch('urllib.request.urlopen', side_effect=_http_error(404, 'Not Found')) as mock_open, \
             patch('time.sleep') as mock_sleep:
            with pytest.raises(RuntimeError, match='HTTP 404'):
                _fetch_genbank_records(['BAD'], tmp_path)
        assert mock_open.call_count == 1
        assert mock_sleep.call_count == 0

    def test_transient_failures_retry_and_succeed(self, tmp_path: Path) -> None:
        bad_read = MagicMock()
        bad_read.__enter__ = MagicMock(
            return_value=MagicMock(read=MagicMock(side_effect=http.client.IncompleteRead(b'partial')))
        )
        bad_read.__exit__ = MagicMock(return_value=False)

        cases = [
            ([ConnectionResetError('reset'), _bytes_mock(_GENBANK_CONTENT)], 2, 1),
            ([bad_read, _bytes_mock(_GENBANK_CONTENT)], 2, 1),
            ([_http_error(429, 'Too Many'), _http_error(429, 'Too Many'), _bytes_mock(_GENBANK_CONTENT)], 3, 2),
            ([_http_error(503, 'Unavailable'), _bytes_mock(_GENBANK_CONTENT)], 2, 1),
        ]
        for se, expected_calls, expected_sleeps in cases:
            with patch('urllib.request.urlopen', side_effect=se) as mock_open, \
                 patch('time.sleep') as mock_sleep:
                paths = _fetch_genbank_records(['X04770'], tmp_path)
            assert paths[0].read_bytes() == _GENBANK_CONTENT
            assert mock_open.call_count == expected_calls
            assert mock_sleep.call_count == expected_sleeps

    @pytest.mark.parametrize(
        'header_val,expected_sleep',
        [('7', 7.0), ('soon', cli_settings.CLI_CONFIG.timeouts.genbank_backoff_base)],
    )
    def test_429_retry_after_header_handling(
        self, tmp_path: Path, header_val: str, expected_sleep: float,
    ) -> None:
        se = [_http_error(429, 'Too Many', headers={'Retry-After': header_val}), _bytes_mock(_GENBANK_CONTENT)]
        with patch('urllib.request.urlopen', side_effect=se), patch('time.sleep') as mock_sleep:
            _fetch_genbank_records(['X04770'], tmp_path)
        assert mock_sleep.call_args_list[0].args[0] == expected_sleep

    def test_retry_exhaustion_and_transient_then_permanent(self, tmp_path: Path) -> None:
        with patch('urllib.request.urlopen', side_effect=ConnectionResetError('reset')), \
             patch('time.sleep') as mock_sleep:
            with pytest.raises(RuntimeError, match='Network error fetching GenBank record'):
                _fetch_genbank_records(['X04770'], tmp_path)
        assert mock_sleep.call_count == cli_settings.CLI_CONFIG.timeouts.genbank_max_retries - 1
        assert mock_sleep.call_args_list[0].args[0] == cli_settings.CLI_CONFIG.timeouts.genbank_backoff_base

        with patch('urllib.request.urlopen', side_effect=[_http_error(429, 'Too Many')] * 3), \
             patch('time.sleep'):
            with pytest.raises(RuntimeError, match='after 3 attempts.*429'):
                _fetch_genbank_records(['X04770'], tmp_path)

        se = [ConnectionResetError('reset'), _http_error(400, 'Bad Request')]
        with patch('urllib.request.urlopen', side_effect=se), patch('time.sleep'):
            with pytest.raises(RuntimeError, match='HTTP 400'):
                _fetch_genbank_records(['X04770'], tmp_path)

    def test_config_wiring_uses_default_and_overridden_timeouts(self, tmp_path: Path) -> None:
        with patch('urllib.request.urlopen', return_value=_bytes_mock(_GENBANK_CONTENT)) as mock_open:
            _fetch_genbank_records(['X04770'], tmp_path)
        assert mock_open.call_args.kwargs['timeout'] == cli_settings.CLI_CONFIG.timeouts.genbank_timeout

        patched = dataclasses.replace(
            cli_settings.CLI_CONFIG,
            timeouts=dataclasses.replace(
                cli_settings.CLI_CONFIG.timeouts,
                genbank_timeout=99,
                genbank_max_retries=5,
                genbank_request_interval=2.5,
            ),
        )
        with patch.object(cli_settings, 'CLI_CONFIG', patched), \
             patch('respro.io.maintained_db.CLI_CONFIG', patched):
            with patch('urllib.request.urlopen', return_value=_bytes_mock(_GENBANK_CONTENT)) as mock_open, \
                 patch('time.sleep') as mock_sleep:
                _fetch_genbank_records(['X04770', 'X04771'], tmp_path)
            assert mock_open.call_args.kwargs['timeout'] == 99
            assert mock_sleep.call_args_list[0].args[0] == 2.5

            with patch('urllib.request.urlopen', side_effect=ConnectionResetError('reset')), \
                 patch('time.sleep') as mock_sleep:
                with pytest.raises(RuntimeError):
                    _fetch_genbank_records(['X04770'], tmp_path)
            assert mock_sleep.call_count == 4


# ── download_database_files ──────────────────────────────────────────────────

class TestDownloadDatabaseFiles:
    def test_downloads_required_and_optional_files(self, tmp_path: Path) -> None:
        rules_b, meta_b = _RULES_TSV_CONTENT.encode(), json.dumps(_METADATA).encode()

        # Standard download (formula_rules present, no example fasta)
        se = _seq_side_effect([
            _json_mock(_manifest_copy()), _bytes_mock(rules_b), _bytes_mock(meta_b),
            _bytes_mock(b'feature\tformula\n'), _bytes_mock(_GENBANK_CONTENT), _bytes_mock(_GENBANK_CONTENT),
        ])
        with patch('urllib.request.urlopen', side_effect=se), patch('time.sleep'):
            res = download_database_files('hsv_daehne_jaki', tmp_path / 'std')
        assert {'rules', 'metadata', 'formula_rules', 'genbank'} <= res.keys()
        assert res['example'] is None

        # Absent formula_rules
        se_no_formula = _seq_side_effect([
            _json_mock(_manifest_copy(entry0_updates={'formula_rules_path': ''})),
            _bytes_mock(rules_b), _bytes_mock(meta_b),
            _bytes_mock(_GENBANK_CONTENT), _bytes_mock(_GENBANK_CONTENT),
        ])
        with patch('urllib.request.urlopen', side_effect=se_no_formula), patch('time.sleep'):
            res_nf = download_database_files('hsv_daehne_jaki', tmp_path / 'nf')
        assert res_nf['formula_rules'] is None

        # With example.fasta
        se_ex = _seq_side_effect([
            _json_mock(_manifest_copy(entry0_updates={'example_fasta_path': 'databases/hsv_daehne_jaki/output/example.fasta'})),
            _bytes_mock(rules_b), _bytes_mock(meta_b), _bytes_mock(b'feature\tformula\n'),
            _bytes_mock(_EXAMPLE_FASTA_CONTENT), _bytes_mock(_GENBANK_CONTENT), _bytes_mock(_GENBANK_CONTENT),
        ])
        with patch('urllib.request.urlopen', side_effect=se_ex), patch('time.sleep'):
            res_ex = download_database_files('hsv_daehne_jaki', tmp_path / 'ex')
        assert isinstance(res_ex['example'], Path)
        assert res_ex['example'].read_bytes() == _EXAMPLE_FASTA_CONTENT

    @pytest.mark.parametrize(
        'present_file,missing_match',
        [
            ({'name': 'metadata.json', 'download_url': 'https://raw.test/metadata.json'}, 'missing required rules.tsv'),
            ({'name': 'rules.tsv', 'download_url': 'https://raw.test/rules.tsv'}, 'missing required metadata.json'),
        ],
    )
    def test_raises_when_required_file_missing(
        self, tmp_path: Path, present_file: dict[str, str], missing_match: str,
    ) -> None:
        with patch('respro.io.maintained_db.list_output_files', return_value=[present_file]):
            with pytest.raises(RuntimeError, match=missing_match):
                download_database_files('hsv_daehne_jaki', tmp_path)


# ── CLI: databases --list & --download ───────────────────────────────────────

class TestMaintainedDbCli:
    def test_list_prints_name_and_metadata(self) -> None:
        with (
            patch('respro.cli.maintained_db.list_maintained_databases', return_value=['hsv_daehne_jaki']),
            patch('respro.cli.maintained_db.fetch_database_metadata', return_value=_METADATA),
        ):
            result = runner.invoke(app, ['databases', '--list'])
        assert result.exit_code == 0
        for expected in ('hsv_daehne_jaki', 'HSV resistance database.', 'CC-BY-4.0'):
            assert expected in result.output
        assert 'Tags:' not in result.output

    @pytest.mark.parametrize(
        ('tags_value', 'expected_line'),
        [
            (['HIV', 'clinical'], 'Tags: HIV; clinical'),
            ('HIV; clinical', 'Tags: HIV; clinical'),
        ],
        ids=['list-tags', 'string-tags'],
    )
    def test_list_renders_tags_before_pmid_with_clean_line_breaks(
        self, tags_value: object, expected_line: str,
    ) -> None:
        meta_with_tags = {**_METADATA, 'tags': tags_value}
        with (
            patch('respro.cli.maintained_db.list_maintained_databases', return_value=['hsv_daehne_jaki']),
            patch('respro.cli.maintained_db.fetch_database_metadata', return_value=meta_with_tags),
        ):
            result = runner.invoke(app, ['databases', '--list'])
        assert result.exit_code == 0
        assert expected_line in result.output
        assert result.output.index(expected_line) < result.output.index('Publication PMID: 12345678')
        assert f'{expected_line}Publication PMID' not in result.output

    def test_list_empty_and_network_error(self) -> None:
        with patch('respro.cli.maintained_db.list_maintained_databases', return_value=[]):
            res = runner.invoke(app, ['databases', '--list'])
        assert res.exit_code == 0 and 'No databases found' in res.output

        with patch(
            'respro.cli.maintained_db.list_maintained_databases',
            side_effect=RuntimeError('Network error while fetching database listing: no network'),
        ):
            err = runner.invoke(app, ['databases', '--list'])
        assert err.exit_code != 0 and 'Network error' in (err.output + str(err.exception or ''))

    @pytest.mark.parametrize(
        'argv,expected_msg',
        [
            (['databases', '--list', '--download', 'hsv_daehne_jaki'], 'Use either --list or --download'),
            (['databases'], 'Provide either --list or --download NAME'),
        ],
    )
    def test_databases_flag_validation(self, argv: list[str], expected_msg: str) -> None:
        res = runner.invoke(app, argv)
        assert res.exit_code != 0
        assert expected_msg in strip_ansi(res.output + str(res.exception or ''))

    @pytest.mark.parametrize(
        'extra_args,expected_db_path,expected_additional',
        [
            (['--output', '{tmp}/custom.db'], Path('{tmp}/custom.db'), True),
            ([], Path('hsv_daehne_jaki.db'), True),
            (['--output', 'example'], Path('example') / 'hsv_daehne_jaki.db', True),
            (['--no-additional-info', '--output', '{tmp}/custom.db'], Path('{tmp}/custom.db'), False),
        ],
    )
    def test_download_calls_init_project(
        self, tmp_path: Path, extra_args: list[str], expected_db_path: Path, expected_additional: bool,
    ) -> None:
        args = [a.format(tmp=tmp_path) for a in extra_args]
        exp_path = Path(str(expected_db_path).format(tmp=tmp_path))
        with (
            patch('respro.cli.maintained_db.download_database_files', return_value=_fake_download_files(tmp_path)),
            patch('respro.cli.maintained_db.init_project') as mock_init,
        ):
            res = runner.invoke(app, ['databases', '--download', 'hsv_daehne_jaki', *args])
        assert res.exit_code == 0
        kw = mock_init.call_args.kwargs
        assert kw['name'] == 'hsv_daehne_jaki'
        assert kw['overwrite'] is True
        assert kw['additional_info'] is expected_additional
        assert kw['db_path'] == exp_path
        assert exp_path.name in res.output

    def test_download_error_cases(self, tmp_path: Path) -> None:
        with patch(
            'respro.cli.maintained_db.download_database_files',
            return_value=_fake_download_files(tmp_path, genbank=False),
        ):
            r1 = runner.invoke(app, ['databases', '--download', 'hsv_daehne_jaki', '--output', str(tmp_path / 'a.db')])
        assert r1.exit_code != 0 and 'No GenBank records' in (r1.output + str(r1.exception or ''))

        with patch('respro.cli.maintained_db.download_database_files', side_effect=RuntimeError('HTTP 404')):
            r2 = runner.invoke(app, ['databases', '--download', 'no_such_db', '--output', str(tmp_path / 'b.db')])
        assert r2.exit_code != 0 and 'HTTP 404' in (r2.output + str(r2.exception or ''))

        blocker = tmp_path / 'not_a_dir'
        blocker.write_text('file', encoding='utf-8')
        with patch('respro.cli.maintained_db.download_database_files', return_value=_fake_download_files(tmp_path)):
            r3 = runner.invoke(app, ['databases', '--download', 'hsv_daehne_jaki', '--output', str(blocker / 'c.db')])
        assert r3.exit_code != 0 and isinstance(r3.exception, SystemExit)


# ── S3 / S4 security & streaming hardening ───────────────────────────────────

class TestMaintainedDbSecurityHardening:
    @pytest.mark.parametrize(
        'valid_name',
        ['hsv_daehne_jaki', 'stanford-hiv', 'who-influenza', 'db.v1', 'A1_b-2.3'],
    )
    def test_validate_maintained_db_name_accepts_safe_names(self, valid_name: str) -> None:
        assert validate_maintained_db_name(valid_name) == valid_name

    @pytest.mark.parametrize(
        'bad_name',
        [
            '', '.', '..', '.hidden', '-leading-dash', '../escape', 'a/b', 'a\\b',
            '/abs', 'bad\x00name', 'bad name', 'bad\nname', 'badname\n', 'a' * 129,
        ],
    )
    def test_validate_maintained_db_name_rejects_unsafe_names(self, bad_name: str) -> None:
        with pytest.raises(ValueError):
            validate_maintained_db_name(bad_name)

    def test_unsafe_db_name_rejected_before_manifest_fetch(self) -> None:
        with patch('urllib.request.urlopen') as mock_open:
            with pytest.raises(ValueError):
                list_output_files('../escape')
            with pytest.raises(ValueError):
                fetch_database_metadata('a/b')
        mock_open.assert_not_called()

    @pytest.mark.parametrize('bad_source', ['../escape', 'a/b', '/abs', '.', '..', 'bad\x00db', 'bad db'])
    def test_manifest_rejects_unsafe_source_name(self, bad_source: str) -> None:
        manifest = _manifest_copy(entry0_updates={'source_name': bad_source})
        with patch('urllib.request.urlopen', return_value=_json_mock(manifest)):
            with pytest.raises(RuntimeError, match='source_name'):
                list_maintained_databases()

    @pytest.mark.parametrize(
        'field,bad_path',
        [
            ('rules_path', '/etc/passwd'),
            ('rules_path', 'databases/../secret.tsv'),
            ('rules_path', 'databases/./rules.tsv'),
            ('rules_path', 'databases\\rules.tsv'),
            ('rules_path', 'https://evil.example/rules.tsv'),
            ('rules_path', 'file:///etc/passwd'),
            ('rules_path', '//evil.example/rules.tsv'),
            ('rules_path', 'databases/a/rules.tsv?token=1'),
            ('rules_path', 'databases/a/rules.tsv#frag'),
            ('rules_path', 'databases/%2e%2e/rules.tsv'),
            ('rules_path', 'databases/a%2fb/rules.tsv'),
            ('rules_path', 'databases/a%5cb/rules.tsv'),
            ('rules_path', 'databases/a\x00b/rules.tsv'),
            ('metadata_path', 'databases/a//metadata.json'),
            ('formula_rules_path', '../formula.tsv'),
            ('example_fasta_path', 'https://evil.example/ex.fasta'),
        ],
    )
    def test_manifest_rejects_unsafe_relative_paths(self, field: str, bad_path: str) -> None:
        manifest = _manifest_copy(entry0_updates={field: bad_path})
        with patch('urllib.request.urlopen', return_value=_json_mock(manifest)):
            with pytest.raises(RuntimeError, match='Malformed manifest'):
                list_maintained_databases()

    @pytest.mark.parametrize(
        'bad_url',
        [
            'https://evil.example/rules.tsv',
            'http://raw.githubusercontent.com/the-foxlab/respro-databases/main/databases/x/rules.tsv',
            'https://raw.githubusercontent.com:8443/the-foxlab/respro-databases/main/databases/x/rules.tsv',
            'https://user:pass@raw.githubusercontent.com/the-foxlab/respro-databases/main/databases/x/rules.tsv',
            'https://raw.githubusercontent.com/the-foxlab/respro-databases/main/other/rules.tsv',
            'file:///etc/passwd',
        ],
    )
    def test_rejects_untrusted_download_url(self, tmp_path: Path, bad_url: str) -> None:
        with patch(
            'respro.io.maintained_db.list_output_files',
            return_value=[
                {'name': 'rules.tsv', 'download_url': bad_url},
                {
                    'name': 'metadata.json',
                    'download_url': 'https://raw.githubusercontent.com/the-foxlab/respro-databases/main/databases/x/metadata.json',
                },
            ],
        ), patch('urllib.request.urlopen') as mock_open:
            with pytest.raises(RuntimeError, match='Blocked'):
                maintained_db.download_database_files('hsv_daehne_jaki', tmp_path)
        mock_open.assert_not_called()

    def test_http_redirects_blocked_cross_origin_out_of_prefix_and_hop_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        foreign_hits: list[str] = []
        secret_hits: list[str] = []

        class _ForeignHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                foreign_hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'ok')

            def log_message(self, format: str, *args: Any) -> None:
                return

        class _PrimaryHandler(http.server.BaseHTTPRequestHandler):
            foreign_port = 0

            def _redir(self, code: int, loc: str) -> None:
                self.send_response(code)
                self.send_header('Location', loc)
                self.end_headers()

            def do_GET(self) -> None:
                if self.path == '/databases/db1/cross':
                    self._redir(302, f'http://127.0.0.2:{self.foreign_port}/steal')
                elif self.path == '/databases/db1/out_prefix':
                    self._redir(302, '/secret/file.txt')
                elif self.path == '/databases/db1/to_file':
                    self._redir(302, 'file:///etc/passwd')
                elif self.path.startswith('/databases/db1/hop/'):
                    hop = int(self.path.rsplit('/', 1)[-1])
                    if hop < 8:
                        self._redir(301, f'/databases/db1/hop/{hop + 1}')
                    else:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b'reached')
                elif self.path == '/databases/db1/valid_redir':
                    self._redir(302, '/databases/db1/target.txt')
                elif self.path == '/databases/db1/target.txt':
                    body = b'valid-data'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == '/secret/file.txt':
                    secret_hits.append(self.path)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'secret')
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return

        srv_foreign = socketserver.TCPServer(('127.0.0.2', 0), _ForeignHandler)
        _PrimaryHandler.foreign_port = srv_foreign.server_address[1]
        srv_primary = socketserver.TCPServer(('127.0.0.1', 0), _PrimaryHandler)
        port_a = srv_primary.server_address[1]
        threading.Thread(target=srv_foreign.serve_forever, daemon=True).start()
        threading.Thread(target=srv_primary.serve_forever, daemon=True).start()
        try:
            base = f'http://127.0.0.1:{port_a}/databases'
            monkeypatch.setattr(
                maintained_db,
                'CLI_CONFIG',
                dataclasses.replace(
                    maintained_db.CLI_CONFIG,
                    urls=dataclasses.replace(maintained_db.CLI_CONFIG.urls, github_respro_db_raw=base),
                ),
            )
            for path, match in (
                ('cross', 'cross-origin'),
                ('out_prefix', 'out-of-prefix'),
                ('to_file', 'scheme'),
                ('hop/1', 'maximum redirects'),
            ):
                with pytest.raises(RuntimeError, match=match):
                    maintained_db._download_file(f'{base}/db1/{path}', tmp_path / 'out.txt', path)
            assert foreign_hits == [] and secret_hits == []

            ok = maintained_db._download_file(f'{base}/db1/valid_redir', tmp_path / 'ok.txt', 'valid')
            assert ok.read_bytes() == b'valid-data'
        finally:
            srv_primary.shutdown()
            srv_foreign.shutdown()

    def test_genbank_cross_origin_redirect_is_not_retried(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class _GenbankRedirectHandler(http.server.BaseHTTPRequestHandler):
            hits = 0

            def do_GET(self) -> None:
                type(self).hits += 1
                self.send_response(302)
                self.send_header('Location', 'http://127.0.0.2:9/evil.gb')
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                return

        srv = socketserver.TCPServer(('127.0.0.1', 0), _GenbankRedirectHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            monkeypatch.setattr(
                maintained_db,
                'CLI_CONFIG',
                dataclasses.replace(
                    maintained_db.CLI_CONFIG,
                    urls=dataclasses.replace(
                        maintained_db.CLI_CONFIG.urls,
                        ncbi_nuccore_efetch=f'http://127.0.0.1:{port}/{{accession}}.gb',
                    ),
                ),
            )
            with pytest.raises(RuntimeError, match='cross-origin'):
                _fetch_genbank_records(['X04770'], tmp_path)
            assert _GenbankRedirectHandler.hits == 1
        finally:
            srv.shutdown()

    def test_streaming_byte_caps_and_partial_temp_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(maintained_db, '_MAX_MANIFEST_BYTES', 32)
        monkeypatch.setattr(maintained_db, '_MAX_DOWNLOAD_BYTES', 32)
        monkeypatch.setattr(maintained_db, '_MAX_GENBANK_BYTES', 32)

        # 1. Manifest Content-Length and chunk overflow
        over_hdr = MagicMock()
        over_hdr.__enter__ = MagicMock(
            return_value=MagicMock(headers={'Content-Length': '64'}, read=MagicMock(return_value=b'{}'))
        )
        over_hdr.__exit__ = MagicMock(return_value=False)
        for mock_resp in (over_hdr, _bytes_mock(b'{"databases": [], "pad": "1234567890"}')):
            with patch('urllib.request.urlopen', return_value=mock_resp):
                with pytest.raises(RuntimeError, match='maximum allowed size'):
                    list_maintained_databases()

        # 2. _download_file cap + mid-stream OSError partial cleanup
        raw_url = 'https://raw.githubusercontent.com/the-foxlab/respro-databases/main/databases/a/rules.tsv'
        dest = tmp_path / 'rules.tsv'
        with patch('urllib.request.urlopen', return_value=_bytes_mock(b'x' * 40)):
            with pytest.raises(RuntimeError, match='maximum allowed size'):
                maintained_db._download_file(raw_url, dest, 'rules.tsv')
        assert not dest.exists() and list(tmp_path.iterdir()) == []

        err_resp = MagicMock()
        err_resp.__enter__ = MagicMock(
            return_value=MagicMock(headers={}, read=MagicMock(side_effect=[b'abc', OSError('drop')]))
        )
        err_resp.__exit__ = MagicMock(return_value=False)
        with patch('urllib.request.urlopen', return_value=err_resp):
            with pytest.raises(RuntimeError, match='Network error'):
                maintained_db._download_file(raw_url, dest, 'rules.tsv')
        assert list(tmp_path.iterdir()) == []

        # 3. GenBank chunk overflow + chunk-boundary LOCUS check + cleanup
        gb_dir = tmp_path / 'gb'
        gb_dir.mkdir()
        with patch('urllib.request.urlopen', return_value=_bytes_mock(b'LOCUS ' + b'A' * 40)):
            with pytest.raises(RuntimeError, match='maximum allowed size'):
                _fetch_genbank_records(['X04770'], gb_dir)
        assert list(gb_dir.iterdir()) == []

        monkeypatch.setattr(maintained_db, '_STREAM_CHUNK_BYTES', 3)
        monkeypatch.setattr(maintained_db, '_MAX_GENBANK_BYTES', 128)
        split_gb = b'LOCUS   X04770\n//\n'
        with patch('urllib.request.urlopen', return_value=_bytes_mock(split_gb)):
            paths = _fetch_genbank_records(['X04770'], gb_dir)
        assert len(paths) == 1 and paths[0].read_bytes() == split_gb
