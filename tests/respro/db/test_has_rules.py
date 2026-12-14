"""Tests for feature.has_rules schema, filtered loading, and transactional import updates."""

from __future__ import annotations

import sqlite3
import textwrap
import uuid
from pathlib import Path

import pytest
from typer.testing import CliRunner

from respro.cli.init import init_project
from respro.cli.main import app
from respro.db.features import load_features, load_features_for_reference
from respro.db.rules.main import import_rules_with_summary
from respro.db.schema import PROJECT_SCHEMA_VERSION, create_schema, open_project_db
from tests.conftest import TINY_REF_SEQ, write_genbank
from tests.helpers.db_factory import build_project_db

_EMPTY_RULES_HDR = 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\n'
_SINGLE_RULE_TSV = _EMPTY_RULES_HDR + 'gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\n'


def _has_rules_by_name(conn: sqlite3.Connection) -> dict[str, int]:
    return {r['name']: r['has_rules'] for r in conn.execute('SELECT name, has_rules FROM feature').fetchall()}


def _make_ruled_db(db_path: Path, *, ruled: list[str], ruleless: list[str]) -> Path:
    seq = 'ATGGGGTTTAAACCCGGGTTTAAACCCGGG'
    return build_project_db(
        db_path,
        name='HasRules',
        schema_version=1,
        references=[{
            'name': 'refX', 'length': 1000, 'organism': 'OrgX',
            'features': [{'name': n, 'protein': n, 'start': 0, 'end': 30, 'nt_sequence': seq} for n in ruled + ruleless],
        }],
        rules=[{'feature': n, 'drug': 'd1', 'position': 0, 'reference': 'M', 'mutation': 'T'} for n in ruled],
        mark_has_rules=True,
    )


@pytest.fixture()
def tiny_genbank(tmp_path: Path) -> Path:
    return write_genbank(tmp_path / 'tiny.gb', [{
        'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ,
        'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}],
    }])


class TestHasRulesSchemaAndLoading:
    def test_schema_version_column_and_default_zero(self, tmp_path: Path) -> None:
        assert PROJECT_SCHEMA_VERSION == 5
        conn = create_schema(tmp_path / 'fresh.db')
        try:
            cols = {r['name'] for r in conn.execute('PRAGMA table_info(feature)').fetchall()}
            assert 'has_rules' in cols
            project_cols = {r['name'] for r in conn.execute('PRAGMA table_info(project)').fetchall()}
            assert 'metadata_tags' in project_cols
            drug_cols = {r['name'] for r in conn.execute('PRAGMA table_info(drug)').fetchall()}
            assert 'kind' in drug_cols
            conn.execute('INSERT INTO project (name, schema_version, uuid) VALUES (?, ?, ?)', ('P', 5, str(uuid.uuid4())))
            conn.execute('INSERT INTO reference (project_id, name, length) VALUES (?, ?, ?)', (1, 'refX', 1000))
            conn.execute('INSERT INTO feature (reference_id, name, start, end) VALUES (?, ?, ?, ?)', (1, 'f1', 0, 30))
            conn.execute('INSERT INTO drug (project_id, name) VALUES (?, ?)', (1, 'druga'))
            assert conn.execute('SELECT has_rules FROM feature WHERE name = ?', ('f1',)).fetchone()['has_rules'] == 0
            assert conn.execute('SELECT metadata_tags FROM project WHERE id = 1').fetchone()['metadata_tags'] == ''
            assert conn.execute('SELECT kind FROM drug WHERE name = ?', ('druga',)).fetchone()['kind'] == 'drug'
        finally:
            conn.close()

    def test_schema_4_db_rejected_naming_metadata_tags_and_drug_kind(self, tmp_path: Path) -> None:
        legacy_db = tmp_path / 'schema4.db'
        conn = create_schema(legacy_db)
        try:
            conn.execute('ALTER TABLE project DROP COLUMN metadata_tags')
            conn.execute('ALTER TABLE drug DROP COLUMN kind')
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(ValueError, match='Project database schema mismatch') as exc_info:
            open_project_db(legacy_db)
        msg = str(exc_info.value)
        assert 'metadata_tags' in msg
        assert 'drug: kind' in msg

    def test_load_features_filters_to_ruled_only(self, tmp_path: Path) -> None:
        conn = open_project_db(_make_ruled_db(tmp_path / 'filtered.db', ruled=['ruledA'], ruleless=['orphanC']))
        try:
            assert [f.name for f in load_features(conn)] == ['ruledA']
            assert [f.name for f in load_features_for_reference(conn, 1)] == ['ruledA']
        finally:
            conn.close()


