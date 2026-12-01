"""Tests for standalone results database schema, persistence, and JSON validation."""

from __future__ import annotations

import json
import sqlite3
import textwrap
import uuid
from pathlib import Path

import pytest
from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqFeature import CompoundLocation, FeatureLocation, SeqFeature
from Bio.SeqRecord import SeqRecord

from respro.cli.init import init_project
from respro.config.cli_settings import CLI_CONFIG
from respro.db.features import load_features_for_reference
from respro.db.models import (
    AnnotatedVariant,
    CodonState,
    CoverageGap,
    FormulaRuleHit,
    ProfilingResult,
    ResistanceRule,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
    VariantCall,
)
from respro.db.results import (
    delete_run,
    list_runs,
    load_classifications,
    load_coverage_gaps,
    load_formula_rule_hits,
    load_run,
    load_run_from_json,
    project_fingerprint,
    reconstruct_annotations,
    reconstruct_formula_rule_hits,
    save_classification,
    save_run,
)
from respro.db.rules_queries import load_rules
from respro.db.schema import create_schema, init_results_db, open_project_db
from respro.report.non_html_exports import export_results
from tests.conftest import make_profiling_result

# ── Shared fixtures & builders ────────────────────────────────────────────────

def _create_minimal_project(db_path: Path, name: str = 'Test Project', ref: str = 'ref1') -> sqlite3.Connection:
    conn = create_schema(db_path)
    conn.execute('INSERT INTO project (name, schema_version, uuid) VALUES (?, ?, ?)', (name, 1, str(uuid.uuid4())))
    conn.execute('INSERT INTO reference (project_id, name, length) VALUES (?, ?, ?)', (1, ref, 100))
    conn.execute('INSERT INTO feature (reference_id, name, start, end, strand) VALUES (?, ?, ?, ?, ?)', (1, 'gag', 0, 90, '+'))
    conn.execute('INSERT INTO drug (project_id, name) VALUES (?, ?)', (1, 'drugx'))
    conn.execute('INSERT INTO resistance_rule (feature_id, drug_id, position, mutation) VALUES (?, ?, ?, ?)', (1, 1, 1, 'E'))
    conn.commit()
    return conn


@pytest.fixture()
def project_conn(tmp_path: Path):
    conn = _create_minimal_project(tmp_path / 'project.db')
    yield conn
    conn.close()


@pytest.fixture()
def results_conn(tmp_path: Path):
    conn = init_results_db(tmp_path / 'results.db')
    yield conn
    conn.close()


def _make_result(
    *,
    annotated: bool = True,
    with_combo_hit: bool = False,
    frechet_kwargs: dict | None = None,
    coverage_gaps: list[CoverageGap] | None = None,
    is_fasta_mode: bool = False,
) -> ProfilingResult:
    v = VariantCall(chrom='ref1', pos=3, ref='A', alt='G', allele_freq=0.9, depth=100)
    rule = ResistanceRule(
        id=1, feature_name='gag', feature_id=1, drug_name='drugx', drug_id=1,
        reference_identifier='', position=1, reference='K', mutation='E', phenotype='resistant',
    )
    ann = AnnotatedVariant(
        variant=v, feature_name='gag', codon_pos=1, ref_codon='AAA', alt_codon='GAA',
        ref_aa='K', alt_aa='E', consequence='missense', af_bin='high',
        rule_matches=[rule] if annotated else [],
    )
    formula_hits: list[FormulaRuleHit] = []
    if with_combo_hit:
        rs = ResistanceRuleSet(id=1, drug_name='drugx', drug_id=1, phenotype='resistant', group_name='combo_1')
        rs.members = [
            ResistanceRuleSetMember(
                id=1, rule_set_id=1, feature_name='gag', feature_id=1,
                reference_identifier='ref1', position=1, reference='K', mutation='E', external_id='R1',
            ),
            ResistanceRuleSetMember(
                id=2, rule_set_id=1, feature_name='gag', feature_id=1,
                reference_identifier='ref1', position=5, reference='A', mutation='V',
            ),
        ]
        formula_hits = [FormulaRuleHit(rule_set=rs, matched_variants=[ann], **(frechet_kwargs or {}))]

    res = make_profiling_result(
        project_name='Test Project', reference_name='ref1', sample_name='sample01', vcf_name='sample.vcf',
        total_variants=1, variants_in_cds=1, resistance_hits=1 if annotated else 0,
        annotations=[ann], formula_hits=formula_hits, coverage_gaps=coverage_gaps or [],
    )
    res.is_fasta_mode = is_fasta_mode
    return res


