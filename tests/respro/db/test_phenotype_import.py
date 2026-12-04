"""Tests for rank-based phenotype import, schema/model defaults, and rank inference."""

from __future__ import annotations

from pathlib import Path

import pytest

from respro.cli.init import init_project
from respro.core.phenotype_ranks import label_to_rank
from respro.db.models import ResistanceRule, ResistanceRuleSet
from respro.db.schema import create_schema, open_project_db
from tests.conftest import TINY_REF_SEQ, write_genbank


def _import_phenotypes(tmp_path: Path, rows: list[tuple]) -> Path:
    gb = write_genbank(tmp_path / 'tiny.gb', [{
        'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ,
        'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}],
    }])
    header = 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\n'
    tsv = tmp_path / 'rules.tsv'
    tsv.write_text(header + ''.join('\t'.join(str(c) for c in r) + '\n' for r in rows))
    db = tmp_path / 'proj.db'
    init_project(db_path=db, name='t', genbank_paths=[gb], rules_tsv=tsv, additional_info=False)
    return db


def _stored_phenotypes(db: Path) -> list[tuple[str, str]]:
    conn = open_project_db(db)
    try:
        return [(r['phenotype'], r['clinical_phenotype']) for r in conn.execute('SELECT phenotype, clinical_phenotype FROM resistance_rule ORDER BY id').fetchall()]
    finally:
        conn.close()


def _inferred_ranks(db: Path) -> set[int]:
    ranks: set[int] = set()
    for p, cp in _stored_phenotypes(db):
        for label in (p.strip(), cp.strip()):
            if label and (rank := label_to_rank(label)) is not None:
                ranks.add(rank)
    return ranks


class TestPhenotypeImport:
    @pytest.mark.parametrize(
        'raw_label,expected',
        [
            ('Low-level resistance', 'low-level resistance'),
            ('  Low-Level Resistance  ', 'low-level resistance'),
            ('HRI', 'hri'),
            ('3', 'low-level resistance'),
            ('2', 'potential low-level resistance'),
            ('', ''),
        ],
    )
    def test_verbatim_bare_rank_and_empty_storage(self, tmp_path: Path, raw_label: str, expected: str) -> None:
        db = _import_phenotypes(tmp_path, [('gag', 'tiny_ref', 2, 'K', 'E', 'DrugA', raw_label)])
        assert _stored_phenotypes(db) == [(expected, '')]

    @pytest.mark.parametrize('bad_label', ['foobar', 'res'])
    def test_unknown_label_hard_fails(self, tmp_path: Path, bad_label: str) -> None:
        with pytest.raises(ValueError, match='Unknown phenotype label'):
            _import_phenotypes(tmp_path, [('gag', 'tiny_ref', 2, 'K', 'E', 'DrugA', bad_label)])

    def test_multiple_unknown_labels_all_reported_in_one_pass(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc_info:
            _import_phenotypes(tmp_path, [
                ('gag', 'tiny_ref', 2, 'K', 'E', 'DrugA', 'foobar'),
                ('gag', 'tiny_ref', 3, 'A', 'E', 'DrugA', 'bazqux'),
            ])
        msg = str(exc_info.value)
        assert 'foobar' in msg and 'bazqux' in msg

    @pytest.mark.parametrize(
        'rows,expected_ranks',
        [
            ([('gag', 'tiny_ref', 2, 'K', 'E', 'DrugA', 'Susceptible'), ('gag', 'tiny_ref', 6, 'P', 'V', 'DrugA', 'Intermediate'), ('gag', 'tiny_ref', 4, 'F', 'L', 'DrugA', 'Resistant')], {1, 4, 5}),
            ([('gag', 'tiny_ref', 2, 'K', 'E', 'DrugA', 'Susceptible'), ('gag', 'tiny_ref', 6, 'P', 'V', 'DrugA', 'Resistant')], {1, 5}),
            ([('gag', 'tiny_ref', 2, 'K', 'E', 'DrugA', '')], set()),
        ],
    )
    def test_phenotype_ranks_inference(self, tmp_path: Path, rows: list[tuple], expected_ranks: set[int]) -> None:
        assert _inferred_ranks(_import_phenotypes(tmp_path, rows)) == expected_ranks


class TestPhenotypeDefaults:
    def test_schema_tables_and_models_default_to_empty_string(self, tmp_path: Path) -> None:
        conn = create_schema(tmp_path / 't.db')
        try:
            conn.execute("INSERT INTO project (name) VALUES ('p')")
            conn.execute("INSERT INTO reference (project_id, name, length) VALUES (1, 'r', 9)")
            conn.execute("INSERT INTO feature (reference_id, name, start, end, strand) VALUES (1, 'g', 0, 9, '+')")
            conn.execute("INSERT INTO drug (project_id, name) VALUES (1, 'd')")
            conn.execute("INSERT INTO resistance_rule (feature_id, drug_id, position, mutation) VALUES (1, 1, 1, 'E')")
            conn.execute("INSERT INTO resistance_formula_rule (drug_id, formula_id, normalized_expression) VALUES (1, 'f1', 'mut_A')")
            r1 = conn.execute('SELECT phenotype, clinical_phenotype FROM resistance_rule WHERE id = 1').fetchone()
            r2 = conn.execute('SELECT phenotype, clinical_phenotype FROM resistance_formula_rule WHERE id = 1').fetchone()
            assert (r1['phenotype'], r1['clinical_phenotype']) == ('', '')
            assert (r2['phenotype'], r2['clinical_phenotype']) == ('', '')
        finally:
            conn.close()

        rule = ResistanceRule(
            id=1, feature_name='g', feature_id=1, drug_name='d', drug_id=1,
            reference_identifier='', position=1, reference='K', mutation='E', phenotype='resistant',
        )
        assert rule.clinical_phenotype == ''
        assert ResistanceRuleSet(id=1, drug_name='d', drug_id=1, phenotype='resistant').clinical_phenotype == ''
