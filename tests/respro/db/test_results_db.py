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
from respro.cli.profile_helpers import reconstruct_reference_groups
from respro.config.cli_settings import CLI_CONFIG, CliConfig, CliTimeoutConfig
from respro.db.features import load_features_for_reference
from respro.db.models import (
    AnnotatedVariant,
    CodonState,
    CoverageGap,
    FormulaRuleHit,
    ProfilingResult,
    Publication,
    ReferenceGroup,
    ResistanceRule,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
    VariantCall,
)
from respro.db.results import (
    RESULTS_JSON_FORMAT_VERSION,
    build_run_provenance,
    compute_file_sha256,
    delete_run,
    list_runs,
    load_classifications,
    load_coverage_gaps,
    load_formula_rule_hits,
    load_run,
    load_run_from_json,
    load_run_reference_groups,
    project_content_hash,
    project_fingerprint,
    reconstruct_annotations,
    reconstruct_formula_rule_hits,
    reconstruct_unconfirmed_formula_hits,
    replace_run_results,
    save_classification,
    save_run,
)
from respro.db.rules_queries import load_rules
from respro.db.schema import (
    RESULTS_SCHEMA_VERSION,
    create_schema,
    init_results_db,
    open_project_db,
    open_results_db,
)
from respro.report.non_html_exports import export_results, write_json
from respro.report.row_helpers import nt_change_user
from tests.conftest import make_profiling_result
from tests.helpers.models import (
    make_annotation,
    make_feature,
    make_match,
    make_rule,
    make_variant,
)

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
        'format_version': 2,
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
        assert {'results_meta', 'run', 'variant_result', 'coverage_gap', 'formula_rule_hit', 'run_reference_group'} <= tables
        assert 'profiled_feature' not in tables

        reopened = init_results_db(db_path)
        meta = reopened.execute("SELECT value FROM results_meta WHERE key = 'results_schema_version'").fetchone()
        reopened.close()
        assert RESULTS_SCHEMA_VERSION == 2
        assert meta is not None and meta['value'] == '2'

        broken = tmp_path / 'broken_results.db'
        bconn = sqlite3.connect(str(broken))
        bconn.execute('CREATE TABLE run (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        bconn.execute('CREATE TABLE variant_result (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        bconn.commit()
        bconn.close()
        with pytest.raises(ValueError, match='(?s)schema mismatch.*results_meta'):
            init_results_db(broken)

    @pytest.mark.parametrize(
        ('meta_value', 'expected_match'),
        [
            (None, 'missing results_schema_version'),
            ('', 'missing results_schema_version'),
            ('abc', 'malformed results_schema_version'),
            ('2.0', 'malformed results_schema_version'),
            ('1', 'older than supported version 2'),
            ('0', 'older than supported version 2'),
            ('3', 'newer than supported version 2'),
            ('99', 'newer than supported version 2'),
        ],
        ids=['missing_row', 'empty', 'non_numeric', 'float_str', 'v1_older', 'v0_older', 'v3_newer', 'v99_newer'],
    )
    @pytest.mark.parametrize('opener', [open_results_db, init_results_db], ids=['open', 'init'])
    def test_results_db_strict_version_check_runs_before_column_check(
        self, tmp_path: Path, meta_value: str | None, expected_match: str, opener,
    ) -> None:
        # Intentionally omit all other tables so we prove version validation runs BEFORE _validate_schema.
        db_path = tmp_path / 'versioned.db'
        conn = sqlite3.connect(str(db_path))
        conn.execute('CREATE TABLE results_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        if meta_value is not None:
            conn.execute(
                'INSERT INTO results_meta (key, value) VALUES (?, ?)',
                ('results_schema_version', meta_value),
            )
        conn.commit()
        conn.close()

        with pytest.raises(ValueError, match=expected_match):
            opener(db_path)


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
            ('run_reference_group', 'run_id'),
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
            ({'provenance': 'not-an-object'}, None),
            ({'provenance': {'respro_version': 123}}, None),
            ({'provenance': {'inputs': ['bad']}}, None),
            ({'provenance': {'inputs': {'vcf': {'filename': 123, 'sha256': 'abc'}}}}, None),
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

    def test_load_run_from_json_rejects_omitted_format_version(self, tmp_path: Path) -> None:
        payload = _results_json_payload()
        payload.pop('format_version', None)
        path = tmp_path / 'omitted.results.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        with pytest.raises(ValueError, match="missing 'format_version'"):
            load_run_from_json(path)

    @pytest.mark.parametrize(
        ('version_override', 'expected_match'),
        [
            (None, "missing 'format_version'"),
            (True, "malformed 'format_version'"),
            (False, "malformed 'format_version'"),
            ('2', "malformed 'format_version'"),
            (2.0, "malformed 'format_version'"),
            (1, 'older than supported version 2'),
            (0, 'older than supported version 2'),
            (3, 'newer than supported version 2'),
            (99, 'newer than supported version 2'),
        ],
        ids=['null', 'bool_true', 'bool_false', 'str_2', 'float_2', 'v1_older', 'v0_older', 'v3_newer', 'v99_newer'],
    )
    def test_load_run_from_json_enforces_strict_format_version(
        self, tmp_path: Path, version_override: object, expected_match: str,
    ) -> None:
        payload = _results_json_payload()
        payload['format_version'] = version_override
        path = tmp_path / 'ver.results.json'
        path.write_text(json.dumps(payload), encoding='utf-8')

        with pytest.raises(ValueError, match=expected_match):
            load_run_from_json(path)


class TestLosslessAnnotationAndRuleRoundTrip:
    """Lossless DB and JSON round-trip for user coords, single/formula metadata, and contig disambiguation."""

    def test_user_coords_rule_position_comment_and_formula_contig_round_trip(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        # Two contigs share identical feature, codon_pos, ref_aa, alt_aa, and allele_freq
        # so formula matched_variants must disambiguate by chrom.
        v_a = make_variant(
            chrom='contig_a', allele_freq=0.85, depth=120,
            user_chrom='user_chrA', user_pos=103, user_ref='A', user_alt='G',
            source='vcf_derived', haplotype_links=((1, 0, 0.85),),
        )
        v_b = make_variant(
            chrom='contig_b', allele_freq=0.85, depth=95,
            user_chrom='user_chrB', user_pos=203, user_ref='T', user_alt='C',
            source='reference_derived', haplotype_links=((2, 1, 0.85),),
        )
        rule = make_rule(
            id=42, drug_name='drugx', external_id='EXT-42', reference_identifier='REF_ID_1',
            position=17, source='CuratedSource', comment='Single rule clinical note',
        )
        ann_a = make_annotation(v_a, codon_pos=17, af_bin='high', rule_matches=[rule])
        ann_b = make_annotation(v_b, codon_pos=17, af_bin='high')
        rs = ResistanceRuleSet(
            id=7, drug_name='drugx', drug_id=1, phenotype='resistant',
            group_name='combo_b', logic_expression='M1', source='FormulaSource',
            comment='Formula clinical note',
            members=[
                ResistanceRuleSetMember(
                    id=1, rule_set_id=7, feature_name='gag', feature_id=1,
                    reference_identifier='REF_ID_B', position=17, reference='K', mutation='E',
                    external_id='M1',
                ),
            ],
        )
        fhit = FormulaRuleHit(
            rule_set=rs, matched_variants=[ann_b], matched_member_ids=['M1'],
            frechet_lower=0.85, forced_fraction=1.0, member_count=1,
        )
        result = make_profiling_result(
            project_name='Test Project', reference_name='ref1', sample_name='s1', vcf_name='s1.vcf',
            total_variants=2, variants_in_cds=2, resistance_hits=1,
            annotations=[ann_a, ann_b], formula_hits=[fhit],
        )

        # DB round-trip
        run_id = save_run(results_conn, tmp_path / 'project.db', project_conn, result)
        _, db_vrows = load_run(results_conn, run_id)
        db_anns = reconstruct_annotations(db_vrows)
        db_fhits = reconstruct_formula_rule_hits(load_formula_rule_hits(results_conn, run_id), db_anns)

        # JSON round-trip
        json_path = write_json(result, tmp_path / 'out.results.json', project_conn=project_conn, project_db_path=tmp_path / 'project.db')
        raw_payload = json.loads(json_path.read_text(encoding='utf-8'))
        assert raw_payload['format_version'] == 2
        _, json_vrows, _, json_frows, _ = load_run_from_json(json_path)
        json_anns = reconstruct_annotations(json_vrows)
        json_fhits = reconstruct_formula_rule_hits(json_frows, json_anns)

        for anns, fhits in ((db_anns, db_fhits), (json_anns, json_fhits)):
            assert len(anns) == 2
            assert anns[0].user_ref_coords == ('user_chrA', 103, 'A', 'G')
            assert nt_change_user(anns[0]) == 'A104G'
            assert anns[1].user_ref_coords == ('user_chrB', 203, 'T', 'C')
            assert nt_change_user(anns[1]) == 'T204C'
            assert anns[0].variant.source == 'vcf_derived'
            assert anns[1].variant.source == 'reference_derived'
            assert anns[0].variant.haplotype_links == ((1, 0, 0.85),)
            assert anns[1].variant.haplotype_links == ((2, 1, 0.85),)

            restored_rule = anns[0].rule_matches[0]
            assert restored_rule.id == 42
            assert restored_rule.external_id == 'EXT-42'
            assert restored_rule.reference_identifier == 'REF_ID_1'
            assert restored_rule.position == 17
            assert restored_rule.source == 'CuratedSource'
            assert restored_rule.comment == 'Single rule clinical note'

            assert len(fhits) == 1
            assert fhits[0].rule_set.comment == 'Formula clinical note'
            assert fhits[0].rule_set.members[0].reference_identifier == 'REF_ID_B'
            assert fhits[0].matched_variants[0] is anns[1]
            assert fhits[0].matched_variants[0].variant.chrom == 'contig_b'


class TestUnifiedReferenceGroupRoundTrip:
    """Unified run_reference_group persistence and JSON/DB reconstruction parity."""

    @pytest.mark.parametrize('is_fasta_mode', [False, True], ids=['vcf_mode', 'fasta_mode'])
    def test_two_query_contigs_same_reference_zero_variant_and_empty_features(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection,
        tmp_path: Path, is_fasta_mode: bool,
    ) -> None:
        feat_gag = make_feature(end=90, nt_sequence='')
        match_gag = make_match(feat_gag, query_end=90, cigar='90M')
        rg_1 = ReferenceGroup(
            reference_name='ref1', reference_id=1, organism='', reference_length_nt=100,
            query_name='contig_1', query_sequence='', feature_matches=[match_gag],
        )
        # Second contig maps to the SAME internal reference, has zero variants, and an explicitly empty feature list.
        rg_2 = ReferenceGroup(
            reference_name='ref1', reference_id=1, organism='', reference_length_nt=100,
            query_name='contig_2', query_sequence='', feature_matches=[],
        )
        ann = make_annotation(make_variant(chrom='contig_1', allele_freq=0.9, depth=50), af_bin='high')
        result = ProfilingResult(
            project_name='Test Project', sample_name='s1', vcf_name='s1.vcf',
            total_variants=1, variants_in_cds=1, resistance_hits=0,
            is_fasta_mode=is_fasta_mode, annotations=[ann], references=[rg_1, rg_2],
        )

        # Persist to DB and JSON
        run_id = save_run(results_conn, tmp_path / 'project.db', project_conn, result)
        db_run, db_vrows = load_run(results_conn, run_id)
        db_ref_groups = load_run_reference_groups(results_conn, run_id)

        json_path = write_json(result, tmp_path / f'run_{is_fasta_mode}.results.json', project_conn=project_conn, project_db_path=tmp_path / 'project.db')
        json_run, json_vrows, _, _, _ = load_run_from_json(json_path)
        json_ref_groups = json_run['references']

        # Both DB and JSON load into the same unified reference-group contract.
        assert db_ref_groups == [
            {'reference_name': 'ref1', 'query_name': 'contig_1', 'profiled_feature_names': ['gag']},
            {'reference_name': 'ref1', 'query_name': 'contig_2', 'profiled_feature_names': []},
        ]
        assert [
            {
                'reference_name': g['reference_name'],
                'query_name': g['query_name'],
                'profiled_feature_names': g['profiled_feature_names'],
            }
            for g in json_ref_groups
        ] == db_ref_groups

        for run_dict, vrows, groups in (
            (db_run, db_vrows, db_ref_groups),
            (json_run, json_vrows, json_ref_groups),
        ):
            restored, _, _, _, _ = reconstruct_reference_groups(project_conn, run_dict, vrows, groups)
            assert [(rg.reference_name, rg.query_name) for rg in restored] == [
                ('ref1', 'contig_1'),
                ('ref1', 'contig_2'),
            ]
            assert [m.feature.name for m in restored[0].feature_matches] == ['gag']
            assert restored[1].feature_matches == []


class TestRunProvenanceAndPathFreeJson:
    """Compact deterministic provenance, content hashing, and path-free JSON export."""

    def test_project_content_hash_excludes_cache_and_timestamps_and_detects_rule_changes(
        self, project_conn: sqlite3.Connection,
    ) -> None:
        h0 = project_content_hash(project_conn)
        assert len(h0) == 64 and h0 == project_content_hash(project_conn)

        # Updating project timestamp or query cache must NOT change project_content_hash.
        project_conn.execute("UPDATE project SET updated_at = '2099-01-01 00:00:00' WHERE id = 1")
        project_conn.execute("INSERT INTO query_reference (checksum) VALUES ('abc123')")
        project_conn.commit()
        assert project_content_hash(project_conn) == h0

        # Adding a resistance rule MUST change project_content_hash.
        project_conn.execute(
            'INSERT INTO resistance_rule (feature_id, drug_id, position, mutation) VALUES (1, 1, 5, ?)',
            ('V',),
        )
        project_conn.commit()
        h_after_rule = project_content_hash(project_conn)
        assert h_after_rule != h0

        # Adding a spliced-CDS feature_segment row MUST also change project_content_hash.
        project_conn.execute(
            'INSERT INTO feature_segment (feature_id, segment_index, start, end) VALUES (1, 0, 0, 45)',
        )
        project_conn.commit()
        assert project_content_hash(project_conn) != h_after_rule

    def test_same_name_inputs_with_different_contents_produce_distinct_hashes_and_basenames_only(
        self, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        dir_a = tmp_path / 'dir_a'
        dir_b = tmp_path / 'dir_b'
        dir_a.mkdir()
        dir_b.mkdir()
        vcf_a = dir_a / 'sample.vcf'
        vcf_b = dir_b / 'sample.vcf'
        ref = dir_a / 'ref.fasta'
        vcf_a.write_text('##fileformat=VCFv4.2\n#CHROM\nref1\t4\t.\tA\tG\n', encoding='utf-8')
        vcf_b.write_text('##fileformat=VCFv4.2\n#CHROM\nref1\t4\t.\tA\tT\n', encoding='utf-8')
        ref.write_text('>ref1\nATGAAAGCT\n', encoding='utf-8')

        prov_a = build_run_provenance(
            project_conn=project_conn, cfg=CLI_CONFIG, mode='vcf',
            min_af=0.01, min_depth=10, input_files={'vcf': vcf_a, 'ref_fasta': ref},
        )
        prov_b = build_run_provenance(
            project_conn=project_conn, cfg=CLI_CONFIG, mode='vcf',
            min_af=0.01, min_depth=10, input_files={'vcf': vcf_b, 'ref_fasta': ref},
        )

        assert prov_a['inputs']['vcf']['filename'] == 'sample.vcf'
        assert prov_b['inputs']['vcf']['filename'] == 'sample.vcf'
        assert prov_a['inputs']['vcf']['sha256'] == compute_file_sha256(vcf_a)
        assert prov_a['inputs']['vcf']['sha256'] != prov_b['inputs']['vcf']['sha256']
        assert str(tmp_path) not in json.dumps(prov_a)

        # Operational timeouts do not alter config_digest; scientific CLI cutoffs do.
        alt_timeouts = CliTimeoutConfig(
            pubchem=999, pubmed=999, crossref=999, genbank_timeout=999,
            genbank_max_retries=9, genbank_backoff_base=2.0, genbank_request_interval=1.0,
        )
        cfg_alt_timeouts = CliConfig(
            timeouts=alt_timeouts, urls=CLI_CONFIG.urls, parsing=CLI_CONFIG.parsing,
            matching=CLI_CONFIG.matching, similarity=CLI_CONFIG.similarity, codon=CLI_CONFIG.codon,
            af_bins=CLI_CONFIG.af_bins, af_bins_fasta=CLI_CONFIG.af_bins_fasta, alignment=CLI_CONFIG.alignment,
        )
        prov_timeout = build_run_provenance(
            project_conn=project_conn, cfg=cfg_alt_timeouts, mode='vcf', min_af=0.01, min_depth=10,
        )
        prov_cutoff = build_run_provenance(
            project_conn=project_conn, cfg=CLI_CONFIG, mode='vcf', min_af=0.05, min_depth=10,
        )
        assert prov_timeout['config_digest'] == prov_a['config_digest']
        assert prov_cutoff['config_digest'] != prov_a['config_digest']

    def test_write_json_strips_absolute_paths_and_persists_provenance_in_db_and_sync(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        deep_dir = tmp_path / 'secret' / 'local' / 'path'
        deep_dir.mkdir(parents=True)
        project_db_path = deep_dir / 'my_project.db'
        sample_fa = deep_dir / 'input.fasta'
        sample_fa.write_text('>ref1\nATGAAAGCT\n', encoding='utf-8')

        prov = build_run_provenance(
            project_conn=project_conn, cfg=CLI_CONFIG, mode='fasta',
            input_files={'consensus_fasta': sample_fa},
        )
        result = _make_result(is_fasta_mode=True)
        run_id = save_run(results_conn, project_db_path, project_conn, result, provenance=prov)

        json_path = write_json(
            result, tmp_path / 'export.results.json',
            project_conn=project_conn, project_db_path=project_db_path, provenance=prov,
        )
        raw_text = json_path.read_text(encoding='utf-8')
        assert str(tmp_path) not in raw_text
        assert 'secret/local/path' not in raw_text

        payload = json.loads(raw_text)
        assert payload['run']['project_db_path'] == 'my_project.db'
        assert payload['provenance'] == prov

        # Sync refreshes project_content_hash while keeping original inputs & config_digest.
        project_conn.execute(
            'INSERT INTO resistance_rule (feature_id, drug_id, position, mutation) VALUES (1, 1, 7, ?)',
            ('L',),
        )
        project_conn.commit()
        new_hash = project_content_hash(project_conn)
        assert new_hash != prov['project_content_hash']

        replace_run_results(results_conn, run_id, result, project_conn)
        run_dict, _ = load_run(results_conn, run_id)
        synced_prov = json.loads(run_dict['provenance_json'])
        assert synced_prov['project_content_hash'] == new_hash
        assert synced_prov['config_digest'] == prov['config_digest']
        assert synced_prov['inputs'] == prov['inputs']


class TestUnconfirmedFormulaHitsV2Persistence:
    """v2-compatible persistence and validation of confirmed + unconfirmed formula hits."""

    def test_v2_round_trip_preserves_unconfirmed_fields_and_confirmed_only_counter(
        self, results_conn: sqlite3.Connection, project_conn: sqlite3.Connection, tmp_path: Path,
    ) -> None:
        assert RESULTS_SCHEMA_VERSION == 2
        assert RESULTS_JSON_FORMAT_VERSION == 2

        v_a = VariantCall(chrom='contig_a', pos=3, ref='A', alt='G', allele_freq=0.5, depth=100)
        v_b = VariantCall(chrom='contig_b', pos=15, ref='G', alt='T', allele_freq=0.6, depth=100)
        v_c = VariantCall(chrom='contig_a', pos=21, ref='C', alt='A', allele_freq=0.9, depth=100)
        ann_a = make_annotation(v_a, codon_pos=1, ref_aa='K', alt_aa='E', af_bin='intermediate')
        ann_b = make_annotation(v_b, codon_pos=5, ref_aa='A', alt_aa='V', af_bin='intermediate')
        ann_c = make_annotation(v_c, codon_pos=7, ref_aa='T', alt_aa='Y', af_bin='high')

        pub = Publication(
            id=1, doi='10.1000/test', title='Combo Study', pubmed_id='99999',
            raw_input='10.1000/test', first_author='Smith', year='2025', journal='J Virol',
        )
        rs_conf = ResistanceRuleSet(
            id=1, drug_name='DrugConf', drug_id=1, phenotype='resistant',
            group_name='g_conf', logic_expression='M3',
            members=[
                ResistanceRuleSetMember(
                    id=1, rule_set_id=1, feature_name='gag', feature_id=1,
                    reference_identifier='ref1', position=7, reference='T', mutation='Y', external_id='M3',
                ),
            ],
        )
        rs_unconf = ResistanceRuleSet(
            id=2, drug_name='DrugUnconf', drug_id=2, phenotype='resistant',
            score='15', source='CuratedDB', comment='Needs phasing',
            group_name='g_unconf', logic_expression='(M1 AND M2)',
            publications=[pub],
            members=[
                ResistanceRuleSetMember(
                    id=2, rule_set_id=2, feature_name='gag', feature_id=1,
                    reference_identifier='ref1', position=1, reference='K', mutation='E', external_id='M1',
                ),
                ResistanceRuleSetMember(
                    id=3, rule_set_id=2, feature_name='gag', feature_id=1,
                    reference_identifier='ref1', position=5, reference='A', mutation='V', external_id='M2',
                ),
            ],
        )
        conf_hit = FormulaRuleHit(
            rule_set=rs_conf, matched_variants=[ann_c], matched_member_ids=['M3'],
            frechet_lower=0.9, frechet_upper=0.9, forced_fraction=1.0,
            min_cooccurrence_threshold=0.5, confirmed=True,
            member_frequencies={'M3': 0.9}, member_count=1,
        )
        unconf_hit = FormulaRuleHit(
            rule_set=rs_unconf, matched_variants=[ann_a, ann_b], matched_member_ids=['M1', 'M2'],
            frechet_lower=0.1, frechet_upper=0.5, forced_fraction=0.2,
            min_cooccurrence_threshold=0.5, confirmed=False,
            member_frequencies={'M1': 0.5, 'M2': 0.6}, member_count=2,
        )
        result = make_profiling_result(
            project_name='Test Project', reference_name='ref1', sample_name='s1', vcf_name='s1.vcf',
            total_variants=3, variants_in_cds=3, resistance_hits=0,
            annotations=[ann_a, ann_b, ann_c], formula_hits=[conf_hit],
        )
        result.unconfirmed_formula_hits = [unconf_hit]

        # SQLite round-trip
        run_id = save_run(results_conn, tmp_path / 'project.db', project_conn, result)
        db_run, db_vrows = load_run(results_conn, run_id)
        assert db_run['formula_hits'] == 1
        db_frows = load_formula_rule_hits(results_conn, run_id)
        assert len(db_frows) == 2
        db_anns = reconstruct_annotations(db_vrows)
        db_conf = reconstruct_formula_rule_hits(db_frows, db_anns)
        db_unconf = reconstruct_unconfirmed_formula_hits(db_frows, db_anns)

        # JSON round-trip
        json_path = write_json(
            result, tmp_path / 'run.results.json',
            project_conn=project_conn, project_db_path=tmp_path / 'project.db',
        )
        raw_payload = json.loads(json_path.read_text(encoding='utf-8'))
        assert raw_payload['format_version'] == 2
        assert raw_payload['run']['formula_hits'] == 1
        assert len(raw_payload['formula_rule_hit']) == 2
        json_run, json_vrows, _, json_frows, _ = load_run_from_json(json_path)
        assert json_run['formula_hits'] == 1
        json_anns = reconstruct_annotations(json_vrows)
        json_conf = reconstruct_formula_rule_hits(json_frows, json_anns)
        json_unconf = reconstruct_unconfirmed_formula_hits(json_frows, json_anns)

        for anns, conf_list, unconf_list in ((db_anns, db_conf, db_unconf), (json_anns, json_conf, json_unconf)):
            assert len(conf_list) == 1
            assert conf_list[0].confirmed is True
            assert conf_list[0].rule_set.drug_name == 'DrugConf'
            assert len(unconf_list) == 1
            uh = unconf_list[0]
            assert uh.confirmed is False
            assert uh.rule_set.drug_name == 'DrugUnconf'
            assert uh.rule_set.comment == 'Needs phasing'
            assert len(uh.rule_set.publications) == 1
            assert uh.rule_set.publications[0].doi == '10.1000/test'
            assert uh.frechet_lower == pytest.approx(0.1)
            assert uh.frechet_upper == pytest.approx(0.5)
            assert uh.forced_fraction == pytest.approx(0.2)
            assert uh.min_cooccurrence_threshold == pytest.approx(0.5)
            assert uh.member_frequencies == {'M1': pytest.approx(0.5), 'M2': pytest.approx(0.6)}
            assert uh.matched_member_ids == ['M1', 'M2']
            assert [v.variant.chrom for v in uh.matched_variants] == ['contig_a', 'contig_b']
            assert uh.matched_variants[0] is anns[0]
            assert uh.matched_variants[1] is anns[1]

    def test_legacy_v2_payload_without_confirmed_loads_as_confirmed_and_defaults_counter(
        self, tmp_path: Path,
    ) -> None:
        legacy_hit = {
            'drug': 'LegacyDrug', 'phenotype': 'resistant', 'matched_member_ids': ['M1'],
            'frechet_lower': 0.8, 'forced_fraction': 1.0, 'member_count': 1, 'matched_variants': [],
        }
        unconf_hit = {
            'drug': 'UnconfDrug', 'phenotype': 'resistant', 'confirmed': False,
            'matched_member_ids': ['M1', 'M2'], 'frechet_lower': 0.0, 'frechet_upper': 0.5,
            'forced_fraction': 0.0, 'min_cooccurrence_threshold': 0.5,
            'member_frequencies': {'M1': 0.5, 'M2': 0.5}, 'member_count': 2, 'matched_variants': [],
        }
        run_without_formula_count = dict(_BASE_RUN_JSON)
        payload = _results_json_payload(
            run=run_without_formula_count,
            formula_rule_hit=[
                {'id': None, 'hit_json': json.dumps(legacy_hit)},
                {'id': None, 'hit_json': json.dumps(unconf_hit)},
            ],
        )
        json_path = tmp_path / 'legacy.results.json'
        json_path.write_text(json.dumps(payload), encoding='utf-8')

        run_dict, _, _, formula_rows, _ = load_run_from_json(json_path)
        assert run_dict['formula_hits'] == 1
        conf = reconstruct_formula_rule_hits(formula_rows, [])
        unconf = reconstruct_unconfirmed_formula_hits(formula_rows, [])
        assert len(conf) == 1 and conf[0].confirmed is True and conf[0].rule_set.drug_name == 'LegacyDrug'
        assert len(unconf) == 1 and unconf[0].confirmed is False and unconf[0].rule_set.drug_name == 'UnconfDrug'

    @pytest.mark.parametrize(
        'bad_fields',
        [
            pytest.param({'confirmed': 'false'}, id='confirmed_str'),
            pytest.param({'confirmed': 0}, id='confirmed_int'),
            pytest.param({'frechet_upper': True}, id='frechet_upper_bool'),
            pytest.param({'frechet_upper': -0.1}, id='frechet_upper_neg'),
            pytest.param({'min_cooccurrence_threshold': 1.5}, id='threshold_gt1'),
            pytest.param({'member_frequencies': ['M1']}, id='member_freqs_non_dict'),
            pytest.param({'member_frequencies': {'M1': 'nope'}}, id='member_freqs_bad_val'),
        ],
    )
    def test_malformed_formula_hit_fields_raise_value_error(self, bad_fields: dict) -> None:
        base = {
            'drug': 'D', 'phenotype': 'resistant', 'matched_member_ids': ['M1'],
            'frechet_lower': 0.0, 'forced_fraction': 0.0, 'member_count': 1, 'matched_variants': [],
        }
        base.update(bad_fields)
        rows = [{'hit_json': json.dumps(base)}]
        with pytest.raises(ValueError, match='Invalid results JSON'):
            reconstruct_unconfirmed_formula_hits(rows, [])
