"""Tests for project initialization, rule/formula import, GenBank parsing, and metadata."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqFeature import CompoundLocation, FeatureLocation, SeqFeature
from Bio.SeqRecord import SeqRecord
from typer.testing import CliRunner

from respro.cli.init import add_to_project, init_project
from respro.cli.main import app
from respro.core.coordinates import exon_junction_cds_offsets
from respro.db.algorithms import load_interpretation_algorithms
from respro.db.cache import load_cached_mappings, sequence_checksum
from respro.db.drugs import consolidate_drug_names_to_lowercase, get_or_create_drug_id
from respro.db.features import (
    _is_ncbi_protein_accession,
    load_features,
    load_features_for_reference,
)
from respro.db.models import (
    FeatureRecord,
    FeatureSegment,
    is_internal_formula_component_drug_name,
)
from respro.db.project_metadata import load_metadata_json
from respro.db.rules.alleles import resolve_anchorless_deletion as _resolve_anchorless_deletion
from respro.db.rules.features import detect_coordinate_base as _detect_coordinate_base
from respro.db.rules.features import (
    validate_reference_amino_acids as _validate_reference_amino_acids,
)
from respro.db.rules.importer import _resolve_drug_header
from respro.db.rules_queries import (
    list_plot_metadata_for_display,
    list_rules_for_display,
    load_rules,
)
from respro.db.schema import create_schema, open_project_db
from respro.io.genbank import parse_genbank_records
from tests.conftest import TINY_REF_SEQ, write_genbank
from tests.helpers.db_factory import build_project_db

# ── Shared constants, fixtures & helpers ──────────────────────────────────────

_AA_SEQ = 'MKAFGP'       # 0-based 0..5 = M K A F G P
_AA_SEQ_TIE = 'MMKAFG'   # pos=1 with ref='M' matches both 0-based and 1-based


def _feature_row(
    feature_name: str, aa_sequence: str, reference_name: str = 'ref1',
    reference_accession: str = 'ACC1', feature_id: int = 1, alias_rank: int = 0,
) -> dict:
    return {
        'feature_id': feature_id, 'feature_name': feature_name, 'aa_sequence': aa_sequence,
        'reference_name': reference_name, 'reference_accession': reference_accession, 'alias_rank': alias_rank,
    }


def _features(feature_name: str, aa_seq: str, **kwargs) -> dict[str, list[dict]]:
    return {feature_name: [_feature_row(feature_name, aa_seq, **kwargs)]}


def _rule(
    feature: str, position: int | str, reference: str, mutation: str = 'E',
    reference_identifier: str = '', antiviral: str = 'DrugX',
) -> dict[str, str]:
    row = {'feature': feature, 'position': str(position), 'reference': reference, 'mutation': mutation, 'antiviral': antiviral}
    if reference_identifier:
        row['reference_identifier'] = reference_identifier
    return row


@pytest.fixture()
def tiny_genbank(tmp_path: Path) -> Path:
    return write_genbank(tmp_path / 'tiny.gb', [{
        'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ,
        'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}],
    }])


def _init_from_tsv(
    tmp_path: Path,
    genbank_path: Path,
    rules_text: str,
    *,
    formula_text: str | None = None,
    metadata_text: str | None = None,
    additional_info: bool = False,
    name: str = 'test',
) -> Path:
    rules_tsv = tmp_path / 'rules.tsv'
    rules_tsv.write_text(textwrap.dedent(rules_text), encoding='utf-8')
    formula_tsv: Path | None = None
    if formula_text is not None:
        formula_tsv = tmp_path / 'formula.tsv'
        formula_tsv.write_text(textwrap.dedent(formula_text), encoding='utf-8')
    meta_json: Path | None = None
    if metadata_text is not None:
        meta_json = tmp_path / 'metadata.json'
        meta_json.write_text(metadata_text, encoding='utf-8')
    db = tmp_path / 'proj.db'
    init_project(
        db_path=db, name=name, genbank_paths=[genbank_path], rules_tsv=rules_tsv,
        formula_rules_tsv=formula_tsv, metadata_json=meta_json, additional_info=additional_info,
    )
    return db


def _query(db: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ── Coordinate base detection & reference AA validation ───────────────────────

class TestCoordinateBaseAndRefValidation:
    @pytest.mark.parametrize(
        'rows,features,allowed_refs,expected',
        [
            ([_rule('gX', 1, 'M'), _rule('gX', 2, 'K')], _features('gX', _AA_SEQ), None, 1),
            ([_rule('gX', 0, 'M'), _rule('gX', 1, 'K'), _rule('gX', 2, 'A')], _features('gX', _AA_SEQ), None, 0),
            ([{'feature': 'gX', 'position': '3', 'mutation': 'E', 'antiviral': 'DrugX'}], _features('gX', _AA_SEQ), None, 1),
            ([_rule('unknown', 1, 'M')], _features('gX', _AA_SEQ), None, 1),
            ([_rule('gX', 1, 'M')], _features('gX', ''), None, 1),
            ([_rule('gX', 1, 'M')], _features('gX', _AA_SEQ_TIE), None, 1),
            ([_rule('gX', 'n/a', 'M')], _features('gX', _AA_SEQ), None, 1),
            ([_rule('gX', 1, 'M', reference_identifier='UNKNOWN_REF')], _features('gX', _AA_SEQ), {'tiny_ref'}, 1),
            (
                [_rule('gX', 1, 'M', reference_identifier='ACC2')],
                {'gX': [_feature_row('gX', 'QQQQQQ', 'ref1', 'ACC1', 1), _feature_row('gX', _AA_SEQ, 'ref2', 'ACC2', 2)]},
                None, 1,
            ),
        ],
    )
    def test_detect_coordinate_base(self, rows: list[dict], features: dict, allowed_refs: set[str] | None, expected: int) -> None:
        kwargs = {'allowed_reference_identifiers': allowed_refs} if allowed_refs is not None else {}
        assert _detect_coordinate_base(rows, features, **kwargs) == expected

    def test_detect_coordinate_base_raises_when_neither_matches(self) -> None:
        with pytest.raises(ValueError, match='coordinate system could not be determined'):
            _detect_coordinate_base([_rule('gX', 3, 'Z')], _features('gX', _AA_SEQ))

    @pytest.mark.parametrize(
        'rows,features,coord_base,allowed_refs',
        [
            ([_rule('gX', 1, 'M'), _rule('gX', 3, 'A'), _rule('gX', 6, 'P')], _features('gX', _AA_SEQ), 1, None),
            ([_rule('gX', 0, 'M'), _rule('gX', 2, 'A'), _rule('gX', 5, 'P')], _features('gX', _AA_SEQ), 0, None),
            ([{'feature': 'gX', 'position': '1', 'mutation': 'E', 'antiviral': 'DrugX'}], _features('gX', _AA_SEQ), 1, None),
            ([_rule('unknown', 1, 'Z'), _rule('gX', 'n/a', 'Z')], _features('gX', _AA_SEQ), 1, None),
            ([_rule('gX', 1, 'M')], _features('gX', ''), 1, None),
            ([_rule('gX', 1, 'm')], _features('gX', _AA_SEQ), 1, None),
            (
                [_rule('gX', 1, 'M', reference_identifier='ACC2')],
                {'gX': [_feature_row('gX', 'QQQQQQ', 'ref1', 'ACC1', 1), _feature_row('gX', _AA_SEQ, 'ref2', 'ACC2', 2)]},
                1, None,
            ),
            ([_rule('gX', 1, 'Z', reference_identifier='UNKNOWN_REF')], _features('gX', _AA_SEQ), 1, {'tiny_ref'}),
        ],
    )
    def test_validate_ref_aa_passes_or_skips(
        self, rows: list[dict], features: dict, coord_base: int, allowed_refs: set[str] | None, caplog,
    ) -> None:
        kwargs = {'allowed_reference_identifiers': allowed_refs} if allowed_refs is not None else {}
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            keys = _validate_reference_amino_acids(rows, features, coord_base=coord_base, **kwargs)
        assert keys == set()
        assert not any('mismatch' in r.message.lower() or 'out of range' in r.message for r in caplog.records)

    def test_validate_ref_aa_warnings_dedup_and_out_of_range(self, caplog) -> None:
        # Single mismatch & dedup across antivirals
        rows = [_rule('gX', 1, 'K', antiviral=d) for d in ('DrugA', 'DrugB', 'DrugC')]
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            keys = _validate_reference_amino_acids(rows, _features('gX', _AA_SEQ), coord_base=1)
        assert keys == {('gX', '1', '', 'K')}
        msgs = [r.message for r in caplog.records if 'mismatch' in r.message.lower()]
        assert len(msgs) == 1 and "rule says 'K'" in msgs[0] and "feature sequence has 'M'" in msgs[0]
        assert msgs[0].count('pos 1 (1-based)') == 1

        # Multiple mismatches collected
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            keys3 = _validate_reference_amino_acids([_rule('gX', p, 'Z') for p in (1, 2, 3)], _features('gX', _AA_SEQ), coord_base=1)
        assert len(keys3) == 3

        # Wrong feature selected via reference_identifier
        caplog.clear()
        feats = {'gX': [_feature_row('gX', 'QQQQQQ', 'ref1', 'ACC1', 1), _feature_row('gX', _AA_SEQ, 'ref2', 'ACC2', 2)]}
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            keys_ref = _validate_reference_amino_acids([_rule('gX', 1, 'M', reference_identifier='ACC1')], feats, coord_base=1)
        assert ('gX', '1', 'ACC1', 'M') in keys_ref

        # Out-of-range (1-based & 0-based) warns once per position
        for pos, base in ((10, 1), (6, 0)):
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
                _validate_reference_amino_acids(
                    [_rule('gX', pos, 'M', antiviral='A'), _rule('gX', pos, 'M', antiviral='B')],
                    _features('gX', _AA_SEQ), coord_base=base,
                )
            oor = [r.message for r in caplog.records if 'out of range' in r.message]
            assert len(oor) == 1


# ── Formula schema & import workflows ─────────────────────────────────────────

class TestFormulaSchemaAndImport:
    def test_schema_includes_formula_tables_and_enforces_unique_members(self, tmp_path: Path) -> None:
        conn = create_schema(tmp_path / 'schema.db')
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            assert {'resistance_formula_rule', 'resistance_formula_rule_member', 'resistance_formula_rule_publication'} <= tables
            assert {'resistance_rule_set', 'resistance_rule_set_member', 'rule_set_publication'}.isdisjoint(tables)

            conn.execute('INSERT INTO project (name, schema_version) VALUES (?, ?)', ('t', 1))
            conn.execute('INSERT INTO reference (project_id, name, length) VALUES (?, ?, ?)', (1, 'ref1', 100))
            conn.execute('INSERT INTO feature (reference_id, name, start, end, strand) VALUES (?, ?, ?, ?, ?)', (1, 'gag', 0, 90, '+'))
            conn.execute('INSERT INTO drug (project_id, name) VALUES (?, ?)', (1, 'druga'))
            conn.execute('INSERT INTO resistance_rule (feature_id, drug_id, external_id, position, reference, mutation) VALUES (1, 1, ?, 1, ?, ?)', ('mut_k1e', 'K', 'E'))
            conn.execute('INSERT INTO resistance_formula_rule (drug_id, formula_id, normalized_expression, phenotype) VALUES (1, ?, ?, ?)', ('formula_1', 'mut_k1e', 'resistant'))
            conn.execute('INSERT INTO resistance_formula_rule_member (formula_rule_id, rule_id) VALUES (1, 1)')
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute('INSERT INTO resistance_formula_rule_member (formula_rule_id, rule_id) VALUES (1, 1)')
        finally:
            conn.close()

    def test_member_id_without_formula_and_placeholder_hidden_from_display(self, tmp_path: Path, tiny_genbank: Path) -> None:
        db1 = _init_from_tsv(tmp_path / 'd1' if False else tmp_path, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
            gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_A
            gag\ttiny_ref\t6\tP\tV\tDrugA\tresistant\tmut_B
            gag\ttiny_ref\t4\tF\tL\tDrugA\tresistant
        """)
        assert (_query(db1, 'SELECT COUNT(*) FROM resistance_rule')[0][0],
                _query(db1, 'SELECT COUNT(*) FROM resistance_formula_rule')[0][0],
                _query(db1, 'SELECT COUNT(*) FROM resistance_formula_rule_member')[0][0]) == (3, 0, 0)

        sub = tmp_path / 'placeholder'
        sub.mkdir()
        db2 = _init_from_tsv(sub, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
            gag\ttiny_ref\t2\tK\tE\t\tunknown\tmut_A
            gag\ttiny_ref\t6\tP\tV\t\tunknown\tmut_B
        """, formula_text="""\
            group_id\tantiviral\texpression\tphenotype
            group_1\tDrugA\tmut_A AND mut_B\tresistant
        """)
        conn = sqlite3.connect(str(db2))
        conn.row_factory = sqlite3.Row
        try:
            assert list_rules_for_display(conn) == []
            drugs = [r['name'] for r in conn.execute('SELECT name FROM drug').fetchall()]
            assert any(is_internal_formula_component_drug_name(n) for n in drugs)
            assert (conn.execute('SELECT COUNT(*) FROM resistance_rule').fetchone()[0],
                    conn.execute('SELECT COUNT(*) FROM resistance_formula_rule').fetchone()[0],
                    conn.execute('SELECT COUNT(*) FROM resistance_formula_rule_member').fetchone()[0]) == (2, 1, 2)
        finally:
            conn.close()

    def test_rules_display_includes_alias_and_group_metadata(self, project_db: Path) -> None:
        conn = sqlite3.connect(str(project_db))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('UPDATE drug SET name = ?, alias = ? WHERE id = 1', ('Acyclovir', 'ACV'))
            conn.execute(
                'INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) VALUES (?, ?, ?)',
                (1, 'drug_groups', '{"name": "drug_groups", "groups": {"Nucleoside analogues": ["Acyclovir"]}}'),
            )
            conn.commit()
            rows = list_rules_for_display(conn)
            plot_meta = list_plot_metadata_for_display(conn)
        finally:
            conn.close()
        assert rows[0]['drug'] == 'Acyclovir' and rows[0]['drug_group'] == 'Nucleoside analogues'
        assert plot_meta['drug_aliases']['acyclovir'] == 'ACV'
        assert plot_meta['drug_groups']['acyclovir'] == 'Nucleoside analogues'

    def test_duplicate_member_id_errors_and_signature_stripping(self, tmp_path: Path, tiny_genbank: Path, caplog) -> None:
        with pytest.raises(ValueError, match='duplicate member_id'):
            _init_from_tsv(tmp_path, tiny_genbank, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
                gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_dup
                gag\ttiny_ref\t6\tP\tV\tDrugA\tresistant\tmut_dup
            """)

        # Identical signature + same drug -> stripped and deduped
        d1 = tmp_path / 'same'
        d1.mkdir()
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            db1 = _init_from_tsv(d1, tiny_genbank, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
                gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_same
                gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_same
            """)
        assert [r['external_id'] for r in _query(db1, 'SELECT external_id FROM resistance_rule ORDER BY rowid')] == ['mut_same']
        assert any('member_id stripped' in rec.message for rec in caplog.records)

        # Identical signature + different drug -> both kept, second loses member_id
        d2 = tmp_path / 'diff_drug'
        d2.mkdir()
        db2 = _init_from_tsv(d2, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
            gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_shared
            gag\ttiny_ref\t2\tK\tE\tDrugB\tresistant\tmut_shared
        """)
        rows = _query(db2, 'SELECT r.external_id, d.name AS drug FROM resistance_rule r JOIN drug d ON d.id = r.drug_id ORDER BY r.rowid')
        assert [(r['external_id'], r['drug']) for r in rows] == [('mut_shared', 'druga'), ('', 'drugb')]

    def test_formula_expression_shared_members_contradictory_comment_and_soft_skip(
        self, tmp_path: Path, tiny_genbank: Path,
    ) -> None:
        # Complex expression + fold_ic50 + shared member across two groups + contradictory comment
        db = _init_from_tsv(tmp_path, tiny_genbank, """\
            member_id\tfeature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype
            mut_k2e\tgag\ttiny_ref\t2\tK\tE\tDrugSingle\tcontradictory
            mut_f4l\tgag\ttiny_ref\t4\tF\tL\tDrugSingle\tunknown
            mut_a6v\tgag\ttiny_ref\t6\tP\tV\tDrugSingle\tunknown
        """, formula_text="""\
            group_id\tantiviral\texpression\tphenotype\tclinical_phenotype\tic50\tfold_ic50\tsource\tcomment
            group_1\tDrugA\t(mut_k2e XOR mut_a6v) AND NOT mut_f4l\tresistant\tunknown\t\t3\tliterature\tExample formula
            group_2\tDrugB\tmut_k2e AND mut_a6v\tcontradictory\t\t\t\t\t
        """)
        f1 = _query(db, "SELECT * FROM resistance_formula_rule WHERE formula_id = 'group_1'")[0]
        assert f1['normalized_expression'] == '((mut_a6v XOR mut_k2e) AND (NOT mut_f4l))'
        assert (f1['fold_ic50'], f1['source'], f1['comment']) == ('3', 'literature', 'Example formula')
        assert _query(db, "SELECT comment FROM resistance_rule WHERE external_id = 'mut_k2e'")[0][0] == 'Publications have contradictory phenotype associations.'
        assert _query(db, "SELECT comment FROM resistance_formula_rule WHERE formula_id = 'group_2'")[0][0] == 'Publications have contradictory phenotype associations.'
        assert len(_query(db, "SELECT * FROM resistance_rule WHERE external_id = 'mut_k2e'")) == 1
        links = _query(db, """
            SELECT fr.formula_id, r.external_id FROM resistance_formula_rule_member frm
            JOIN resistance_formula_rule fr ON fr.id = frm.formula_rule_id
            JOIN resistance_rule r ON r.id = frm.rule_id ORDER BY fr.formula_id, r.external_id
        """)
        assert [(r['formula_id'], r['external_id']) for r in links] == [
            ('group_1', 'mut_a6v'), ('group_1', 'mut_f4l'), ('group_1', 'mut_k2e'),
            ('group_2', 'mut_a6v'), ('group_2', 'mut_k2e'),
        ]

        # add_to_project soft-skips formula referencing unknown atomic member
        add_r = tmp_path / 'add_rules.tsv'
        add_r.write_text('member_id\tfeature\treference_identifier\tposition\treference\tmutation\tantiviral\nmut_new\tgag\ttiny_ref\t3\tA\tV\tDrugA\n')
        add_f = tmp_path / 'add_formula.tsv'
        add_f.write_text('group_id\tantiviral\texpression\tphenotype\ngroup_missing\tDrugA\tmut_new AND missing_rule\tresistant\n')
        add_to_project(db_path=db, rules_tsv=add_r, formula_rules_tsv=add_f, additional_info=False, validate_only=True)
        assert _query(db, "SELECT COUNT(*) FROM resistance_formula_rule WHERE formula_id = 'group_missing'")[0][0] == 0