class TestHasRulesOnImport:
    @pytest.mark.parametrize('tsv_text,expected', [(_SINGLE_RULE_TSV, {'gag': 1}), (_EMPTY_RULES_HDR, {'gag': 0})])
    def test_init_sets_or_preserves_flag(self, tmp_path: Path, tiny_genbank: Path, tsv_text: str, expected: dict[str, int]) -> None:
        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text(tsv_text)
        db = tmp_path / 'proj.db'
        init_project(db_path=db, name='test', genbank_paths=[tiny_genbank], rules_tsv=rules_tsv, additional_info=False)
        conn = open_project_db(db)
        try:
            assert _has_rules_by_name(conn) == expected
        finally:
            conn.close()

    @pytest.mark.parametrize('extra_args,expected', [([], {'gag': 1}), (['--validate'], {'gag': 0})])
    def test_cli_add_flips_flag_unless_validate_only(
        self, tmp_path: Path, tiny_genbank: Path, extra_args: list[str], expected: dict[str, int],
    ) -> None:
        empty = tmp_path / 'empty.tsv'
        empty.write_text(_EMPTY_RULES_HDR)
        db = tmp_path / 'proj.db'
        init_project(db_path=db, name='test', genbank_paths=[tiny_genbank], rules_tsv=empty, additional_info=False)

        add_tsv = tmp_path / 'add.tsv'
        add_tsv.write_text(_SINGLE_RULE_TSV)
        res = CliRunner().invoke(app, ['add', '--project', str(db), '--rules', str(add_tsv), '--no-additional-info', *extra_args])
        assert res.exit_code == 0, res.output
        conn = open_project_db(db)
        try:
            assert _has_rules_by_name(conn) == expected
        finally:
            conn.close()

    def test_formula_member_rule_flips_flag(self, tmp_path: Path, tiny_genbank: Path) -> None:
        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text(textwrap.dedent("""\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
            gag\ttiny_ref\t2\tK\tE\t\tunknown\tmut_A
            gag\ttiny_ref\t6\tP\tV\t\tunknown\tmut_B
        """))
        formula_tsv = tmp_path / 'formula.tsv'
        formula_tsv.write_text(textwrap.dedent("""\
            group_id\tantiviral\texpression\tphenotype
            group_1\tDrugA\tmut_A AND mut_B\tresistant
        """))
        db = tmp_path / 'proj.db'
        init_project(db_path=db, name='test', genbank_paths=[tiny_genbank], rules_tsv=rules_tsv, formula_rules_tsv=formula_tsv, additional_info=False)
        conn = open_project_db(db)
        try:
            assert _has_rules_by_name(conn) == {'gag': 1}
        finally:
            conn.close()

    def test_failed_import_rolls_back_flag(self, tmp_path: Path, tiny_genbank: Path) -> None:
        db = tmp_path / 'proj.db'
        empty = tmp_path / 'empty.tsv'
        empty.write_text(_EMPTY_RULES_HDR)
        init_project(db_path=db, name='test', genbank_paths=[tiny_genbank], rules_tsv=empty, additional_info=False)
        add_tsv = tmp_path / 'add.tsv'
        add_tsv.write_text(_SINGLE_RULE_TSV)

        conn = open_project_db(db)
        try:
            conn.execute('SAVEPOINT import_test')
            import_rules_with_summary(conn, 1, add_tsv, additional_info=False)
            assert _has_rules_by_name(conn) == {'gag': 1}
            conn.execute('ROLLBACK TO SAVEPOINT import_test')
            conn.execute('RELEASE SAVEPOINT import_test')
            assert _has_rules_by_name(conn) == {'gag': 0}
        finally:
            conn.close()
