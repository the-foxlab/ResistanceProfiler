"""Phenotype label provenance: verbatim database labels survive assessment and report.

Covers drug aggregation rank-label tracking (P1), verbatim `by_phenotype` assessments (P2),
report phenotype column headers (P3), narrative lead & sections (P4/R2), database-derived
tier-1 fallback labels (F1), description wording (F3), and DB error handling.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from respro.core.algorithms import compute_drug_assessment
from respro.core.phenotype_ranks import RANK_CONTRADICTORY, most_frequent_label, rank_to_colour
from respro.db.models import (
    AnnotatedVariant,
    FeatureMatch,
    FeatureRecord,
    ProfilingResult,
    ReferenceGroup,
    ResistanceRule,
    VariantCall,
)
from respro.report.html.main import build_report_context
from tests.conftest import make_profiling_result

# ── Helpers ───────────────────────────────────────────────────────────────────

def _result_with_phenotypes(
    phenotypes: list[str],
    drug_name: str = 'DrugA',
    feature_matches: list[FeatureMatch] | None = None,
) -> ProfilingResult:
    annotations = [
        AnnotatedVariant(
            variant=VariantCall(chrom='ref', pos=i + 1, ref='A', alt='G', allele_freq=0.95, depth=500),
            feature_name='gag', codon_pos=i, ref_aa='K', alt_aa='E',
            consequence='missense', af_bin='high',
            rule_matches=[ResistanceRule(
                id=i, feature_name='gag', feature_id=1, drug_name=drug_name, drug_id=1,
                reference_identifier='ref', position=i, reference='K', mutation='E', phenotype=phenotype,
            )],
        )
        for i, phenotype in enumerate(phenotypes, start=1)
    ]
    return make_profiling_result(
        project_name='T', organism='test', reference_name='ref', reference_length_nt=1000,
        total_variants=len(annotations), variants_in_cds=len(annotations), resistance_hits=len(annotations),
        annotations=annotations, feature_matches=feature_matches or [],
    )


def _feature_matches(count: int) -> list[FeatureMatch]:
    feat = FeatureRecord(
        id=1, reference_id=1, name='gag', protein='Gag', start=0, end=12, strand='+',
        codon_start=0, nt_sequence='ATGAAAGCTTAA',
    )
    return [FeatureMatch(
        feature=feat, identity=1.0, cds_coverage=1.0, query_coverage=1.0,
        query_start=0, query_end=12, strand='+', cigar='12M', cds_start=0,
    )] * count


def _algorithm_conn(configs: list[dict]) -> sqlite3.Connection:
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE interpretation_algorithm (id INTEGER PRIMARY KEY AUTOINCREMENT, algorithm_name TEXT, config_json TEXT)')
    for config in configs:
        conn.execute('INSERT INTO interpretation_algorithm (algorithm_name, config_json) VALUES (?, ?)', ('drug_interpretation', json.dumps(config)))
    conn.commit()
    return conn


def _rules_conn(
    configs: list[dict],
    rules: list[tuple],
    extra_rules: list[tuple[str, str, int, str]] | None = None,
) -> sqlite3.Connection:
    conn = _algorithm_conn(configs)
    conn.execute('CREATE TABLE drug (id INTEGER PRIMARY KEY, name TEXT, alias TEXT)')
    conn.execute('CREATE TABLE feature (id INTEGER PRIMARY KEY, name TEXT, reference_id INTEGER)')
    conn.execute(
        'CREATE TABLE resistance_rule '
        '(id INTEGER PRIMARY KEY, drug_id INTEGER, feature_id INTEGER, phenotype TEXT, clinical_phenotype TEXT)'
    )
    drug_ids: dict[str, int] = {}
    feature_ids: dict[tuple[str, int], int] = {}

    def _did(name: str) -> int:
        if name not in drug_ids:
            drug_ids[name] = len(drug_ids) + 1
            conn.execute('INSERT INTO drug (id, name) VALUES (?, ?)', (drug_ids[name], name))
        return drug_ids[name]

    def _fid(name: str, ref_id: int) -> int:
        key = (name, ref_id)
        if key not in feature_ids:
            feature_ids[key] = len(feature_ids) + 1
            conn.execute('INSERT INTO feature (id, name, reference_id) VALUES (?, ?, ?)', (feature_ids[key], name, ref_id))
        return feature_ids[key]

    _fid('gag', 1)
    for rule in rules:
        conn.execute(
            'INSERT INTO resistance_rule (drug_id, feature_id, phenotype, clinical_phenotype) VALUES (?, 1, ?, ?)',
            (_did(rule[0]), rule[1], rule[2] if len(rule) > 2 else ''),
        )
    for drug_name, feature_name, ref_id, phenotype in (extra_rules or []):
        conn.execute(
            'INSERT INTO resistance_rule (drug_id, feature_id, phenotype) VALUES (?, ?, ?)',
            (_did(drug_name), _fid(feature_name, ref_id), phenotype),
        )
    conn.commit()
    return conn


def _drug_data(rank_label_counts: dict[int, dict[str, int]], hit_count: int | None = None, **extra: object) -> dict:
    rank_counts = {rank: sum(labels.values()) for rank, labels in rank_label_counts.items()}
    return {
        'rank_counts': rank_counts,
        'rank_label_counts': rank_label_counts,
        'score_total': 0.0,
        'ic50_values': [],
        'fold_ic50_values': [],
        'hit_count': hit_count if hit_count is not None else sum(rank_counts.values()),
        **extra,
    }


def _drug_table(configs: list[dict], rules: list[tuple], extra_rules: list[tuple[str, str, int, str]] | None = None) -> dict:
    result = _result_with_phenotypes([], feature_matches=_feature_matches(1))
    conn = _rules_conn(configs, rules, extra_rules=extra_rules)
    return build_report_context(result, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['drug_table']


# ── P1 & P3: Aggregation & report column headers ──────────────────────────────

class TestRankLabelAggregationAndColumns:
    @pytest.mark.parametrize(
        'phenotypes,exp_label_counts,exp_rank_counts',
        [
            (['sensitive', 'sensitive', 'resistant'], {1: {'sensitive': 2}, 5: {'resistant': 1}}, {1: 2, 5: 1}),
            (['sensitive', 'normal'], {1: {'sensitive': 1, 'normal': 1}}, {1: 2}),
        ],
    )
    def test_rank_label_counts_aggregation(self, phenotypes: list[str], exp_label_counts: dict, exp_rank_counts: dict) -> None:
        ctx = build_report_context(_result_with_phenotypes(phenotypes), similarity_high=1, similarity_moderate=0)
        row = ctx['summary']['drug_table']['rows'][0]
        assert row['rank_label_counts'] == exp_label_counts
        assert row['rank_counts'] == exp_rank_counts

    def test_column_header_uses_verbatim_and_most_frequent_label(self) -> None:
        ctx = build_report_context(_result_with_phenotypes(['sensitive', 'sensitive']), similarity_high=1, similarity_moderate=0)
        col = ctx['summary']['drug_table']['phenotype_columns'][0]
        assert col['rank'] == 1 and col['label'] == 'Sensitive' and col['badge_class'] == 'phenotype--susceptible'

        annotations = [
            AnnotatedVariant(
                variant=VariantCall(chrom='ref', pos=i + 1, ref='A', alt='G', allele_freq=0.95, depth=500),
                feature_name='gag', codon_pos=i, ref_aa='K', alt_aa='E', consequence='missense', af_bin='high',
                rule_matches=[ResistanceRule(
                    id=i, feature_name='gag', feature_id=1, drug_name=drug, drug_id=i,
                    reference_identifier='ref', position=i, reference='K', mutation='E', phenotype=pheno,
                )],
            )
            for i, (drug, pheno) in enumerate([('DrugA', 'sensitive'), ('DrugA', 'sensitive'), ('DrugB', 'normal')], start=1)
        ]
        res = make_profiling_result(
            project_name='T', organism='test', reference_name='ref', reference_length_nt=1000,
            total_variants=3, variants_in_cds=3, resistance_hits=3, annotations=annotations,
        )
        cols = build_report_context(res, similarity_high=1, similarity_moderate=0)['summary']['drug_table']['phenotype_columns']
        assert [c['label'] for c in cols] == ['Sensitive']


# ── P2: by_phenotype verbatim labels & most_frequent_label ───────────────────

class TestByPhenotypeVerbatimLabels:
    @pytest.mark.parametrize(
        'data,expected',
        [
            (_drug_data({5: {'high-level resistance': 1}}), 'high-level resistance'),
            (_drug_data({5: {'high-level resistance': 2, 'resistant': 1}}), 'high-level resistance'),
            (_drug_data({5: {'resistant': 1, 'high-level resistance': 1}}), 'high-level resistance'),
            (_drug_data({1: {'sensitive': 2}}), 'sensitive'),
            (_drug_data({-1: {'conflicting': 1}}), 'conflicting'),
            ({'rank_counts': {5: 1}, 'score_total': 0.0, 'ic50_values': [], 'fold_ic50_values': [], 'hit_count': 1}, 'resistant'),
            (_drug_data({}, hit_count=1), 'susceptible'),
            (_drug_data({}, hit_count=1, tier1_label='sensitive'), 'sensitive'),
            (_drug_data({}, hit_count=0, tier1_label='sensitive'), 'sensitive'),
        ],
    )
    def test_single_method_verbatim_labels(self, data: dict, expected: str) -> None:
        assessment, _ = compute_drug_assessment(data, [{'method': 'by_phenotype'}])
        assert assessment == expected

    def test_tie_breaking_deterministic_across_insertion_order(self) -> None:
        a, _ = compute_drug_assessment(_drug_data({5: {'resistant': 2, 'high-level resistance': 2}}), [{'method': 'by_phenotype'}])
        b, _ = compute_drug_assessment(_drug_data({5: {'high-level resistance': 2, 'resistant': 2}}), [{'method': 'by_phenotype'}])
        assert a == b == 'high-level resistance'

    @pytest.mark.parametrize(
        'data,expected_final,expected_m0,expected_m1',
        [
            (_drug_data({1: {'sensitive': 1}}, score_total=20.0), 'resistant', 'sensitive', 'resistant'),
            (_drug_data({5: {'high-level resistance': 1}}), 'high-level resistance', 'high-level resistance', 'susceptible'),
        ],
    )
    def test_mixed_methods_merge_by_rank(
        self, data: dict, expected_final: str, expected_m0: str, expected_m1: str,
    ) -> None:
        configs = [{'method': 'by_phenotype'}, {'method': 'by_score', 'thresholds': {'susceptible': 0, 'resistant': 10}}]
        final, methods = compute_drug_assessment(data, configs)
        assert final == expected_final
        assert (methods[0]['assessment'], methods[1]['assessment']) == (expected_m0, expected_m1)

    @pytest.mark.parametrize('counts,expected', [({'a': 1, 'b': 2}, 'b'), ({'b': 1, 'a': 1}, 'a'), ({}, None)])
    def test_most_frequent_label_helper(self, counts: dict[str, int], expected: str | None) -> None:
        assert most_frequent_label(counts) == expected


# ── P4 & R2: Narrative lead sentence & verbatim list sections ────────────────

class TestNarrativeLeadAndLists:
    def test_single_species_and_no_features_lead_sentences(self) -> None:
        conn = _algorithm_conn([{'name': 'drug_interpretation', 'method': 'by_phenotype'}])
        res = _result_with_phenotypes(['resistant'], feature_matches=_feature_matches(1))
        text = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['narrative']
        assert text.startswith(
            'The tested sequence information mapped to gag of <strong>test</strong> '
            'and was evaluated against known resistance-associated mutations for 1 drug.'
        )

        empty = make_profiling_result(project_name='T', organism='test', reference_name='ref', reference_length_nt=1000)
        empty_text = build_report_context(empty, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['narrative']
        assert empty_text.startswith(
            'The tested sequence information of <strong>test</strong> '
            'mapped to no profiled features and was evaluated, '
            'but no in-scope drugs were available for interpretation.'
        )

    def test_multi_species_lead_sentence(self) -> None:
        def _ref(name: str, ref_id: int, organism: str, feature_name: str, drug: str):
            rule = ResistanceRule(
                id=ref_id, feature_name=feature_name, feature_id=ref_id, drug_name=drug, drug_id=ref_id,
                reference_identifier=name, position=2, reference='K', mutation='E', phenotype='resistant',
            )
            feat = FeatureRecord(
                id=ref_id, reference_id=ref_id, name=feature_name, protein=feature_name,
                start=0, end=12, strand='+', codon_start=0, nt_sequence='ATGAAAGCTTAA',
            )
            ann = AnnotatedVariant(
                variant=VariantCall(chrom=name, pos=3, ref='A', alt='G', allele_freq=0.95, depth=500),
                feature_name=feature_name, codon_pos=2, ref_aa='K', alt_aa='E',
                consequence='missense', af_bin='high', rule_matches=[rule],
            )
            return ReferenceGroup(
                reference_name=name, reference_id=ref_id, organism=organism, reference_length_nt=1000,
                query_name=name, query_sequence='ATGAAAGCTTAA', features=[feat],
                rule_feature_names={feature_name},
                feature_matches=[FeatureMatch(
                    feature=feat, identity=1.0, cds_coverage=1.0, query_coverage=1.0,
                    query_start=0, query_end=12, strand='+', cigar='12M', cds_start=0,
                )],
            ), ann

        ref_a, ann_a = _ref('refA', 1, 'Organism A', 'gagA', 'DrugA')
        ref_b, ann_b = _ref('refB', 2, 'Organism B', 'polB', 'DrugB')
        result = ProfilingResult(
            project_name='Multi', organism='Organism A', sample_name='samp', vcf_name='in.vcf',
            total_variants=2, variants_in_cds=2, resistance_hits=2,
            annotations=[ann_a, ann_b], references=[ref_a, ref_b],
        )
        conn = _algorithm_conn([{'name': 'drug_interpretation', 'method': 'by_phenotype'}])
        ctx = build_report_context(result, similarity_high=1, similarity_moderate=0, project_conn=conn)
        assert ctx['is_multi_species'] is True
        assert ctx['summary']['narrative'].startswith(
            'The tested sequence information mapped to gagA of <strong>Organism A</strong> '
            'and polB of <strong>Organism B</strong> and was evaluated against '
            'known resistance-associated mutations'
        )

    def test_narrative_no_findings_clause_verbatim_sections_ordering_and_contradictory(self) -> None:
        conn = _algorithm_conn([{'name': 'drug_interpretation', 'method': 'by_phenotype'}])
        res = _result_with_phenotypes(
            ['sensitive', 'low-level resistance', 'high-level resistance'],
            feature_matches=_feature_matches(3),
        )
        text = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['narrative']
        assert 'The assessment found' not in text
        assert 'Drugs assessed as resistant:' not in text and 'Drugs assessed as susceptible:' not in text
        assert text.index('Drugs assessed as high-level resistance:') < text.index('Drugs assessed as low-level resistance:') < text.index('Drugs assessed as sensitive:')

        contra = _result_with_phenotypes(['contradictory'], feature_matches=_feature_matches(1))
        ctext = build_report_context(contra, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['narrative']
        assert 'Drugs assessed as contradictory:' in ctext and 'DrugA' in ctext
        assert rank_to_colour(RANK_CONTRADICTORY) in ctext


# ── F1 & F3: Database-derived tier-1 fallback labels & descriptions ──────────

class TestTier1FallbackAndDescriptions:
    @pytest.mark.parametrize(
        'configs,rules,extra_rules,exp_tier1,exp_assessment',
        [
            ([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], [('DrugA', 'sensitive')], None, 'sensitive', 'sensitive'),
            (
                [{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'sensitive': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}],
                [('DrugA', 'sensitive')], None, 'sensitive', 'sensitive',
            ),
            ([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], [('DrugA', 'susceptible')], None, 'susceptible', 'susceptible'),
            # Same-named feature on unprofiled reference does not outvote
            (
                [{'name': 'drug_interpretation', 'method': 'by_phenotype'}],
                [('DrugA', 'sensitive')], [('DrugA', 'gag', 2, 'susceptible'), ('DrugA', 'gag', 2, 'susceptible')],
                'sensitive', 'sensitive',
            ),
            # Unprofiled feature on profiled reference counts
            (
                [{'name': 'drug_interpretation', 'method': 'by_phenotype'}],
                [('DrugA', 'resistant')], [('DrugA', 'pol', 1, 'sensitive')],
                'sensitive', 'sensitive',
            ),
            # Clinical phenotype used only when phenotype is empty
            ([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], [('DrugA', '', 'sensitive')], None, 'sensitive', 'sensitive'),
            ([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], [('DrugA', 'resistant', 'sensitive')], None, None, 'susceptible'),
        ],
    )
    def test_zero_hit_drug_tier1_resolution(
        self, configs: list[dict], rules: list[tuple],
        extra_rules: list[tuple[str, str, int, str]] | None,
        exp_tier1: str | None, exp_assessment: str,
    ) -> None:
        row = _drug_table(configs, rules, extra_rules=extra_rules)['rows'][0]
        assert row['name'] == 'DrugA' and row['hit_count'] == 0
        assert row['tier1_label'] == exp_tier1
        assert row['assessment'] == exp_assessment

    def test_canonical_and_verbatim_description_wording(self) -> None:
        # Canonical DB byte-identical
        t_canon = _drug_table(
            [
                {'name': 'drug_interpretation', 'method': 'by_phenotype'},
                {'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'susceptible': 0, 'resistant': 10}},
            ],
            [('DrugA', 'susceptible')],
        )
        assert t_canon['method_labels'][0]['description'] == (
            'Highest-rank phenotype label among the drug\u2019s hits wins. '
            'Contradictory: wins over susceptible but loses to any higher-tier severity. '
            'Otherwise: Susceptible.'
        )
        assert t_canon['assessment_description'] == (
            'Final assessment: most severe result across all methods '
            '(resistant > \u2026 > potential low-level resistance > contradictory > susceptible).'
        )

        # Sensitive DB + by_score susceptible thresholds lists both
        t_mixed = _drug_table(
            [
                {'name': 'drug_interpretation', 'method': 'by_phenotype'},
                {'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'susceptible': 0, 'resistant': 10}},
            ],
            [('DrugA', 'sensitive')],
        )
        assert t_mixed['has_final_assessment'] is True
        assert t_mixed['method_labels'][0]['description'].endswith('Otherwise: Sensitive.')
        assert t_mixed['assessment_description'] == (
            'Final assessment: most severe result across all methods '
            '(resistant > \u2026 > potential low-level resistance > contradictory > sensitive or susceptible).'
        )

    def test_multi_drug_scope_inheritance_and_canonical_fallback(self) -> None:
        # Different per-drug labels list full outcome space
        t_diff = _drug_table([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], [('DrugA', 'sensitive'), ('DrugB', 'susceptible')])
        desc = t_diff['method_labels'][0]['description']
        assert 'Contradictory: wins over sensitive or susceptible' in desc
        assert desc.endswith('Otherwise: Sensitive Or Susceptible.')
        assert t_diff['assessment_description'].endswith('contradictory > sensitive or susceptible).')
        assert {r['name']: r['assessment'] for r in t_diff['rows']} == {'DrugA': 'sensitive', 'DrugB': 'susceptible'}

        # Drug without rank-1 rule inherits most frequent scope label
        t_inh = _drug_table(
            [{'name': 'drug_interpretation', 'method': 'by_phenotype'}],
            [('DrugA', 'susceptible'), ('DrugB', 'resistant'), ('DrugC', 'sensitive'), ('DrugD', 'sensitive')],
        )
        rows = {r['name']: r for r in t_inh['rows']}
        assert rows['DrugB']['tier1_label'] == 'sensitive' and rows['DrugB']['assessment'] == 'sensitive'

        # No rank-1 label anywhere -> canonical susceptible
        t_none = _drug_table([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], [('DrugA', 'resistant'), ('DrugB', 'resistant')])
        assert {r['tier1_label'] for r in t_none['rows']} == {None}
        assert {r['assessment'] for r in t_none['rows']} == {'susceptible'}
        assert t_none['method_labels'][0]['description'].endswith('Otherwise: Susceptible.')
        assert t_none['assessment_description'].endswith('contradictory > susceptible).')

    @pytest.mark.parametrize(
        'override,db_rule,expected_method_end,expected_final_end',
        [
            ({'drug': 'UnprofiledDrug', 'thresholds': {'sensitive': 0.0, 'resistant': 10.0}}, ('DrugA', 'susceptible'), 'Otherwise: Susceptible.', 'contradictory > susceptible).'),
            ({'drug': 'DrugA', 'reference': 'OTHER_REF', 'thresholds': {'sensitive': 0.0, 'resistant': 10.0}}, ('DrugA', 'susceptible'), 'Otherwise: Susceptible.', 'contradictory > susceptible).'),
            ({'drug': 'DrugA', 'reference': 'ref', 'thresholds': {'sensitive': 0.0, 'resistant': 10.0}}, ('DrugA', 'susceptible'), 'Otherwise: Susceptible.', 'contradictory > sensitive or susceptible).'),
            ({'drug': 'DrugA', 'reference': 'ref', 'thresholds': {'sensitive': 0.0, 'resistant': 10.0}}, ('DrugA', 'sensitive'), 'Otherwise: Sensitive.', 'contradictory > sensitive).'),
        ],
    )
    def test_drug_threshold_override_scoping_in_descriptions(
        self, override: dict, db_rule: tuple, expected_method_end: str, expected_final_end: str,
    ) -> None:
        configs = [
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            {'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}, 'drug_thresholds': [override]},
        ]
        table = _drug_table(configs, [db_rule])
        assert table['method_labels'][0]['description'].endswith(expected_method_end)
        assert table['assessment_description'].endswith(expected_final_end)

    def test_final_description_names_threshold_rank1_key_both_orders(self) -> None:
        configs = [
            {'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}},
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
        ]
        for order in (configs, list(reversed(configs))):
            table = _drug_table(order, [('DrugA', 'sensitive')])
            assert table['assessment_description'].endswith('contradictory > sensitive or susceptible).')
            assert table['rows'][0]['assessment'] in ('sensitive', 'susceptible')


# ── DB Error Handling ─────────────────────────────────────────────────────────

class TestTier1ResolverDbErrors:
    def test_partial_conn_without_rule_schema_keeps_canonical(self) -> None:
        conn = _algorithm_conn([{'name': 'drug_interpretation', 'method': 'by_phenotype'}])
        result = _result_with_phenotypes(['unknown'], feature_matches=_feature_matches(1))
        row = build_report_context(result, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['drug_table']['rows'][0]
        assert row['tier1_label'] is None and row['assessment'] == 'susceptible'

    def test_schema_drift_surfaces_db_error(self) -> None:
        conn = _algorithm_conn([{'name': 'drug_interpretation', 'method': 'by_phenotype'}])
        conn.execute('CREATE TABLE drug (id INTEGER PRIMARY KEY, name TEXT, alias TEXT)')
        conn.execute('CREATE TABLE feature (id INTEGER PRIMARY KEY, name TEXT, reference_id INTEGER)')
        conn.execute('CREATE TABLE resistance_rule (id INTEGER PRIMARY KEY, drug_id INTEGER, feature_id INTEGER, phenotype TEXT)')
        conn.execute("INSERT INTO feature (id, name, reference_id) VALUES (1, 'gag', 1)")
        conn.execute("INSERT INTO drug (id, name) VALUES (1, 'DrugA')")
        conn.execute("INSERT INTO resistance_rule (drug_id, feature_id, phenotype) VALUES (1, 1, 'sensitive')")
        conn.commit()
        with pytest.raises(sqlite3.OperationalError):
            build_report_context(_result_with_phenotypes([], feature_matches=_feature_matches(1)), similarity_high=1, similarity_moderate=0, project_conn=conn)