# ── Publications, drugs, IC50 & phenotypes ────────────────────────────────────

class TestPublicationsIc50AndPhenotypes:
    @pytest.mark.parametrize('pub_token,col,expected', [
        ('doi.org/10.1086/590668', 'doi', '10.1086/590668'),
        ('https://doi.org/10.1086/590668', 'doi', '10.1086/590668'),
        ('PMID:12345678', 'pubmed_id', '12345678'),
    ])
    def test_single_and_formula_publication_storage(
        self, tmp_path: Path, tiny_genbank: Path, pub_token: str, col: str, expected: str,
    ) -> None:
        db = _init_from_tsv(tmp_path, tiny_genbank, f"""\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tpublication\tmember_id
            gag\ttiny_ref\t2\tK\tE\tDrugA\t{pub_token}\tmut_A
        """, formula_text="""\
            group_id\tantiviral\texpression\tpublication
            combo_1\tDrugA\tmut_A\tdoi.org/10.1086/590668
        """)
        assert _query(db, f'SELECT p.{col} FROM publication p JOIN rule_publication rp ON rp.publication_id = p.id')[0][0] == expected
        assert _query(db, 'SELECT p.doi FROM publication p JOIN resistance_formula_rule_publication frp ON frp.publication_id = p.id')[0][0] == '10.1086/590668'

    def test_publication_enrichment_logging_dedup_and_rich_fields(
        self, tmp_path: Path, tiny_genbank: Path, caplog,
    ) -> None:
        # 1. DOI -> PMID + CrossRef title + rich fields + load_rules roundtrip
        d1 = tmp_path / 'doi_ok'
        d1.mkdir()
        with (
            caplog.at_level(logging.INFO, logger='respro.db'),
            patch('respro.db.rules.publications.fetch_pubmed_id_for_doi', return_value='12345678'),
            patch('respro.db.rules.publications.fetch_pubmed_metadata', return_value={'title': '', 'doi': '10.1086/590668', 'first_author': 'Smith J', 'year': '2021', 'journal': 'J Virol'}),
            patch('respro.db.rules.publications.fetch_publication_metadata', return_value={'title': 'CrossRef title', 'first_author': 'Doe A', 'year': '2022', 'journal': 'AAC'}),
        ):
            db1 = _init_from_tsv(d1, tiny_genbank, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tpublication
                gag\ttiny_ref\t2\tK\tE\tDrugA\tdoi.org/10.1086/590668
            """, additional_info=True)
        row = _query(db1, 'SELECT doi, pubmed_id, first_author, year, journal FROM publication')[0]
        assert (row['doi'], row['pubmed_id']) == ('10.1086/590668', '12345678')
        assert any('Resolved DOI 10.1086/590668 → PMID:12345678 and title successfully fetched via CrossRef' in r.message for r in caplog.records)

        # 2. PMID -> DOI + CrossRef + rich fields + dedup across 3 rows
        d2 = tmp_path / 'pmid_ok'
        d2.mkdir()
        caplog.clear()
        calls = [0]

        def _fake_pm(pmid: str, timeout: int = 3) -> dict:
            calls[0] += 1
            return {'title': 'PubMed title', 'doi': 'doi.org/10.1002/x', 'first_author': 'Smith J', 'year': '2021', 'journal': 'J Virol'}

        with (
            caplog.at_level(logging.INFO, logger='respro.db'),
            patch('respro.db.rules.publications.fetch_pubmed_metadata', side_effect=_fake_pm),
            patch('respro.db.rules.publications.fetch_publication_metadata', return_value={'title': 'CrossRef title'}),
        ):
            db2 = _init_from_tsv(d2, tiny_genbank, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tpublication
                gag\ttiny_ref\t2\tK\tE\tDrugA\tPMID:3034575
                gag\ttiny_ref\t4\tF\tL\tDrugA\tPMID:3034575
                gag\ttiny_ref\t6\tP\tV\tDrugA\tPMID:3034575
            """, additional_info=True)
        assert calls[0] == 1
        assert any('Resolved PMID 3034575 → DOI 10.1002/x and title successfully fetched via CrossRef' in r.message for r in caplog.records)
        conn = sqlite3.connect(str(db2))
        conn.row_factory = sqlite3.Row
        pubs = [p for r in load_rules(conn, reference_id=1) for p in r.publications]
        conn.close()
        assert pubs and (pubs[0].first_author, pubs[0].year, pubs[0].journal) == ('Smith J', '2021', 'J Virol')

        # 3. DOI without PMID -> CrossRef title without failure warning
        d3 = tmp_path / 'doi_no_pmid'
        d3.mkdir()
        caplog.clear()
        with (
            caplog.at_level(logging.INFO, logger='respro.db'),
            patch('respro.db.rules.publications.fetch_pubmed_id_for_doi', return_value=None),
            patch('respro.db.rules.publications.fetch_publication_metadata', return_value={'title': 'CR', 'first_author': 'Doe A', 'year': '2022', 'journal': 'AAC'}),
        ):
            db3 = _init_from_tsv(d3, tiny_genbank, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tpublication
                gag\ttiny_ref\t2\tK\tE\tDrugA\tdoi.org/10.1093/infdis/jiz577
            """, additional_info=True)
        r3 = _query(db3, 'SELECT first_author, year, journal FROM publication')[0]
        assert (r3['first_author'], r3['year'], r3['journal']) == ('Doe A', '2022', 'AAC')
        assert any('No PMID found and title successfully fetched via CrossRef' in r.message for r in caplog.records)
        assert not any('publication metadata lookup(s) failed' in r.message for r in caplog.records)

        # 4. Lookup failures summarized once
        d4 = tmp_path / 'pub_fail'
        d4.mkdir()
        caplog.clear()
        with (
            caplog.at_level(logging.WARNING, logger='respro.db.rules'),
            patch('respro.db.rules.publications.fetch_pubmed_id_for_doi', return_value=None),
            patch('respro.db.rules.publications.fetch_pubmed_metadata', return_value=None),
            patch('respro.db.rules.publications.fetch_publication_metadata', return_value=None),
        ):
            _init_from_tsv(d4, tiny_genbank, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tpublication
                gag\ttiny_ref\t2\tK\tE\tDrugA\tdoi.org/10.1086/590668
                gag\ttiny_ref\t6\tP\tV\tDrugA\tPMID:3034575
            """, additional_info=True)
        warns = [r.message for r in caplog.records if 'publication metadata lookup(s) failed' in r.message]
        assert len(warns) == 1 and 'DOI 10.1086/590668' in warns[0] and 'PMID:3034575' in warns[0]

    def test_drug_case_canonicalization_and_ic50_parsing(self, tmp_path: Path, tiny_genbank: Path) -> None:
        db = _init_from_tsv(tmp_path, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tic50\tfold_ic50\tmember_id
            gag\ttiny_ref\t2\tK\tE\tDrugA\t4\t>10x\tmut_A
            gag\ttiny_ref\t6\tP\tV\tdruga\tNone\t\tmut_B
        """, formula_text="""\
            group_id\tantiviral\texpression\tfold_ic50
            combo_1\tDrugA\tmut_A AND mut_B\t8.5 fold
        """)
        assert [r[0] for r in _query(db, 'SELECT name FROM drug')] == ['druga']
        assert [(r[0], r[1]) for r in _query(db, 'SELECT ic50, fold_ic50 FROM resistance_rule ORDER BY id')] == [('4', '10'), ('', '')]
        assert tuple(_query(db, 'SELECT ic50, fold_ic50 FROM resistance_formula_rule')[0]) == ('', '8.5')

    @pytest.mark.parametrize(
        'tsv_text,match',
        [
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tic_50\ngag\ttiny_ref\t2\tK\tE\tDrugA\tnot_numeric\n', 'invalid ic50 value'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tic50\tic_50\ngag\ttiny_ref\t2\tK\tE\tDrugA\t4\t5\n', 'only one IC50 column is allowed'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tfold_ic50\tfold_ic_50\ngag\ttiny_ref\t2\tK\tE\tDrugA\t4\t5\n', 'only one fold-IC50 column is allowed'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t2\tK\tK2EW\tDrugA\tresistant\n', "unrecognised mutation 'K2EW'"),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t5\tGP\tGP5A\tDrugA\tresistant\n', "unrecognised mutation 'GP5A'"),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t2\tK\tE\tDrugA\tres\n', 'Unknown phenotype label'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t2\tK\tF67del\tDrugA\tresistant\n', 'cannot resolve anchor for deletion'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t2\tK\tK\tDrugA\tresistant\n', 'does not change reference'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\ngag\ttiny_ref\t2\tK\tK\tDrugA\tresistant\tmut_A\n', 'does not change reference'),
            ('feature\tposition\treference\tmutation\tantiviral\ngag\t2\tK\tE\tDrugA\n', 'missing required field reference_identifier'),
            ('feature\treference_identifier\tposition\tmutation\tantiviral\ngag\ttiny_ref\t2\tE\tDrugA\n', 'missing required field reference'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\ttiny_ref\t3\tA\tQ3del\tDrugA\n', 'cannot resolve anchor'),
            ('feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\ttiny_ref\t1\tM\tM1del\tDrugA\n', 'cannot resolve anchor'),
        ],
    )
    def test_invalid_rules_tsv_rejected(self, tmp_path: Path, tiny_genbank: Path, tsv_text: str, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            _init_from_tsv(tmp_path, tiny_genbank, tsv_text)

    def test_phenotype_and_clinical_phenotype_normalization(self, tmp_path: Path, tiny_genbank: Path) -> None:
        db = _init_from_tsv(tmp_path, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tclinical_phenotype
            gag\ttiny_ref\t2\tK\tE\tDrugR\tresistant\tresistant
            gag\ttiny_ref\t3\tA\tV\tDrugI\tintermediate\tsensitive
            gag\ttiny_ref\t4\tF\tL\tDrugS\tsensitive\t
            gag\ttiny_ref\t5\tG\tA\tDrugU\tNone\t
            gag\ttiny_ref\t6\tP\tV\tDrugE\t\t
        """)
        obs = {r['d']: (r['phenotype'], r['clinical_phenotype']) for r in _query(
            db, 'SELECT d.name AS d, rr.phenotype, rr.clinical_phenotype FROM resistance_rule rr JOIN drug d ON d.id = rr.drug_id',
        )}
        assert obs == {
            'drugr': ('resistant', 'resistant'),
            'drugi': ('intermediate', 'sensitive'),
            'drugs': ('sensitive', ''),
            'drugu': ('unknown', ''),
            'druge': ('', ''),
        }

        # Missing phenotype columns leave both empty
        d2 = tmp_path / 'nopheno'
        d2.mkdir()
        db2 = _init_from_tsv(d2, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral
            gag\ttiny_ref\t2\tK\tE\tDrugA
        """)
        assert tuple(_query(db2, 'SELECT phenotype, clinical_phenotype FROM resistance_rule')[0]) == ('', '')

    @pytest.mark.parametrize('bad_mut', ['K2Z', 'any', 'x'])
    def test_skips_unsupported_aa_and_ref_mismatch_and_missing_features(
        self, tmp_path: Path, tiny_genbank: Path, bad_mut: str, caplog,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            db = _init_from_tsv(tmp_path, tiny_genbank, f"""\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
                gag\ttiny_ref\t2\tK\t{bad_mut}\tDrugBad\tresistant\tmut_bad
                gag\ttiny_ref\t2\tZ\tE\tDrugMismatch\tresistant\tmut_mis
                gag\ttiny_ref\t3\tZ\tE\tDrugMismatchNoId\tresistant\t
                pol\ttiny_ref\t2\tK\tE\tDrugNoFeat\tresistant\t
                UL89\tref_ul89\t6\tP\tV\tDrugNoRef\tresistant\t
                gag\ttiny_ref\t6\tP\tV\tDrugGood\tresistant\tmut_ok
            """)
        assert _query(db, 'SELECT COUNT(*) FROM resistance_rule')[0][0] == 1
        assert {r[0] for r in _query(db, 'SELECT name FROM drug')} == {'druggood'}
        msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any('unsupported amino-acid tokens' in m for m in msgs)
        assert any('mismatch' in m.lower() for m in msgs)
        feat_warns = [m for m in msgs if 'feature(s) not found' in m]
        assert feat_warns and "feature 'pol', reference_identifier 'tiny_ref'" in feat_warns[0] and 'UL89' not in feat_warns[0]
        assert any('reference(s) not provided' in m and "'ref_ul89'" in m for m in msgs)


# ── Anchorless & direct/legacy indels + NCBI protein accession helper ────────

class TestIndelsAndAccessions:
    @pytest.mark.parametrize(
        'token,expected',
        [('YP_009137097.1', True), ('NP_123456.2', True), ('AAA12345.1', True),
         ('YP_009137097', False), ('thymidine_kinase', False), ('YP-009137097.1', False)],
    )
    def test_is_ncbi_protein_accession(self, token: str, expected: bool) -> None:
        assert _is_ncbi_protein_accession(token) is expected

    @pytest.mark.parametrize(
        'deleted,pos0,expected',
        [('A', 2, (1, 'K', 'KA2K')), ('FG', 3, (2, 'A', 'AFG3A')),
         ('M', 0, None), ('A', 3, None), ('AFXXXXXXXXX', 2, None)],
    )
    def test_resolve_anchorless_deletion(self, deleted: str, pos0: int, expected: tuple | None) -> None:
        assert _resolve_anchorless_deletion(deleted, pos0, _AA_SEQ) == expected

    def test_anchorless_direct_and_legacy_indels_import(self, tmp_path: Path, tiny_genbank: Path) -> None:
        db = _init_from_tsv(tmp_path, tiny_genbank, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral
            gag\ttiny_ref\t3\tA\tA3del\tDrug1
            gag\ttiny_ref\t4\tF\tFG4del\tDrug2
            gag\ttiny_ref\t4\tF\tFDDD\tDrug3
            gag\ttiny_ref\t6\tPK\tP\tDrug4
            gag\ttiny_ref\t4\tF\tF4FDDD\tDrug5
            gag\ttiny_ref\t6\tP\tPK6P\tDrug6
        """)
        rows = [(r[0], r[1], r[2]) for r in _query(db, 'SELECT position, reference, mutation FROM resistance_rule ORDER BY id')]
        assert rows == [(1, 'KA', 'K'), (2, 'AFG', 'A'), (3, 'F', 'FDDD'), (5, 'PK', 'P'), (3, 'F', 'FDDD'), (5, 'PK', 'P')]