def _init_split_project(
    tmp_path: Path, *, feature_name: str, strand: str, segments: list[tuple[int, int]],
    reference_aa: str, mutation_aa: str,
) -> Path:
    gb_path = tmp_path / f'{feature_name}.gb'
    record = SeqRecord(Seq('GCT' * 120), id='tiny_ref', name='tiny_ref', description='')
    record.annotations['molecule_type'] = 'DNA'
    record.annotations['accessions'] = ['tiny_ref']
    record.features = [
        SeqFeature(
            CompoundLocation([FeatureLocation(s, e, strand=1 if strand == '+' else -1) for s, e in segments]),
            type='CDS',
            qualifiers={'gene': [feature_name], 'product': ['DNA polymerase'], 'codon_start': ['1']},
        )
    ]
    with open(gb_path, 'w') as handle:
        SeqIO.write([record], handle, 'genbank')

    rules_tsv = tmp_path / f'{feature_name}.tsv'
    rules_tsv.write_text(textwrap.dedent(f'''\
        feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype
        {feature_name}\ttiny_ref\t2\t{reference_aa}\t{mutation_aa}\tDrugA\tresistant
    '''), encoding='utf-8')
    db_path = tmp_path / f'{feature_name}.db'
    init_project(db_path=db_path, name='split-test', genbank_paths=[gb_path], rules_tsv=rules_tsv, additional_info=False)
    return db_path


_BASE_RUN_JSON = {
    'sample_name': 's', 'created_at': '2026-01-01T00:00:00', 'project_name': 'p',
    'reference_name': 'r', 'resistance_hits': 0, 'total_variants': 1, 'variants_in_cds': 1, 'vcf_path': 's.vcf',
}


def _results_json_payload(**overrides: object) -> dict:
    payload: dict = {
        'format_version': 1,
        'run': _BASE_RUN_JSON,
        'variant_result': [],
        'coverage_gap': [],
        'formula_rule_hit': [],
        'sample_classification': [],
    }
    payload.update(overrides)
    return payload


# ── Schema boundary tests ─────────────────────────────────────────────────────

