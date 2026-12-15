"""Tests for the /api/compare endpoint and comparison matrix service."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import fakeredis
import pytest
from fastapi.testclient import TestClient

from respro.db.schema import create_schema
from tests.backend.conftest import establish_session, make_client
from web.backend.artifact_kinds import is_allowed_artifact_path
from web.backend.models import CompareCell, CompareResponse
from web.backend.services import compare as compare_service
from web.backend.services import session as session_service
from web.backend.services.compare import build_comparison_matrix
from web.backend.services.session import record_artifact, reset_memory_stores
from web.backend.startup_config import StartupConfig, is_path_within_allowed_roots

# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


def _make_result_json(
    path: Path,
    project_name: str = 'test-db',
    sample_name: str = 'sample',
    reference_name: str = 'NC_001802.1',
    variant_result: list[dict[str, Any]] | None = None,
    coverage_gap: list[dict[str, Any]] | None = None,
    formula_rule_hit: list[dict[str, Any]] | None = None,
    project_db_path: str = '',
) -> Path:
    payload = {
        'run': {
            'project_name': project_name,
            'sample_name': sample_name,
            'reference_name': reference_name,
            'project_db_path': project_db_path,
            'created_at': '2026-01-01T00:00:00',
            'status': 'complete',
        },
        'variant_result': variant_result or [],
        'coverage_gap': coverage_gap or [],
        'formula_rule_hit': formula_rule_hit or [],
        'sample_classification': [],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding='utf-8')
    return path


def _variant(
    feature_name: str = 'gene_a',
    chrom: str = 'gene_a',
    codon_pos: int = 0,
    ref_aa: str = 'K',
    alt_aa: str = 'N',
    allele_freq: float | None = 1.0,
    rule_match: int = 0,
    consequence: str = 'missense',
) -> dict[str, Any]:
    return {
        'af_bin': 'high',
        'allele_freq': allele_freq,
        'alt': 'A',
        'alt_aa': alt_aa,
        'alt_codon': 'AAC',
        'chrom': chrom,
        'codon_pos': codon_pos,
        'consequence': consequence,
        'depth': 100,
        'drug_hits': '[]',
        'feature_name': feature_name,
        'id': None,
        'pos': 100 + codon_pos * 3,
        'ref': 'G',
        'ref_aa': ref_aa,
        'ref_codon': 'AAA',
        'rule_match': rule_match,
    }


def _formula_hit(matched_variants: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {'hit_json': json.dumps({'drug': 'test-drug', 'matched_variants': matched_variants}), 'id': None}


def _gap(feature_name: str = 'gene_a', codon_start: int = 0, codon_end: int = 10) -> dict[str, Any]:
    return {'feature_name': feature_name, 'codon_start': codon_start, 'codon_end': codon_end, 'id': None}


def _create_multi_ref_project_db(db_path: Path, ref_features: dict[str, list[tuple[str, str, str]]]) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = create_schema(db_path)
    try:
        conn.execute("INSERT INTO project (name, schema_version, uuid) VALUES ('p', 6, 'u1')")
        conn.execute("INSERT INTO drug (project_id, name) VALUES (1, 'DrugA')")
        for ref_idx, (ref_name, features) in enumerate(ref_features.items(), start=1):
            conn.execute('INSERT INTO reference (project_id, name, length) VALUES (1, ?, 1000)', (ref_name,))
            for fname, protein, ftype in features:
                conn.execute(
                    'INSERT INTO feature (reference_id, name, protein, start, end, strand, nt_sequence, feature_type) '
                    'VALUES (?, ?, ?, 0, 100, ?, ?, ?)',
                    (ref_idx, fname, protein, '+', 'ATG', ftype),
                )
        conn.execute(
            "INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation, phenotype) "
            "VALUES (1, 1, 1, 'K', 'E', 'resistant')",
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


@pytest.fixture()
def results_dir(tmp_path: Path) -> Path:
    d = tmp_path / 'results'
    d.mkdir()
    return d


def _build(paths: list[Path], results_dir: Path, **kwargs: Any) -> CompareResponse:
    return build_comparison_matrix(paths, results_dir, is_path_within_allowed_roots, is_allowed_artifact_path, **kwargs)


# ---------------------------------------------------------------------------
# Service-level tests
# ---------------------------------------------------------------------------


class TestBuildComparisonMatrix:
    """Matrix assembly, filtering, coverage gaps, formula hits, display names, and validation."""

    def test_overlapping_unique_collision_labels_and_consequences(self, results_dir: Path) -> None:
        p1 = _make_result_json(
            results_dir / 'sample1.20260601000000000001.results.json',
            sample_name='s1',
            variant_result=[
                _variant('gene_a', codon_pos=102, ref_aa='K', alt_aa='N', allele_freq=0.9, rule_match=1, consequence='missense'),
                _variant('gene_a', codon_pos=200, ref_aa='M', alt_aa='L', allele_freq=0.8, rule_match=0, consequence='stop_gained'),
                _variant('gene_b', codon_pos=102, ref_aa='K', alt_aa='N', allele_freq=0.7, rule_match=0, consequence=''),
            ],
        )
        p2 = _make_result_json(
            results_dir / 'sample2.20260602000000000002.results.json',
            sample_name='s2',
            variant_result=[
                # Second sample's consequence does not override first sample's consequence.
                _variant('gene_a', codon_pos=102, ref_aa='K', alt_aa='N', allele_freq=0.5, rule_match=0, consequence='synonymous'),
                _variant('gene_b', codon_pos=50, ref_aa='G', alt_aa='T', allele_freq=1.0, rule_match=1, consequence='missense'),
            ],
        )

        res = _build([p1, p2], results_dir)
        assert isinstance(res, CompareResponse)
        assert res.samples == ['s1', 's2']
        assert res.references == ['NC_001802.1', 'NC_001802.1']
        assert [(m.feature, m.position, m.label) for m in res.mutations] == [
            ('gene_a', 103, 'gene_a:K103N'),
            ('gene_a', 201, 'M201L'),
            ('gene_b', 51, 'G51T'),
            ('gene_b', 103, 'gene_b:K103N'),
        ]
        # Colliding K103N across gene_a and gene_b gets feature prefix in mutation_labels, but tick labels stay AA-only.
        assert res.mutation_labels == ['gene_a:K103N', 'M201L', 'G51T', 'gene_b:K103N']
        assert res.mutation_tick_labels == ['K103N', 'M201L', 'G51T', 'K103N']
        assert res.features == ['gene_a', 'gene_b']
        assert res.feature_map == [0, 0, 1, 1]
        assert res.consequences == ['missense', 'stop_gained', 'missense', 'unknown']
        assert res.db_hit_map == [True, False, True, False]
        assert res.feature_display_names == {}
        assert res.matrix == [
            [
                CompareCell(allele_freq=0.9, db_hit=True),
                CompareCell(allele_freq=0.8, db_hit=False),
                CompareCell(allele_freq=0.0, db_hit=False),
                CompareCell(allele_freq=0.7, db_hit=False),
            ],
            [
                CompareCell(allele_freq=0.5, db_hit=False),
                CompareCell(allele_freq=0.0, db_hit=False),
                CompareCell(allele_freq=1.0, db_hit=True),
                CompareCell(allele_freq=0.0, db_hit=False),
            ],
        ]

    def test_mixed_db_and_mixed_reference_rejected(self, results_dir: Path) -> None:
        p_hiv = _make_result_json(results_dir / 's1.20260601.results.json', project_name='hiv-db', sample_name='s1')
        p_hsv = _make_result_json(results_dir / 's2.20260602.results.json', project_name='hsv-db', sample_name='s2')
        with pytest.raises(ValueError, match='Cannot compare results from different databases'):
            _build([p_hiv, p_hsv], results_dir)

        p_ref2 = _make_result_json(
            results_dir / 's3.20260603.results.json', project_name='hiv-db', sample_name='s3', reference_name='K03455.1',
        )
        with pytest.raises(ValueError, match='Cannot compare results from different references'):
            _build([p_hiv, p_ref2], results_dir)

    def test_coverage_gap_intervals_merge_and_boundaries_exact(self, results_dir: Path) -> None:
        p1 = _make_result_json(
            results_dir / 's1.20260601.results.json',
            sample_name='s1',
            variant_result=[
                _variant('gene_a', codon_pos=pos - 1, ref_aa='K', alt_aa='N', allele_freq=0.8)
                for pos in (4, 5, 8, 12, 13)
            ],
        )
        p2 = _make_result_json(
            results_dir / 's2.20260602.results.json',
            sample_name='s2',
            coverage_gap=[
                # Adjacent & overlapping 0-based intervals [4..6], [7..9], [8..11] -> 1-based [5..12].
                _gap('gene_a', 7, 9),
                _gap('gene_a', 4, 6),
                _gap('gene_a', 8, 11),
                # Giant bounded gap on unused feature succeeds in O(log n) without set expansion.
                _gap('unused_feature', 0, compare_service.MAX_COVERAGE_GAP_END),
            ],
        )

        res = _build([p1, p2], results_dir)
        assert res.db_hit_map == [False] * 5
        assert res.matrix[1] == [
            CompareCell(allele_freq=0.0, db_hit=False, coverage_gap=False),
            CompareCell(allele_freq=None, db_hit=False, coverage_gap=True),
            CompareCell(allele_freq=None, db_hit=False, coverage_gap=True),
            CompareCell(allele_freq=None, db_hit=False, coverage_gap=True),
            CompareCell(allele_freq=0.0, db_hit=False, coverage_gap=False),
        ]

    def test_formula_hit_marks_db_hit_without_creating_new_columns(self, results_dir: Path) -> None:
        p1 = _make_result_json(
            results_dir / 's1.20260601.results.json',
            sample_name='s1',
            variant_result=[
                _variant('gene_a', codon_pos=102, ref_aa='K', alt_aa='N', allele_freq=1.0, rule_match=0),
            ],
            formula_rule_hit=[
                _formula_hit([
                    {'feature': 'gene_a', 'codon_pos': 103, 'ref_aa': 'K', 'alt_aa': 'N', 'allele_freq': 1.0},
                    # Formula-only variant absent from variant_result must NOT add a column.
                    {'feature': 'gene_a', 'codon_pos': 201, 'ref_aa': 'T', 'alt_aa': 'Y', 'allele_freq': 1.0},
                ]),
            ],
        )
        res = _build([p1], results_dir)
        assert [m.label for m in res.mutations] == ['K103N']
        assert res.matrix[0][0] == CompareCell(allele_freq=1.0, db_hit=True)
        assert res.db_hit_map == [True]

    def test_filters_non_synonymous_and_db_hits_only(self, results_dir: Path) -> None:
        p_mixed = _make_result_json(
            results_dir / 'mixed.20260601.results.json',
            sample_name='s1',
            variant_result=[
                _variant('gene_a', codon_pos=10, ref_aa='R', alt_aa='K', allele_freq=0.9, rule_match=1, consequence='missense'),
                _variant('gene_a', codon_pos=50, ref_aa='T', alt_aa='T', allele_freq=1.0, rule_match=0, consequence='synonymous'),
                _variant('gene_a', codon_pos=100, ref_aa='M', alt_aa='L', allele_freq=0.7, rule_match=0, consequence='stop_gained'),
            ],
        )
        all_res = _build([p_mixed], results_dir)
        assert all_res.mutation_labels == ['R11K', 'T51T', 'M101L']

        ns_res = _build([p_mixed], results_dir, non_synonymous_only=True)
        assert ns_res.mutation_labels == ['R11K', 'M101L']
        assert ns_res.consequences == ['missense', 'stop_gained']
        assert ns_res.db_hit_map == [True, False]
        assert ns_res.matrix == [[all_res.matrix[0][0], all_res.matrix[0][2]]]

        hit_res = _build([p_mixed], results_dir, db_hits_only=True)
        assert hit_res.mutation_labels == ['R11K']
        assert hit_res.consequences == ['missense']
        assert hit_res.db_hit_map == [True]
        assert hit_res.matrix == [all_res.matrix[0][:1]]

        # Empty matrix when every mutation is filtered out.
        p_syn_nohit = _make_result_json(
            results_dir / 'empty_after.20260602.results.json',
            sample_name='s2',
            variant_result=[_variant('gene_a', codon_pos=10, ref_aa='R', alt_aa='R', rule_match=0, consequence='synonymous')],
        )
        for flag in ({'non_synonymous_only': True}, {'db_hits_only': True}):
            empty = _build([p_syn_nohit], results_dir, **flag)
            assert empty.mutations == [] and empty.matrix == [[]]
            assert empty.consequences == [] and empty.db_hit_map == []
            assert empty.features == [] and empty.feature_map == []

    def test_feature_display_names_from_project_db_and_missing_paths(
        self, results_dir: Path, tmp_path: Path,
    ) -> None:
        p_missing = _make_result_json(
            results_dir / 'missing.20260601.results.json',
            project_db_path='/nonexistent/path.db',
            variant_result=[_variant(codon_pos=10)],
        )
        assert _build([p_missing], results_dir).feature_display_names == {}

        pd_dir = tmp_path / 'project_databases'
        db_path = _create_multi_ref_project_db(
            pd_dir / 'test_display.db',
            {'NC_001802.1': [('gag', 'Gag', 'CDS'), ('pol_mat_peptide_1', 'Protease', 'mat_peptide')]},
        )
        p_db = _make_result_json(
            results_dir / 'with_db.20260601.results.json',
            project_db_path=str(db_path),
            variant_result=[_variant('gag', codon_pos=10)],
        )
        res = _build([p_db], results_dir, project_databases_dir=pd_dir)
        assert res.feature_display_names == {'gag': 'gag', 'pol_mat_peptide_1': 'Protease'}

    def test_sample_disambiguation_and_deduplication(self, results_dir: Path) -> None:
        # Unique names -> unchanged, no note.
        a = _make_result_json(results_dir / 'alpha.20260601000000000001.results.json', sample_name='alpha')
        b = _make_result_json(results_dir / 'beta.20260602000000000002.results.json', sample_name='beta')
        r_unique = _build([a, b], results_dir)
        assert r_unique.samples == ['alpha', 'beta'] and r_unique.sample_disambiguation_note == ''

        # Empty sample_name falls back to derived stem.
        iso = _make_result_json(results_dir / 'isolated.20260601000000000001.results.json', sample_name='')
        assert _build([iso], results_dir).samples == ['isolated']

        # Mixed collision (2 colliding + 1 unique) -> only colliding get filename suffix + note.
        d1 = _make_result_json(results_dir / 'dup_a.20260601000000000001.results.json', sample_name='dup')
        d2 = _make_result_json(results_dir / 'dup_b.20260602000000000002.results.json', sample_name='dup')
        r_mix = _build([d1, d2, b], results_dir)
        assert r_mix.samples == ['dup (dup_a)', 'dup (dup_b)', 'beta']
        assert 'filename' in r_mix.sample_disambiguation_note.lower()

        # Pass 2 disambiguation (#1 / #2) when explicit name matches empty fallback + derived stem.
        a2 = _make_result_json(results_dir / 'alpha.20260602000000000002.results.json', sample_name='')
        assert _build([a, a2], results_dir).samples == ['alpha (alpha) #1', 'alpha (alpha) #2']

        # S5-B5: avoids colliding with an existing '#1' sample name.
        s1 = _make_result_json(results_dir / 'same.20260601000000000001.results.json', sample_name='Same')
        s2 = _make_result_json(results_dir / 'same.20260602000000000002.results.json', sample_name='Same')
        s3 = _make_result_json(results_dir / 'other.20260603000000000003.results.json', sample_name='Same (same) #1')
        r_s5 = _build([s1, s2, s3], results_dir)
        assert r_s5.samples == ['Same (same) #2', 'Same (same) #3', 'Same (same) #1']
        assert 'filename' in r_s5.sample_disambiguation_note.lower()

        # Same path passed twice -> deduplicated with 'merged' note.
        r_dedup = _build([a, a], results_dir)
        assert r_dedup.samples == ['alpha']
        assert 'merged' in r_dedup.sample_disambiguation_note.lower()

    def test_path_validation_errors(self, results_dir: Path, tmp_path: Path) -> None:
        bad_suffix = results_dir / 'sample.report.html'
        bad_suffix.write_text('<html></html>')
        with pytest.raises(ValueError, match='must end with .results.json'):
            _build([bad_suffix], results_dir)

        outside = tmp_path / 'outside' / 'evil.results.json'
        outside.parent.mkdir()
        outside.write_text('{}')
        with pytest.raises(ValueError, match='outside allowed results directory'):
            _build([outside], results_dir)

        with pytest.raises(ValueError, match='not found'):
            _build([results_dir / 'nonexistent.20260601.results.json'], results_dir)


class TestCompareSecurityAndAccuracyRegression:
    """Adversarial caps, malformed JSON sections, WA-016 aggregation, multi-ref, and WA-033 confinement."""

    def test_coverage_gap_rejects_malformed_and_oversized_inputs(
        self, results_dir: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bad_gaps: list[dict[str, Any]] = [
            {'feature_name': 'gene_a', 'codon_start': -1, 'codon_end': 5},
            {'feature_name': 'gene_a', 'codon_start': 10, 'codon_end': 5},
            {'feature_name': 'gene_a', 'codon_start': True, 'codon_end': 5},
            {'feature_name': 'gene_a', 'codon_start': 0, 'codon_end': False},
            {'feature_name': 'gene_a', 'codon_start': '0', 'codon_end': 5},
            {'feature_name': 'gene_a', 'codon_start': 0, 'codon_end': compare_service.MAX_COVERAGE_GAP_END + 1},
        ]
        for idx, bad_gap in enumerate(bad_gaps):
            p = _make_result_json(results_dir / f'bad_{idx}.20260601.results.json', sample_name=f's{idx}', coverage_gap=[bad_gap])
            with pytest.raises(ValueError):
                _build([p], results_dir)

        monkeypatch.setattr(compare_service, 'MAX_COVERAGE_GAP_SPAN_PER_FEATURE', 10)
        p_span = _make_result_json(results_dir / 'span.20260601.results.json', coverage_gap=[_gap('gene_a', 0, 5), _gap('gene_a', 10, 15)])
        with pytest.raises(ValueError, match='span exceeds'):
            _build([p_span], results_dir)
        monkeypatch.undo()

        monkeypatch.setattr(compare_service, 'MAX_COVERAGE_GAP_INTERVALS_PER_SAMPLE', 2)
        p_cnt = _make_result_json(
            results_dir / 'count.20260601.results.json', coverage_gap=[_gap('gene_a', i * 2, i * 2) for i in range(3)],
        )
        with pytest.raises(ValueError, match='interval count'):
            _build([p_cnt], results_dir)

    def test_caps_on_aggregate_json_bytes_unique_mutations_and_matrix_cells(
        self, results_dir: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        p1 = _make_result_json(
            results_dir / 's1.20260601.results.json',
            sample_name='s1',
            variant_result=[_variant(codon_pos=i, allele_freq=0.5) for i in range(4)],
        )
        p2 = _make_result_json(results_dir / 's2.20260602.results.json', sample_name='s2')

        for attr, limit, paths, match in (
            ('MAX_AGGREGATE_JSON_BYTES', 50, [p1], 'Total comparison input size'),
            ('MAX_UNIQUE_MUTATIONS', 3, [p1], 'Unique mutation count'),
            ('MAX_MATRIX_CELLS', 6, [p1, p2], 'Comparison matrix size'),
        ):
            monkeypatch.setattr(compare_service, attr, limit)
            with pytest.raises(ValueError, match=match):
                _build(paths, results_dir)
            monkeypatch.undo()

    def test_null_sections_handled_and_invalid_section_types_rejected(self, results_dir: Path) -> None:
        p_nulls = results_dir / 'nulls.20260601.results.json'
        p_nulls.write_text(json.dumps({
            'run': {'project_name': 'db', 'reference_name': 'NC_001802.1', 'sample_name': 's1'},
            'variant_result': None,
            'coverage_gap': None,
            'formula_rule_hit': None,
        }))
        res = _build([p_nulls], results_dir)
        assert res.mutations == [] and res.matrix == [[]]

        p_null_mv = _make_result_json(results_dir / 'null_mv.20260602.results.json', formula_rule_hit=[_formula_hit(None)])
        assert _build([p_null_mv], results_dir).mutations == []

        p_bad = results_dir / 'bad_vr.20260603.results.json'
        p_bad.write_text(json.dumps({
            'run': {'project_name': 'db', 'reference_name': 'NC_001802.1', 'sample_name': 'bad'},
            'variant_result': {'not': 'a list'},
        }))
        with pytest.raises(ValueError, match='array of objects'):
            _build([p_bad], results_dir)

    def test_unknown_af_sentinel_and_duplicate_aa_aggregation_wa016(self, results_dir: Path) -> None:
        p1 = _make_result_json(
            results_dir / 's1.20260601.results.json',
            sample_name='s1',
            variant_result=[
                _variant('gene_a', codon_pos=0, ref_aa='K', alt_aa='E', allele_freq=0.4, rule_match=0, consequence=''),
                _variant('gene_a', codon_pos=0, ref_aa='K', alt_aa='E', allele_freq=0.3, rule_match=1, consequence='missense'),
                _variant('gene_a', codon_pos=1, ref_aa='R', alt_aa='K', allele_freq=0.7),
                _variant('gene_a', codon_pos=1, ref_aa='R', alt_aa='K', allele_freq=0.6),
                _variant('gene_a', codon_pos=2, ref_aa='A', alt_aa='V', allele_freq=None),
                _variant('gene_a', codon_pos=3, ref_aa='G', alt_aa='S', allele_freq=None),
                _variant('gene_a', codon_pos=3, ref_aa='G', alt_aa='S', allele_freq=0.25),
            ],
        )
        res = _build([p1], results_dir)
        by_pos = {m.position: (res.matrix[0][i], res.consequences[i]) for i, m in enumerate(res.mutations)}
        assert by_pos[1][0].allele_freq == pytest.approx(0.7) and by_pos[1][0].db_hit is True and by_pos[1][1] == 'missense'
        assert by_pos[2][0] == CompareCell(allele_freq=1.0, db_hit=False, coverage_gap=False)
        assert by_pos[3][0] == CompareCell(allele_freq=None, db_hit=False, coverage_gap=False)
        assert by_pos[4][0] == CompareCell(allele_freq=0.25, db_hit=False, coverage_gap=False)

    def test_empty_metadata_rejected_and_multiref_validated(self, results_dir: Path, tmp_path: Path) -> None:
        for kw in ({'project_name': ''}, {'reference_name': ''}):
            p = _make_result_json(results_dir / 'empty_field.20260601.results.json', **kw)
            with pytest.raises(ValueError, match='missing required'):
                _build([p], results_dir)

        pd_dir = tmp_path / 'project_databases'
        db_path = _create_multi_ref_project_db(
            pd_dir / 'multi.db',
            {'Ref1': [('f1', 'Prot 1', 'mat_peptide')], 'Ref2': [('f2', 'Prot 2', 'mat_peptide')]},
        )
        p1 = results_dir / 'mr1.20260601.results.json'
        p1.write_text(json.dumps({
            'run': {'project_name': 'p', 'sample_name': 's1', 'reference_name': 'Ref1', 'project_db_path': str(db_path)},
            'references': [{'reference_name': 'Ref1'}, {'reference_name': 'Ref2'}],
            'variant_result': [_variant('f1', codon_pos=0)],
            'coverage_gap': [],
            'formula_rule_hit': [],
        }))
        p2 = results_dir / 'mr2.20260602.results.json'
        p2.write_text(json.dumps({
            'run': {
                'project_name': 'p',
                'sample_name': 's2',
                'reference_name': 'Ref1',
                'project_db_path': str(db_path),
                'references': [{'reference_name': 'Ref2'}, {'reference_name': 'Ref1'}],
            },
            'variant_result': [_variant('f2', codon_pos=1)],
            'coverage_gap': [],
            'formula_rule_hit': [],
        }))
        res = _build([p1, p2], results_dir, project_databases_dir=pd_dir)
        assert res.references == ['Ref1', 'Ref1']
        assert res.feature_display_names == {'f1': 'Prot 1', 'f2': 'Prot 2'}

        p3 = results_dir / 'mr3.20260603.results.json'
        p3.write_text(json.dumps({
            'run': {'project_name': 'p', 'sample_name': 's3', 'reference_name': 'Ref1'},
            'references': [{'reference_name': 'Ref1'}, {'reference_name': 'Ref3'}],
            'variant_result': [],
            'coverage_gap': [],
            'formula_rule_hit': [],
        }))
        with pytest.raises(ValueError, match='different references'):
            _build([p1, p3], results_dir)

    def test_project_db_path_confinement_null_symlink_and_uri_special_chars_wa033(
        self, results_dir: Path, tmp_path: Path,
    ) -> None:
        pd_dir = tmp_path / 'project_databases'
        outside_db = _create_multi_ref_project_db(tmp_path / 'outside.db', {'NC_001802.1': [('gag', 'LEAKED', 'mat_peptide')]})
        symlink_db = pd_dir / 'escape.db'
        pd_dir.mkdir(parents=True, exist_ok=True)
        symlink_db.symlink_to(outside_db)
        special_db = _create_multi_ref_project_db(pd_dir / 'db#1?.db', {'NC_001802.1': [('gag', 'SpecialGag', 'mat_peptide')]})

        for bad_db in (None, 123, 'bad\x00.db', str(pd_dir), str(outside_db), str(symlink_db)):
            p = results_dir / 'db_check.20260601.results.json'
            p.write_text(json.dumps({
                'run': {'project_name': 'p', 'sample_name': 's', 'reference_name': 'NC_001802.1', 'project_db_path': bad_db},
                'variant_result': [],
                'coverage_gap': [],
                'formula_rule_hit': [],
            }))
            assert _build([p], results_dir, project_databases_dir=pd_dir).feature_display_names == {}

        p_spec = _make_result_json(results_dir / 'special.20260601.results.json', project_db_path=str(special_db))
        assert _build([p_spec], results_dir, project_databases_dir=pd_dir).feature_display_names == {'gag': 'SpecialGag'}
        assert not (pd_dir / 'db').exists()

        # Filename-only project_db_path (path-free JSON export) resolves inside project_databases_dir
        # while still enforcing WA-033 confinement against traversal and symlinks.
        p_bare = _make_result_json(results_dir / 'bare.20260601.results.json', project_db_path=special_db.name)
        assert _build([p_bare], results_dir, project_databases_dir=pd_dir).feature_display_names == {'gag': 'SpecialGag'}

        for bad_bare in ('../outside.db', 'sub/outside.db', 'escape.db', '~/outside.db', '..'):
            p_bad_bare = _make_result_json(results_dir / 'bad_bare.20260601.results.json', project_db_path=bad_bare)
            assert _build([p_bad_bare], results_dir, project_databases_dir=pd_dir).feature_display_names == {}

    def test_unconfirmed_formula_hits_excluded_from_db_hit_and_non_bool_confirmed_rejected(
        self, results_dir: Path,
    ) -> None:
        mv_a = {'feature': 'gene_a', 'codon_pos': 2, 'ref_aa': 'K', 'alt_aa': 'E'}
        mv_b = {'feature': 'gene_a', 'codon_pos': 6, 'ref_aa': 'A', 'alt_aa': 'V'}
        mv_c = {'feature': 'gene_a', 'codon_pos': 10, 'ref_aa': 'T', 'alt_aa': 'Y'}
        variants = [
            _variant('gene_a', codon_pos=1, ref_aa='K', alt_aa='E', allele_freq=0.5, rule_match=0),
            _variant('gene_a', codon_pos=5, ref_aa='A', alt_aa='V', allele_freq=0.9, rule_match=0),
            _variant('gene_a', codon_pos=9, ref_aa='T', alt_aa='Y', allele_freq=0.9, rule_match=0),
        ]
        p = _make_result_json(
            results_dir / 's1.20260601.results.json',
            sample_name='s1',
            variant_result=variants,
            formula_rule_hit=[
                {'id': None, 'hit_json': json.dumps({'drug': 'D1', 'confirmed': False, 'matched_variants': [mv_a]})},
                {'id': None, 'hit_json': json.dumps({'drug': 'D2', 'confirmed': True, 'matched_variants': [mv_b]})},
                {'id': None, 'hit_json': json.dumps({'drug': 'D3', 'matched_variants': [mv_c]})},
            ],
        )
        res = _build([p], results_dir)
        by_label = {m.label: cell.db_hit for m, cell in zip(res.mutations, res.matrix[0], strict=True)}
        assert by_label['K2E'] is False
        assert by_label['A6V'] is True
        assert by_label['T10Y'] is True

        p_bad = _make_result_json(
            results_dir / 'bad.20260602.results.json',
            sample_name='bad',
            variant_result=variants,
            formula_rule_hit=[
                {'id': None, 'hit_json': json.dumps({'drug': 'D1', 'confirmed': 'false', 'matched_variants': [mv_a]})},
            ],
        )
        with pytest.raises(ValueError, match='confirmed must be a boolean'):
            _build([p_bad], results_dir)


# ---------------------------------------------------------------------------
# Endpoint-level tests
# ---------------------------------------------------------------------------


class TestCompareEndpoint:
    """Integration tests for POST /api/compare."""

    @pytest.fixture(autouse=True)
    def _reset_stores(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        reset_memory_stores()
        fake_client = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(session_service, '_redis_connection', lambda: fake_client)
        yield
        reset_memory_stores()

    @staticmethod
    def _register(client: TestClient, paths: list[Path]) -> list[str]:
        session_hash = establish_session(client)
        return [record_artifact(session_hash=session_hash, canonical_path=p, media_type='application/json') for p in paths]

    def test_compare_endpoint_basic_and_filters(self, startup_config: StartupConfig) -> None:
        client = make_client(startup_config)
        rdir = startup_config.results_dir
        p1 = _make_result_json(
            rdir / 's1.20260601.results.json',
            project_name='db',
            sample_name='s1',
            variant_result=[
                _variant('gene_a', codon_pos=10, ref_aa='R', alt_aa='K', allele_freq=0.95, rule_match=1, consequence='missense'),
                _variant('gene_a', codon_pos=50, ref_aa='T', alt_aa='T', allele_freq=1.0, rule_match=0, consequence='synonymous'),
            ],
        )
        p2 = _make_result_json(
            rdir / 's2.20260602.results.json',
            project_name='db',
            sample_name='s2',
            variant_result=[
                _variant('gene_a', codon_pos=10, ref_aa='R', alt_aa='K', allele_freq=0.3, rule_match=0, consequence='missense'),
                _variant('gene_b', codon_pos=5, ref_aa='A', alt_aa='V', allele_freq=1.0, rule_match=0, consequence='missense'),
            ],
        )
        ids = self._register(client, [p1, p2])

        all_resp = client.post('/api/compare', json={'artifact_ids': ids})
        assert all_resp.status_code == 200
        data = all_resp.json()
        assert data['samples'] == ['s1', 's2']
        assert data['references'] == ['NC_001802.1', 'NC_001802.1']
        assert data['mutation_labels'] == ['R11K', 'T51T', 'A6V']
        assert data['mutation_tick_labels'] == ['R11K', 'T51T', 'A6V']
        assert data['consequences'] == ['missense', 'synonymous', 'missense']
        assert data['db_hit_map'] == [True, False, False]
        assert isinstance(data['feature_display_names'], dict)

        ns_resp = client.post('/api/compare', json={'artifact_ids': ids, 'non_synonymous_only': True})
        assert ns_resp.status_code == 200
        assert [m['label'] for m in ns_resp.json()['mutations']] == ['R11K', 'A6V']
        assert ns_resp.json()['consequences'] == ['missense', 'missense']

        hit_resp = client.post('/api/compare', json={'artifact_ids': ids, 'db_hits_only': True})
        assert hit_resp.status_code == 200
        assert [m['label'] for m in hit_resp.json()['mutations']] == ['R11K']
        assert hit_resp.json()['db_hit_map'] == [True]

    def test_compare_endpoint_error_cases(self, startup_config: StartupConfig) -> None:
        client = make_client(startup_config)
        rdir = startup_config.results_dir

        assert client.post('/api/compare', json={'artifact_ids': ['nonexistent-artifact-id']}).status_code == 404
        assert client.post('/api/compare', json={'artifact_ids': []}).status_code == 400

        missing_id = self._register(client, [rdir / 'nonexistent.20260601.results.json'])
        assert client.post('/api/compare', json={'artifact_ids': missing_id}).status_code == 404

        p_hiv = _make_result_json(rdir / 'hiv.20260601.results.json', project_name='hiv-db', sample_name='hiv1')
        p_hsv = _make_result_json(rdir / 'hsv.20260602.results.json', project_name='hsv-db', sample_name='hsv1')
        p_ref2 = _make_result_json(rdir / 'ref2.20260603.results.json', project_name='hiv-db', sample_name='s2', reference_name='K03455.1')
        p_bad_gap = _make_result_json(rdir / 'badgap.20260604.results.json', coverage_gap=[_gap(codon_start=10, codon_end=5)])
        p_no_ref = _make_result_json(rdir / 'noref.20260605.results.json', reference_name='')
        ids = self._register(client, [p_hiv, p_hsv, p_ref2, p_bad_gap, p_no_ref])

        diff_db = client.post('/api/compare', json={'artifact_ids': [ids[0], ids[1]]})
        assert diff_db.status_code == 400 and 'different databases' in diff_db.json()['detail'].lower()

        diff_ref = client.post('/api/compare', json={'artifact_ids': [ids[0], ids[2]]})
        assert diff_ref.status_code == 400 and 'different references' in diff_ref.json()['detail'].lower()

        assert client.post('/api/compare', json={'artifact_ids': [ids[3]]}).status_code == 400
        assert client.post('/api/compare', json={'artifact_ids': [ids[4]]}).status_code == 400