# ── GenBank aliases, compound/spliced CDS, metadata, atomic init & consolidation ─

class TestGenbankMetadataAndAtomicInit:
    def test_gene_qualifier_compound_cds_and_negative_strand_segments(self, tmp_path: Path) -> None:
        # Forward compound CDS + loaders + cache
        gb = tmp_path / 'compound.gb'
        rec = SeqRecord(Seq('GCT' * 120), id='tiny_ref', name='tiny_ref', description='')
        rec.annotations['molecule_type'] = 'DNA'
        rec.annotations['accessions'] = ['tiny_ref']
        rec.features = [
            SeqFeature(FeatureLocation(0, 36, strand=1), type='CDS', qualifiers={'gene': ['UL23'], 'product': ['tk'], 'codon_start': ['1']}),
            SeqFeature(CompoundLocation([FeatureLocation(0, 18, strand=1), FeatureLocation(60, 78, strand=1)]), type='CDS', qualifiers={'gene': ['split_pol'], 'product': ['DNA pol'], 'codon_start': ['1']}),
            SeqFeature(CompoundLocation([FeatureLocation(30, 48, strand=-1), FeatureLocation(90, 108, strand=-1)]), type='CDS', qualifiers={'gene': ['split_neg'], 'product': ['Neg pol'], 'codon_start': ['1']}),
        ]
        with gb.open('w') as fh:
            SeqIO.write([rec], fh, 'genbank')

        db = _init_from_tsv(tmp_path, gb, """\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype
            UL23\ttiny_ref\t2\tA\tV\tDrugA\tresistant
            split_pol\ttiny_ref\t2\tA\tV\tDrugA\tresistant
            split_neg\ttiny_ref\t2\tS\tA\tDrugA\tresistant
        """)
        conn = open_project_db(db)
        try:
            pol = conn.execute("SELECT id, start, end FROM feature WHERE name = 'split_pol'").fetchone()
            neg = conn.execute("SELECT id, strand, start, end FROM feature WHERE name = 'split_neg'").fetchone()
            assert [(r['segment_index'], r['start'], r['end']) for r in conn.execute('SELECT segment_index, start, end FROM feature_segment WHERE feature_id = ? ORDER BY segment_index', (pol['id'],))] == [(0, 0, 18), (1, 60, 78)]
            assert neg['strand'] == '-' and (neg['start'], neg['end']) == (30, 108)
            assert [(r['segment_index'], r['start'], r['end']) for r in conn.execute('SELECT segment_index, start, end FROM feature_segment WHERE feature_id = ? ORDER BY segment_index', (neg['id'],))] == [(0, 30, 48), (1, 90, 108)]

            ref_id = conn.execute("SELECT id FROM reference WHERE name = 'tiny_ref'").fetchone()['id']
            assert len(load_features_for_reference(conn, ref_id)) == 3
            assert len(load_features(conn, ref_id)) == 3

            checksum = sequence_checksum('GCT' * 100)
            conn.execute('INSERT INTO query_reference (checksum) VALUES (?)', (checksum,))
            qrid = conn.execute('SELECT id FROM query_reference WHERE checksum = ?', (checksum,)).fetchone()['id']
            conn.execute('INSERT INTO query_feature_mapping (query_ref_id, feature_id, identity, cds_coverage, query_coverage, query_start, query_end, strand, cigar) VALUES (?, ?, 1, 1, 1, 0, 36, "+", "36M")', (qrid, pol['id']))
            conn.commit()
            cached = load_cached_mappings(conn, checksum)
            assert cached is not None and len(cached[0].feature.segments) == 2
        finally:
            conn.close()

    @pytest.mark.parametrize(
        'features_spec,expected_stored,expected_matched',
        [
            ([{'product': 'DNA polymerase', 'start': 1, 'end': 87, 'strand': '+'}], 'DNA polymerase', 'DNA polymerase'),
            ([{'feature': 'UL30', 'protein': 'DNA polymerase', 'start': 1, 'end': 87, 'strand': '+'}], 'UL30', 'UL30'),
            (
                [
                    {'feature': 'DNA polymerase', 'protein': 'Polymerase alpha', 'translation': 'MKAAAAAAAAAAAAAAAAAAAAAAAAAAA', 'start': 1, 'end': 87, 'strand': '+'},
                    {'feature': 'UL30', 'protein': 'DNA polymerase', 'translation': 'MKAAAAAAAAAAAAAAAAAAAAAAAAAAA', 'start': 88, 'end': 174, 'strand': '+'},
                ],
                'DNA polymerase', 'DNA polymerase',
            ),
        ],
    )
    def test_product_alias_and_canonical_precedence(
        self, tmp_path: Path, features_spec: list[dict], expected_stored: str, expected_matched: str, caplog,
    ) -> None:
        gb = write_genbank(tmp_path / 'alias.gb', [{
            'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ * len(features_spec),
            'features': features_spec,
        }])
        with caplog.at_level(logging.WARNING, logger='respro.db.rules'):
            db = _init_from_tsv(tmp_path, gb, """\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype
                DNA polymerase\ttiny_ref\t2\tK\tE\tDrugA\tresistant
            """)
        matched = _query(db, 'SELECT g.name FROM resistance_rule rr JOIN feature g ON g.id = rr.feature_id')[0][0]
        assert matched == expected_matched
        assert not any('feature(s) not found' in r.message for r in caplog.records)

    def test_init_fails_on_internal_stop_in_translation(self, tmp_path: Path) -> None:
        gb = write_genbank(tmp_path / 'stop.gb', [{
            'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ,
            'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+', 'translation': 'MK*FGP'}],
        }])
        with pytest.raises(ValueError, match='internal stop codon'):
            _init_from_tsv(tmp_path, gb, 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\ttiny_ref\t2\tK\tE\tDrugA\n')

    def test_metadata_storage_sanitization_and_unknown_key(self, tmp_path: Path, caplog) -> None:
        gb = write_genbank(tmp_path / 'ref.gb', [{
            'id': 'myref', 'accession': 'MYREF001', 'sequence': 'ATGAAAGCTTTTGGCCCCAAATTTGGGCCC',
            'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 30, 'strand': '+'}],
        }])
        meta = json.dumps({
            'Maintainers': ['A Curator', 'B Curator'], 'Contact': 'team@example.org',
            'Publication': '12345678', 'Website': 'https://example.org/db',
            'Description': 'Curated DB.', 'Maintainer update': '2026-04-21',
            'License': 'CC-BY-4.0', 'TSV checksum': 'sha256:abc123',
            'interpretation_algorithms': [{
                'name': 'effect_as_resistant',
                'rules': [
                    {'feature': 'gag', 'effect': ['frameshift'], 'reference': 'MYREF001', 'drug': 'Aciclovir'},
                    {'feature': 'gag', 'effect': ['frameshift'], 'reference': 'MYREF001', 'drug': 'UnknownDrug'},
                ],
            }],
        })
        with (
            caplog.at_level(logging.WARNING, logger='respro.cli.init'),
            patch('respro.db.project_metadata.fetch_pubmed_metadata', return_value={'title': 'x', 'doi': '10.1000/test'}),
        ):
            db = _init_from_tsv(tmp_path, gb, 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\tmyref\t2\tK\tE\tAciclovir\n', metadata_text=meta)

        row = _query(db, 'SELECT * FROM project LIMIT 1')[0]
        assert row['metadata_maintainers'] == 'A Curator; B Curator'
        assert row['metadata_publication_doi'] == '10.1000/test'
        assert row['metadata_license'] == 'CC-BY-4.0' and row['metadata_tsv_checksum'] == 'sha256:abc123'
        conn = open_project_db(db)
        algos = load_interpretation_algorithms(conn, int(row['id']))
        conn.close()
        assert algos == [{'name': 'effect_as_resistant', 'rules': [{'feature': 'gag', 'effect': ['frameshift'], 'reference': 'MYREF001', 'drug': 'Aciclovir'}]}]
        assert any('ignoring rule for unknown drug' in r.message for r in caplog.records)

        # Metadata without Publication still stores algorithms cleanly
        d_nopub = tmp_path / 'nopub'
        d_nopub.mkdir()
        db_np = _init_from_tsv(d_nopub, gb, 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\tmyref\t2\tK\tE\tAciclovir\n', metadata_text='{"Description": "No pub."}\n')
        assert _query(db_np, 'SELECT metadata_description FROM project LIMIT 1')[0][0] == 'No pub.'

        d2 = tmp_path / 'badmeta'
        d2.mkdir()
        with pytest.raises(ValueError, match='Invalid metadata key'):
            _init_from_tsv(d2, gb, 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\tMYREF001\t2\tK\tE\tTestDrug\n', metadata_text='{"UnknownField": "value"}\n')

    @pytest.mark.parametrize(
        ('meta_obj', 'expected'),
        [
            ({'tags': ['HIV', 'clinical']}, 'HIV; clinical'),
            ({'tags': 'HIV; clinical'}, 'HIV; clinical'),
            ({'tags': ' HIV ;; clinical '}, 'HIV; clinical'),
            ({'tag': ['HIV-1', 'Clinical Trial']}, 'HIV-1; Clinical Trial'),
            ({'Tags': '  Alpha ; ; Beta  '}, 'Alpha; Beta'),
            ({'tags': ''}, ''),
            ({'tags': []}, ''),
            ({'tags': ['  ', '']}, ''),
            ({'tags': None}, ''),
        ],
        ids=[
            'list', 'semicolon-str', 'extra-semicolons-and-spaces', 'singular-alias-casing',
            'capitalized-key', 'empty-str', 'empty-list', 'whitespace-list', 'null',
        ],
    )
    def test_load_metadata_json_normalizes_tags(
        self, tmp_path: Path, meta_obj: dict, expected: str,
    ) -> None:
        meta_path = tmp_path / 'meta.json'
        meta_path.write_text(json.dumps(meta_obj), encoding='utf-8')
        cols, _ = load_metadata_json(meta_path)
        assert cols.get('metadata_tags', '') == expected

    @pytest.mark.parametrize(
        'bad_value',
        [['HIV; clinical'], 123, {'a': 'b'}, ['HIV', 42], True],
        ids=['semicolon-in-list-item', 'int', 'dict', 'non-string-item', 'bool'],
    )
    def test_load_metadata_json_rejects_semicolon_items_and_invalid_tag_types(
        self, tmp_path: Path, bad_value: object,
    ) -> None:
        meta_path = tmp_path / 'meta.json'
        meta_path.write_text(json.dumps({'tags': bad_value}), encoding='utf-8')
        with pytest.raises(ValueError, match='tags'):
            load_metadata_json(meta_path)

    def test_init_persists_metadata_tags_and_add_preserves_them(
        self, tmp_path: Path, tiny_genbank: Path,
    ) -> None:
        rules_text = 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\ttiny_ref\t2\tK\tE\tDrugA\n'
        db = _init_from_tsv(
            tmp_path, tiny_genbank, rules_text, metadata_text=json.dumps({'tags': ['HIV', 'clinical']}),
        )
        assert _query(db, 'SELECT metadata_tags FROM project LIMIT 1')[0][0] == 'HIV; clinical'

        extra_rules = tmp_path / 'add_rules.tsv'
        extra_rules.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\ttiny_ref\t6\tP\tV\tDrugB\n',
            encoding='utf-8',
        )
        add_to_project(db_path=db, rules_tsv=extra_rules, additional_info=False)
        assert _query(db, 'SELECT metadata_tags FROM project LIMIT 1')[0][0] == 'HIV; clinical'

    def test_manage_database_info_displays_tags_only_when_present(self, tmp_path: Path) -> None:
        tagged_db = build_project_db(tmp_path / 'tagged.db', metadata_tags='HIV; clinical')
        untagged_db = build_project_db(tmp_path / 'untagged.db')

        runner = CliRunner()
        res_tagged = runner.invoke(app, ['manage', 'database', str(tagged_db), '--info'])
        assert res_tagged.exit_code == 0, res_tagged.output
        assert 'Tags' in res_tagged.output and 'HIV; clinical' in res_tagged.output

        res_untagged = runner.invoke(app, ['manage', 'database', str(untagged_db), '--info'])
        assert res_untagged.exit_code == 0, res_untagged.output
        assert 'Tags' not in res_untagged.output

    def test_genbank_spliced_circular_mixed_strand_and_invalid_codon_start(self, tmp_path: Path) -> None:
        gb = tmp_path / 'spliced.gb'
        seq = 'a' * 120
        gb.write_text(textwrap.dedent(f"""\
            LOCUS       CIRC_TEST                120 bp    DNA     circular VRL 01-JAN-2026
            DEFINITION  Test circular wrap.
            ACCESSION   CIRC_TEST
            VERSION     CIRC_TEST.1
            FEATURES             Location/Qualifiers
                 CDS             complement(join(11..34,65..100))
                                 /gene="rev_spliced"
                                 /codon_start=1
                 CDS             join(101..115,1..15)
                                 /gene="origin_wrap"
                                 /codon_start=1
            ORIGIN
                    1 {seq[:60]}
                   61 {seq[60:]}
            //
        """), encoding='utf-8')
        by_name = {f.feature_name: f for f in parse_genbank_records(gb)[0].features}

        rev = by_name['rev_spliced']
        assert rev.strand == '-' and rev.segments == ((64, 100), (10, 34))
        rev_rec = FeatureRecord(1, 1, 'rev_spliced', '', rev.start, rev.end, '-', 0, segments=tuple(FeatureSegment(i, s, e) for i, (s, e) in enumerate(rev.segments)))
        assert exon_junction_cds_offsets(rev_rec) == [36]
        assert [rev_rec.cds_to_genomic_position(c) for c in (0, 35, 36, 59)] == [99, 64, 33, 10]
        assert all(rev_rec.genomic_to_cds_position(rev_rec.cds_to_genomic_position(c)) == c for c in range(60))

        circ = by_name['origin_wrap']
        assert circ.strand == '+' and circ.segments == ((100, 115), (0, 15))
        circ_rec = FeatureRecord(2, 1, 'origin_wrap', '', circ.start, circ.end, '+', 0, segments=tuple(FeatureSegment(i, s, e) for i, (s, e) in enumerate(circ.segments)))
        assert exon_junction_cds_offsets(circ_rec) == [15]
        assert [circ_rec.cds_to_genomic_position(c) for c in (0, 14, 15, 29)] == [100, 114, 0, 14]

        # Reject mixed-strand & invalid codon_start
        for fname, feat, match in (
            ('mixed.gb', SeqFeature(CompoundLocation([FeatureLocation(0, 15, strand=1), FeatureLocation(30, 45, strand=-1)]), type='CDS', qualifiers={'gene': ['bad'], 'codon_start': ['1']}), 'mixed-strand'),
            ('bad_cs.gb', SeqFeature(FeatureLocation(0, 30, strand=1), type='CDS', qualifiers={'gene': ['badcs'], 'codon_start': ['4']}), 'codon_start'),
        ):
            rec = SeqRecord(Seq('ATG' * 20), id='m', name='m', description='')
            rec.annotations['molecule_type'] = 'DNA'
            rec.features = [feat]
            p = tmp_path / fname
            with p.open('w', encoding='utf-8') as fh:
                SeqIO.write([rec], fh, 'genbank')
            with pytest.raises(ValueError, match=match):
                parse_genbank_records(p)

    def test_legacy_pii_column_atomic_overwrite_umask_and_drug_consolidation(self, tmp_path: Path, tiny_genbank: Path) -> None:
        # 1. Reject legacy PII column
        leg = tmp_path / 'legacy.db'
        conn = create_schema(leg)
        conn.execute('ALTER TABLE query_reference ADD COLUMN file_name TEXT')
        conn.commit()
        conn.close()
        with pytest.raises(ValueError, match='unexpected legacy columns'):
            open_project_db(leg)

        # 2. Overwrite preserves existing DB on parse failure
        existing = tmp_path / 'existing.db'
        existing.write_bytes(b'ORIGINAL')
        bad_gb = tmp_path / 'broken.gb'
        bad_gb.write_text('not valid genbank')
        r_empty = tmp_path / 'r.tsv'
        r_empty.write_text('feature\treference_identifier\tposition\treference\tmutation\tantiviral\n')
        with pytest.raises(ValueError):
            init_project(db_path=existing, name='Fail', genbank_paths=[bad_gb], rules_tsv=r_empty, overwrite=True, additional_info=False)
        assert existing.read_bytes() == b'ORIGINAL' and list(tmp_path.glob('*.tmp*')) == []

        # 3. Umask respected & os.replace failure cleans temp file
        umask = os.umask(0o022)
        os.umask(umask)
        d_u = tmp_path / 'umask'
        d_u.mkdir()
        db_u = _init_from_tsv(d_u, tiny_genbank, 'feature\treference_identifier\tposition\treference\tmutation\tantiviral\ngag\ttiny_ref\t2\tK\tE\tAciclovir\n')
        assert stat.S_IMODE(db_u.stat().st_mode) == (0o666 & ~umask)
        with patch('respro.cli.init.os.replace', side_effect=OSError('disk full')):
            with pytest.raises(OSError, match='disk full'):
                init_project(db_path=db_u, name='U', genbank_paths=[tiny_genbank], rules_tsv=d_u / 'rules.tsv', overwrite=True, additional_info=False)
        assert list(d_u.glob('*.tmp*')) == []

        # 4. consolidate_drug_names_to_lowercase merges colliding formula rules
        db_c = tmp_path / 'drugs.db'
        cconn = create_schema(db_c)
        try:
            cconn.execute("INSERT INTO project (name, schema_version) VALUES ('p', 15)")
            cconn.execute("INSERT INTO reference (project_id, name, length) VALUES (1, 'r', 30)")
            cconn.execute("INSERT INTO feature (reference_id, name, protein, start, end, strand, nt_sequence) VALUES (1, 'f', 'F', 0, 30, '+', ?)", ('ATG' * 10,))
            cconn.execute("INSERT INTO drug (project_id, name, description) VALUES (1, 'DrugX', ''), (1, 'drugx', 'Antiviral desc')")
            cconn.execute("INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation) VALUES (1, 1, 1, 'M', 'V')")
            cconn.execute("INSERT INTO resistance_formula_rule (drug_id, formula_id, normalized_expression, phenotype) VALUES (1, 'F1', 'A', 'resistant'), (2, 'F2', 'A', 'resistant')")
            cconn.execute("INSERT INTO publication (doi) VALUES ('10.1000/test')")
            cconn.execute('INSERT INTO resistance_formula_rule_publication (formula_rule_id, publication_id) VALUES (2, 1)')
            cconn.execute('INSERT INTO resistance_formula_rule_member (formula_rule_id, rule_id) VALUES (2, 1)')
            cconn.commit()
            consolidate_drug_names_to_lowercase(cconn, 1)
            cconn.commit()
            kept = cconn.execute("SELECT name, description FROM drug WHERE name = 'drugx'").fetchall()
            assert len(kept) == 1 and kept[0]['description'] == 'Antiviral desc'
            assert cconn.execute('SELECT COUNT(*) FROM resistance_formula_rule').fetchone()[0] == 1
            assert cconn.execute('SELECT COUNT(*) FROM resistance_formula_rule_publication WHERE formula_rule_id = 1').fetchone()[0] == 1
            assert cconn.execute('SELECT COUNT(*) FROM resistance_formula_rule_member WHERE formula_rule_id = 1').fetchone()[0] == 1
        finally:
            cconn.close()


class TestDrugKindHeaderProvenance:
    """Header synonym resolution, drug.kind persistence, and conflict fallback."""

    @pytest.mark.parametrize(
        ('header', 'expected_kind'),
        [
            ('drug', 'drug'),
            ('antiviral', 'antiviral'),
            ('antibody', 'antibody'),
            (' antibody ', 'antibody'),
        ],
        ids=['drug', 'antiviral', 'antibody', 'padded-antibody'],
    )
    def test_atomic_and_formula_headers_store_matching_kind_and_sentinel_stays_drug(
        self, tmp_path: Path, tiny_genbank: Path, header: str, expected_kind: str,
    ) -> None:
        rules_text = (
            f'feature\treference_identifier\tposition\treference\tmutation\t{header}\tphenotype\tmember_id\n'
            'gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_a\n'
            'gag\ttiny_ref\t6\tP\tV\t\tunknown\tmut_b\n'
        )
        formula_text = (
            f'group_id\t{header}\texpression\tphenotype\n'
            'group_1\tComboDrug\tmut_a AND mut_b\tresistant\n'
        )
        db = _init_from_tsv(tmp_path, tiny_genbank, rules_text, formula_text=formula_text)
        kinds = {r['name']: r['kind'] for r in _query(db, 'SELECT name, kind FROM drug')}
        assert kinds['druga'] == expected_kind
        assert kinds['combodrug'] == expected_kind
        assert kinds['__formula_component__'] == 'drug'

    @pytest.mark.parametrize(
        ('fieldnames', 'expected_match'),
        [
            (['feature', 'phenotype'], 'missing required drug column'),
            (['feature', 'Antiviral', 'phenotype'], 'missing required drug column'),
            (['feature', 'antiviral', 'drug', 'phenotype'], 'only one drug column is allowed'),
            (['feature', 'antiviral', 'antibody', 'phenotype'], 'only one drug column is allowed'),
            (['feature', 'drug', 'drug', 'phenotype'], 'only one drug column is allowed'),
            (None, 'missing required drug column'),
        ],
        ids=['missing', 'wrong-case', 'antiviral-and-drug', 'antiviral-and-antibody', 'duplicate-drug', 'none'],
    )
    def test_resolve_drug_header_rejects_missing_or_ambiguous_columns(
        self, fieldnames: list[str] | None, expected_match: str,
    ) -> None:
        with pytest.raises(ValueError, match=expected_match):
            _resolve_drug_header(fieldnames)

    def test_invalid_atomic_drug_header_fails_before_db_writes(
        self, tmp_path: Path, tiny_genbank: Path,
    ) -> None:
        base_db = _init_from_tsv(
            tmp_path, tiny_genbank,
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\n'
            'gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\n',
        )
        bad_tsv = tmp_path / 'bad_rules.tsv'
        bad_tsv.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tantibody\tphenotype\n'
            'gag\ttiny_ref\t6\tP\tV\tDrugB\tExtra\tresistant\n',
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='only one drug column is allowed'):
            add_to_project(db_path=base_db, rules_tsv=bad_tsv, additional_info=False)
        assert _query(base_db, 'SELECT COUNT(*) FROM drug')[0][0] == 1
        assert _query(base_db, 'SELECT COUNT(*) FROM resistance_rule')[0][0] == 1

    def test_invalid_formula_drug_header_fails_before_db_writes(
        self, tmp_path: Path, tiny_genbank: Path,
    ) -> None:
        base_db = _init_from_tsv(
            tmp_path, tiny_genbank,
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\n'
            'gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_a\n',
        )
        add_rules = tmp_path / 'add_rules.tsv'
        add_rules.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\n'
            'gag\ttiny_ref\t6\tP\tV\tDrugB\tresistant\tmut_b\n',
            encoding='utf-8',
        )
        bad_formula = tmp_path / 'bad_formula.tsv'
        bad_formula.write_text(
            'group_id\tantiviral\tantibody\texpression\tphenotype\n'
            'g1\tDrugB\tDrugC\tmut_a AND mut_b\tresistant\n',
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='only one drug column is allowed'):
            add_to_project(db_path=base_db, rules_tsv=add_rules, formula_rules_tsv=bad_formula, additional_info=False)
        assert _query(base_db, 'SELECT COUNT(*) FROM resistance_rule')[0][0] == 1
        assert _query(base_db, 'SELECT COUNT(*) FROM resistance_formula_rule')[0][0] == 0

    def test_get_or_create_drug_id_cache_hit_skips_sqlite_queries_until_kind_conflict(
        self, tmp_path: Path, caplog,
    ) -> None:
        conn = create_schema(tmp_path / 'cache_hits.db')
        try:
            conn.execute("INSERT INTO project (name, schema_version, uuid) VALUES ('p', 5, 'u1')")
            conn.commit()
            drug_cache: dict[str, tuple[int, str]] = {}
            first_id = get_or_create_drug_id(conn, 1, 'Nirsevimab', drug_cache, kind='antibody')
            assert drug_cache == {'nirsevimab': (first_id, 'antibody')}

            executed: list[str] = []
            conn.set_trace_callback(executed.append)
            same_id = get_or_create_drug_id(conn, 1, 'NIRSEVIMAB', drug_cache, kind='antibody')
            assert same_id == first_id
            assert executed == []

            with caplog.at_level(logging.WARNING, logger='respro.db.drugs'):
                conflict_id = get_or_create_drug_id(conn, 1, 'nirsevimab', drug_cache, kind='antiviral')
                executed.clear()
                post_fallback_id = get_or_create_drug_id(conn, 1, 'nirsevimab', drug_cache, kind='antibody')
            assert conflict_id == first_id == post_fallback_id
            assert drug_cache['nirsevimab'] == (first_id, 'drug')
            assert executed == []
            assert len(caplog.records) == 1
        finally:
            conn.set_trace_callback(None)
            conn.close()

    def test_cross_header_reuse_falls_back_to_drug_with_single_warning(
        self, tmp_path: Path, tiny_genbank: Path, caplog,
    ) -> None:
        db = _init_from_tsv(
            tmp_path, tiny_genbank,
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\n'
            'gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\n',
        )
        add_tsv = tmp_path / 'add_antibody.tsv'
        add_tsv.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantibody\tphenotype\n'
            'gag\ttiny_ref\t6\tP\tV\tDrugA\tresistant\n'
            'gag\ttiny_ref\t4\tF\tL\tDrugA\tresistant\n'
            'gag\ttiny_ref\t4\tF\tL\tDrugB\tresistant\n',
            encoding='utf-8',
        )

        with caplog.at_level(logging.WARNING, logger='respro.db.drugs'):
            add_to_project(db_path=db, rules_tsv=add_tsv, additional_info=False)

        kinds = {r['name']: r['kind'] for r in _query(db, 'SELECT name, kind FROM drug')}
        assert kinds == {'druga': 'drug', 'drugb': 'antibody'}
        warnings = [r.message for r in caplog.records if 'druga' in r.message.lower() and 'kind' in r.message.lower()]
        assert len(warnings) == 1

    def test_consolidate_drug_names_conflicting_kinds_falls_back_to_drug_with_warning(
        self, tmp_path: Path, caplog,
    ) -> None:
        db = tmp_path / 'consolidate_kinds.db'
        conn = create_schema(db)
        try:
            conn.execute("INSERT INTO project (name, schema_version, uuid) VALUES ('p', 5, 'u1')")
            conn.execute(
                "INSERT INTO drug (project_id, name, kind) VALUES "
                "(1, 'DrugX', 'antiviral'), (1, 'drugx', 'antibody'), "
                "(1, 'DrugY', 'antibody'), (1, 'drugy', 'antibody')"
            )
            conn.commit()
            with caplog.at_level(logging.WARNING, logger='respro.db.drugs'):
                consolidate_drug_names_to_lowercase(conn, 1)
            conn.commit()
            kinds = {r['name']: r['kind'] for r in conn.execute('SELECT name, kind FROM drug').fetchall()}
        finally:
            conn.close()

        assert kinds == {'drugx': 'drug', 'drugy': 'antibody'}
        warnings = [r.message for r in caplog.records if 'kind' in r.message.lower()]
        assert len(warnings) == 1 and 'drugx' in warnings[0]