class TestSchemaBoundaries:
    def test_project_schema_excludes_results_tables_and_rejects_broken_schema(self, tmp_path: Path) -> None:
        conn = create_schema(tmp_path / 'project.db')
        tables = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        conn.close()
        assert {'sample', 'run', 'variant_result'}.isdisjoint(tables)

        broken = tmp_path / 'broken_project.db'
        bconn = sqlite3.connect(str(broken))
        bconn.execute('CREATE TABLE project (id INTEGER PRIMARY KEY, name TEXT)')
        bconn.commit()
        bconn.close()
        with pytest.raises(ValueError, match='(?s)schema mismatch.*missing tables'):
            open_project_db(broken)

    def test_results_db_init_reopen_and_reject_incompatible(self, tmp_path: Path) -> None:
        db_path = tmp_path / 'results.db'
        conn = init_results_db(db_path)
        tables = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        conn.close()
        assert {'results_meta', 'run', 'variant_result', 'coverage_gap', 'formula_rule_hit'} <= tables

        reopened = init_results_db(db_path)
        meta = reopened.execute("SELECT value FROM results_meta WHERE key = 'results_schema_version'").fetchone()
        reopened.close()
        assert meta is not None and meta['value'] == '1'

        broken = tmp_path / 'broken_results.db'
        bconn = sqlite3.connect(str(broken))
        bconn.execute('CREATE TABLE run (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        bconn.execute('CREATE TABLE variant_result (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        bconn.commit()
        bconn.close()
        with pytest.raises(ValueError, match='(?s)schema mismatch.*results_meta'):
            init_results_db(broken)


# ── Run, variant, formula hit, coverage gap & provenance persistence ─────────

class TestResultsPersistence:
    def test_save_list_load_and_reconstruct_basic_run(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        run_id_1 = save_run(results_conn, tmp_path / 'project.db', project_conn, _make_result())
        run_id_2 = save_run(results_conn, tmp_path / 'project.db', project_conn, _make_result(annotated=False))
        assert (run_id_1, run_id_2) == (1, 2)
        assert [r['id'] for r in list_runs(results_conn)] == [1, 2]

        run_dict, variant_rows = load_run(results_conn, 1)
        assert run_dict['project_name'] == 'Test Project'
        assert run_dict['reference_name'] == 'ref1'
        assert run_dict['sample_name'] == 'sample01'
        assert run_dict['resistance_hits'] == 1
        assert run_dict['project_fingerprint'] != ''
        assert len(variant_rows) == 1
        assert variant_rows[0]['rule_match'] == 1
        assert json.loads(variant_rows[0]['drug_hits'])[0]['drug'] == 'drugx'

        anns = reconstruct_annotations(variant_rows)
        assert len(anns) == 1
        assert anns[0].feature_name == 'gag' and anns[0].ref_aa == 'K'
        assert anns[0].is_resistance_hit and anns[0].rule_matches[0].drug_name == 'drugx'
        assert anns[0].combined_states == []

        with pytest.raises(ValueError, match='No run found with id 999'):
            load_run(results_conn, 999)

    @pytest.mark.parametrize('is_fasta,expected_flag', [(False, 0), (True, 1)])
    def test_is_fasta_mode_persisted(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection,
        tmp_path: Path, is_fasta: bool, expected_flag: int,
    ) -> None:
        run_id = save_run(results_conn, tmp_path / 'project.db', project_conn, _make_result(is_fasta_mode=is_fasta))
        run_dict, _ = load_run(results_conn, run_id)
        assert run_dict['is_fasta_mode'] == expected_flag

    def test_combined_states_rule_effects_and_freq_method_round_trip(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        assert CLI_CONFIG.codon.min_read_mapping_quality == 20
        assert AnnotatedVariant(variant=VariantCall(chrom='c', pos=0, ref='A', alt='T', allele_freq=0.9)).freq_method == 'observed'

        result = _make_result()
        ann0 = result.annotations[0]
        ann0.combined_states = [
            CodonState(alt_codon='ATT', alt_aa='I', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1)),
            CodonState(alt_codon='ATG', alt_aa='M', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0,)),
        ]
        ann0.is_combined_codon_event = True
        ann0.combined_member_count = 2
        ann0.rule_effect_aa_freq = {10: 0.5, 20: 0.3}
        ann0.rule_effect_alt = {10: 'I', 20: 'M'}
        ann0.freq_method = 'estimated'

        save_run(results_conn, tmp_path / 'project.db', project_conn, result)
        _, variant_rows = load_run(results_conn, 1)
        restored = reconstruct_annotations(variant_rows)[0]
        assert restored.is_combined_codon_event is True
        assert restored.combined_member_count == 2
        assert [(s.alt_codon, s.alt_aa, s.lower, s.accepted, s.member_indices) for s in restored.combined_states] == [
            ('ATT', 'I', 0.5, True, (0, 1)),
            ('ATG', 'M', 0.5, True, (0,)),
        ]
        assert restored.rule_effect_aa_freq == {10: 0.5, 20: 0.3}
        assert restored.rule_effect_alt == {10: 'I', 20: 'M'}
        assert restored.freq_method == 'estimated'

    def test_formula_rule_hits_and_frechet_round_trip_and_legacy_fallback(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        result = _make_result(
            with_combo_hit=True,
            frechet_kwargs={'matched_member_ids': ['R1'], 'frechet_lower': 0.8, 'forced_fraction': 0.889, 'member_count': 2},
        )
        run_id = save_run(results_conn, tmp_path / 'project.db', project_conn, result)
        _, variant_rows = load_run(results_conn, run_id)
        anns = reconstruct_annotations(variant_rows)
        restored = reconstruct_formula_rule_hits(load_formula_rule_hits(results_conn, run_id), anns)
        assert len(restored) == 1
        assert restored[0].rule_set.group_name == 'combo_1'
        assert restored[0].rule_set.drug_name == 'drugx'
        assert len(restored[0].rule_set.members) == 2
        assert restored[0].matched_variants[0].feature_name == 'gag'
        assert restored[0].frechet_lower == 0.8
        assert restored[0].forced_fraction == pytest.approx(0.889)
        assert restored[0].member_count == 2

        # Legacy hit_json without Fréchet keys falls back to 0.0 / 0.0 / 1
        stored = json.loads(results_conn.execute('SELECT hit_json FROM formula_rule_hit WHERE run_id = ?', (run_id,)).fetchone()[0])
        for k in ('frechet_lower', 'forced_fraction', 'member_count'):
            stored.pop(k, None)
        results_conn.execute('UPDATE formula_rule_hit SET hit_json = ? WHERE run_id = ?', (json.dumps(stored), run_id))
        results_conn.commit()
        legacy = reconstruct_formula_rule_hits(load_formula_rule_hits(results_conn, run_id), anns)
        assert (legacy[0].frechet_lower, legacy[0].forced_fraction, legacy[0].member_count) == (0.0, 0.0, 1)

    def test_coverage_gaps_save_and_load(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        gaps_in = [
            CoverageGap(feature_name='gag', codon_start=3, codon_end=3),
            CoverageGap(feature_name='gag', codon_start=5, codon_end=5),
            CoverageGap(feature_name='pol', codon_start=0, codon_end=0),
        ]
        r1 = save_run(results_conn, tmp_path / 'project.db', project_conn, _make_result(coverage_gaps=gaps_in))
        loaded = load_coverage_gaps(results_conn, r1)
        assert len(loaded) == 3 and CoverageGap('gag', 3, 3) in loaded and CoverageGap('pol', 0, 0) in loaded

        r2 = save_run(results_conn, tmp_path / 'project.db', project_conn, _make_result())
        assert load_coverage_gaps(results_conn, r2) == []

    def test_project_fingerprint_deterministic_and_distinct(self, project_conn: sqlite3.Connection, tmp_path: Path) -> None:
        fp1 = project_fingerprint(project_conn)
        assert fp1 == project_fingerprint(project_conn) and len(fp1) == 36

        other = _create_minimal_project(tmp_path / 'other.db', name='Other', ref='ref_b')
        try:
            assert project_fingerprint(other) != fp1
        finally:
            other.close()

    def test_delete_run_cascades_and_validates_id(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        run_id = save_run(
            results_conn, tmp_path / 'project.db', project_conn,
            _make_result(with_combo_hit=True, coverage_gaps=[CoverageGap('gag', 1, 3)]),
        )
        save_classification(results_conn, run_id, drug='DrugA', phenotype='resistant', note='n1')

        with pytest.raises(ValueError, match='numeric'):
            delete_run(results_conn, '%')
        with pytest.raises(ValueError, match='No run found'):
            delete_run(results_conn, '999')

        deleted = delete_run(results_conn, str(run_id))
        assert int(deleted['id']) == run_id and deleted['sample_name'] == 'sample01'
        for table, col in (
            ('run', 'id'), ('variant_result', 'run_id'), ('coverage_gap', 'run_id'),
            ('formula_rule_hit', 'run_id'), ('sample_classification', 'run_id'),
        ):
            assert results_conn.execute(f'SELECT COUNT(*) FROM {table} WHERE {col} = ?', (run_id,)).fetchone()[0] == 0

    def test_classifications_support_multiple_drugs_and_case_insensitive_upsert(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        run_id = save_run(
            results_conn, tmp_path / 'project.db', project_conn,
            ProfilingResult(project_name='p', sample_name='s', vcf_name='s.vcf'),
        )
        save_classification(results_conn, run_id, drug='Acyclovir', phenotype='resistant', note='n1')
        save_classification(results_conn, run_id, drug='Foscarnet', phenotype='sensitive', note='n2')
        save_classification(results_conn, run_id, drug='acyclovir', phenotype='intermediate', note='n3')
        by_drug = {r['drug'].lower(): r['phenotype'] for r in load_classifications(results_conn, run_id)}
        assert by_drug == {'acyclovir': 'intermediate', 'foscarnet': 'sensitive'}

    def test_split_feature_run_roundtrip_reconstructs_and_exports_report(self, tmp_path: Path) -> None:
        project_db = _init_split_project(
            tmp_path, feature_name='split_pol', strand='+', segments=[(0, 18), (60, 78)],
            reference_aa='A', mutation_aa='V',
        )
        rconn = init_results_db(tmp_path / 'results.db')
        pconn = open_project_db(project_db)
        try:
            ref_row = pconn.execute('SELECT id, organism, length FROM reference WHERE name = ?', ('tiny_ref',)).fetchone()
            assert ref_row is not None
            rules = load_rules(pconn, int(ref_row['id']))
            ann = AnnotatedVariant(
                variant=VariantCall(chrom='tiny_ref', pos=4, ref='C', alt='T', allele_freq=0.95, depth=250),
                feature_name='split_pol', codon_pos=1, ref_codon='GCT', alt_codon='GTT',
                ref_aa='A', alt_aa='V', consequence='missense', af_bin='high', rule_matches=rules,
            )
            run_id = save_run(
                rconn, project_db.resolve(), pconn,
                make_profiling_result(
                    project_name='split-test', organism=ref_row['organism'] or '',
                    reference_name='tiny_ref', reference_length_nt=int(ref_row['length'] or 0),
                    sample_name='split-sample', vcf_name='split.vcf',
                    total_variants=1, variants_in_cds=1, resistance_hits=1, annotations=[ann],
                ),
            )
            run_dict, variant_rows = load_run(rconn, run_id)
            annotations = reconstruct_annotations(variant_rows)
            features = load_features_for_reference(pconn, int(ref_row['id']))
            outputs = export_results(
                make_profiling_result(
                    project_name=run_dict['project_name'], organism=ref_row['organism'] or '',
                    reference_name=run_dict['reference_name'], reference_length_nt=int(ref_row['length'] or 0),
                    sample_name=run_dict.get('sample_name', ''), vcf_name=run_dict['vcf_path'],
                    run_timestamp=run_dict.get('created_at', ''),
                    total_variants=run_dict.get('total_variants', 0),
                    variants_in_cds=run_dict.get('variants_in_cds', 0),
                    resistance_hits=run_dict.get('resistance_hits', 0),
                    annotations=annotations,
                ),
                tmp_path / 'roundtrip_report',
                output_html_path=tmp_path / 'roundtrip_report.report.html',
                features=features,
                rule_feature_names={r.feature_name for r in rules},
                project_conn=pconn,
                rules=rules,
            )
            assert annotations[0].feature_name == 'split_pol'
            assert annotations[0].rule_matches[0].drug_name == 'druga'
            assert [(s.segment_index, s.start, s.end) for s in features[0].segments] == [(0, 0, 18), (1, 60, 78)]
            assert 'split_pol' in outputs['html'].read_text(encoding='utf-8')
        finally:
            pconn.close()
            rconn.close()


# ── JSON upload boundary validation & reconstruction edge cases ───────────────

class TestResultsJsonValidation:
    @pytest.mark.parametrize(
        'overrides,match',
        [
            ({'variant_result': [{'chrom': 'c', 'pos': 'not-int', 'ref': 'A', 'alt': 'G', 'drug_hits': '[]'}]}, 'pos'),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'drug_hits': '{bad'}]}, 'drug_hits'),
            ({'run': {**_BASE_RUN_JSON, 'vcf_path': None}}, None),
            ({'references': [{'reference_name': 'r', 'profiled_feature_names': 123}]}, None),
            ({'references': [{'reference_name': ['bad'], 'profiled_feature_names': ['f']}]}, None),
            ({'references': [{'reference_name': 'r', 'query_name': ['bad']}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'drug_hits': json.dumps([{'rule_id': 1, 'drug': 'D', 'publications': 'bad'}])}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'single_exchange_aa_freq': {}, 'drug_hits': '[]'}]}, None),
            ({'formula_rule_hit': [{'hit_json': json.dumps({'members': 'bad'})}]}, None),
            ({'formula_rule_hit': [{'hit_json': json.dumps({'matched_variants': 123})}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'reference_name': ['bad'], 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'haplotype_links': '[{}]', 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'haplotype_links': '[[Infinity, 1, 0.5]]', 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'haplotype_links': '[[1, 2, NaN]]', 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'haplotype_links': '[[true, false, true]]', 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'haplotype_links': '["123"]', 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'combined_states': json.dumps([{'alt_codon': ['bad'], 'alt_aa': {'bad': 1}, 'lower': 0.5, 'upper': 0.6, 'forced_fraction': 0.5, 'accepted': True, 'member_indices': [0]}]), 'drug_hits': '[]'}]}, None),
            ({'variant_result': [{'chrom': 'c', 'pos': 1, 'ref': 'A', 'alt': 'G', 'combined_states': json.dumps([{'alt_codon': 'GAA', 'alt_aa': 'E', 'lower': 'NaN', 'upper': 0.6, 'forced_fraction': 0.5, 'accepted': True, 'member_indices': [0]}]), 'drug_hits': '[]'}]}, None),
        ],
    )
    def test_malformed_json_rejected(self, tmp_path: Path, overrides: dict, match: str | None) -> None:
        p = tmp_path / 'bad.results.json'
        p.write_text(json.dumps(_results_json_payload(**overrides)), encoding='utf-8')
        with pytest.raises(ValueError, match=match):
            load_run_from_json(p)

    def test_string_pos_coercion_and_unset_single_exchange_freq(self, tmp_path: Path) -> None:
        p = tmp_path / 'str_pos.results.json'
        p.write_text(json.dumps(_results_json_payload(
            variant_result=[{'chrom': 'c', 'pos': '12', 'ref': 'A', 'alt': 'G', 'drug_hits': '[]'}],
        )), encoding='utf-8')
        _, loaded_variants, _, _, _ = load_run_from_json(p)
        assert loaded_variants[0]['pos'] == 12 and isinstance(loaded_variants[0]['pos'], int)

        anns = reconstruct_annotations([
            {'chrom': 'c', 'pos': 3, 'ref': 'A', 'alt': 'G', 'allele_freq': 0.5, 'single_exchange_aa_freq': None,
             'drug_hits': json.dumps([{'rule_id': 1, 'drug': 'D', 'source': 'CuratedDB'}])},
            {'chrom': 'c', 'pos': 6, 'ref': 'G', 'alt': 'A', 'allele_freq': 0.5, 'single_exchange_aa_freq': 0.0, 'drug_hits': '[]'},
        ])
        assert anns[0].single_exchange_aa_freq == pytest.approx(0.5)
        assert anns[0].rule_matches[0].source == 'CuratedDB'
        assert anns[1].single_exchange_aa_freq == 0.0
