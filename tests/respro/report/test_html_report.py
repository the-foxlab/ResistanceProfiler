"""Tests for respro.report.html (context building, tables, drug interpretation, combined states, multi-species, HTML hardening)."""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from respro.config.cli_settings import CLI_CONFIG, CliAfBinsConfig
from respro.core.phenotype_ranks import RANK_CONTRADICTORY, rank_to_colour
from respro.db.models import (
    CodonState,
    CoverageGap,
    FormulaRuleHit,
    ProfilingResult,
    Publication,
    ReferenceGroup,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
)
from respro.db.report_queries import load_feature_cards, load_in_scope_drug_names
from respro.db.schema import create_schema
from respro.report.html.formatting import _publication_url
from respro.report.html.main import build_report_context, render_html
from respro.report.html.tables import (
    build_database_hits_rows,
    build_potential_effects_rows,
)
from respro.report.non_html_exports import export_results
from tests.conftest import make_profiling_result
from tests.helpers.db_factory import make_report_db_conn as _alg_conn
from tests.helpers.models import (
    make_annotation,
    make_feature,
    make_match,
    make_rule,
    make_variant,
)


def _make_result(*, is_fasta_mode: bool = False) -> ProfilingResult:
    feat = make_feature(name='gag', protein='Gag')
    rule = make_rule(
        reference_identifier='tiny_ref', position=2, ic50='>10x',
        publications=[Publication(id=1, doi='', title='', pubmed_id='12345', raw_input='PMID:12345')],
    )
    ann = make_annotation(
        make_variant(chrom='ref', pos=3), feature_name='gag', codon_pos=2, af_bin='high',
        rule_matches=[rule],
    )
    return make_profiling_result(
        project_name='Test', organism='test', reference_name='ref', reference_length_nt=12000,
        sample_name='S1', vcf_name='test.vcf', total_variants=1, variants_in_cds=1,
        resistance_hits=1, annotations=[ann], query_sequence='ATGAAAGCTTAA',
        feature_matches=[make_match(feat)], is_fasta_mode=is_fasta_mode,
    )


def _make_multi_species_result_with_hits() -> ProfilingResult:
    feat_a = make_feature(id=1, reference_id=1, name='gagA', protein='GagA')
    feat_b = make_feature(id=2, reference_id=2, name='polB', protein='PolB')
    ann_a = make_annotation(
        make_variant(chrom='chrom_a', pos=3), feature_name='gagA', codon_pos=2, af_bin='high',
        rule_matches=[make_rule(id=1, feature_name='gagA', feature_id=1, drug_name='DrugA', drug_id=1, reference_identifier='refA', position=2)],
    )
    ann_b = make_annotation(
        make_variant(chrom='chrom_b', pos=3), feature_name='polB', codon_pos=2, af_bin='high',
        rule_matches=[make_rule(id=2, feature_name='polB', feature_id=2, drug_name='DrugB', drug_id=2, reference_identifier='refB', position=2)],
    )
    references = [
        ReferenceGroup(
            reference_name='refA', reference_id=1, organism='Organism A',
            reference_length_nt=1000, query_name='chrom_a', query_sequence='ATGAAAGCTTAA',
            features=[feat_a], rule_feature_names={'gagA'}, feature_matches=[make_match(feat_a)],
        ),
        ReferenceGroup(
            reference_name='refB', reference_id=2, organism='Organism B',
            reference_length_nt=1000, query_name='chrom_b', query_sequence='ATGAAAGCTTAA',
            features=[feat_b], rule_feature_names={'polB'}, feature_matches=[make_match(feat_b)],
        ),
    ]
    return ProfilingResult(
        project_name='Multi', organism='Organism A', sample_name='samp', vcf_name='in.vcf',
        total_variants=2, variants_in_cds=2, resistance_hits=2,
        annotations=[ann_a, ann_b], references=references,
    )


def _single_hit_result(*rules, reference_name: str = 'ref') -> ProfilingResult:
    ann = make_annotation(
        make_variant(chrom=reference_name, pos=3, depth=200),
        codon_pos=2, af_bin='high', rule_matches=list(rules),
    )
    return make_profiling_result(
        project_name='T', reference_name=reference_name, reference_length_nt=1000,
        organism='Test organism', total_variants=1, variants_in_cds=1,
        resistance_hits=1, annotations=[ann],
    )


class TestDatabaseHitsAndDrugInterpretation:
    """Database-hit counts, sorting, bibliography dedup, drug interpretation methods, thresholds, and effect_as_resistant."""

    def test_db_hit_counts_multiple_rules_and_bib_deduplication(self) -> None:
        r = _make_result()
        r.annotations[0].rule_matches[0].publications = [
            Publication(id=0, doi='', title='', pubmed_id='11111', raw_input='PMID:11111'),
            Publication(id=0, doi='', title='', pubmed_id='11111', raw_input='PMID:11111'),
            Publication(id=0, doi='', title='', pubmed_id='22222', raw_input='PMID:22222'),
        ]
        ctx = build_report_context(r, similarity_high=1, similarity_moderate=0)
        assert ctx['database_hits']['count'] == 1
        assert ctx['summary']['db_hits_summary']['single_rule_hits'] == 1
        assert len(ctx['database_hits']['bibliography']) == 2
        assert [c['num'] for c in ctx['database_hits']['rows'][0]['pub_citations']] == [1, 2]

        # Two rules on the same variant -> 2 rows and 2 single_rule_hits.
        r2 = _single_hit_result(
            make_rule(id=1, drug_name='DrugA', drug_id=1, reference_identifier='ref', position=2),
            make_rule(id=2, drug_name='DrugB', drug_id=2, reference_identifier='ref', position=2, phenotype='sensitive'),
        )
        ctx2 = build_report_context(r2, similarity_high=1, similarity_moderate=0)
        assert ctx2['database_hits']['count'] == 2
        assert ctx2['summary']['db_hits_summary']['single_rule_hits'] == 2

    def test_db_hits_phenotype_vs_clinical_fallback(self) -> None:
        r_both = _single_hit_result(
            make_rule(reference_identifier='ref', position=2, phenotype='resistant', clinical_phenotype='intermediate'),
        )
        ctx = build_report_context(r_both, similarity_high=1, similarity_moderate=0)
        metrics = {m['label']: m['value'] for m in ctx['database_hits']['rows'][0]['metrics']}
        assert metrics['Phenotype'] == 'resistant'
        assert metrics['Clinical phenotype'] == 'intermediate'
        assert ctx['summary']['drug_table']['rows'][0]['rank_counts'].get(5) == 1
        assert ctx['summary']['drug_table']['rows'][0]['rank_counts'].get(4) in (0, None)

        r_clin = _single_hit_result(
            make_rule(reference_identifier='ref', position=2, phenotype='unknown', clinical_phenotype='resistant'),
        )
        assert 'Clinical phenotype' in render_html(r_clin, similarity_high=1, similarity_moderate=0)

    def test_db_hits_sorted_by_drug_then_resistance_then_ic50(self) -> None:
        specs = [
            (21, 'DrugA', 1, 2, 'K', 'E', 'resistant', '2'),
            (22, 'DrugA', 1, 3, 'A', 'V', 'intermediate', '10'),
            (23, 'DrugB', 2, 4, 'L', 'I', 'unknown', '25'),
            (24, 'DrugB', 2, 5, 'P', 'S', 'unknown', '5'),
        ]
        anns = [
            make_annotation(
                make_variant(chrom='ref', pos=3 * i, depth=200), codon_pos=pos, ref_aa=ref, alt_aa=mut, af_bin='high',
                rule_matches=[make_rule(id=rid, drug_name=drug, drug_id=did, reference_identifier='tiny_ref', position=pos, reference=ref, mutation=mut, phenotype=phen, clinical_phenotype='unknown', ic50=ic50)],
            )
            for i, (rid, drug, did, pos, ref, mut, phen, ic50) in enumerate(specs, start=1)
        ]
        res = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000,
            total_variants=4, variants_in_cds=4, resistance_hits=4, annotations=anns,
        )
        rows = build_report_context(res, similarity_high=1, similarity_moderate=0)['database_hits']['rows']
        assert [r['drug'] for r in rows] == ['DrugA', 'DrugA', 'DrugB', 'DrugB']
        by_drug = {
            d: [{m['label']: m['value'] for m in r['metrics']} for r in rows if r['drug'] == d]
            for d in ('DrugA', 'DrugB')
        }
        assert {m['Phenotype'] for m in by_drug['DrugA']} == {'resistant', 'intermediate'}
        assert {m['IC50'] for m in by_drug['DrugB']} == {'25', '5'}

    def test_by_ic50_by_fold_ic50_and_by_phenotype_single_method_tables(self) -> None:
        # by_ic50: picks max IC50 (12 > 6 -> resistant) and adds Highest IC50 column.
        anns = [
            make_annotation(
                make_variant(chrom='ref', pos=3, depth=200), codon_pos=2, af_bin='high',
                rule_matches=[make_rule(id=1, reference_identifier='ref', position=2, phenotype='unknown', ic50='6.0')],
            ),
            make_annotation(
                make_variant(chrom='ref', pos=6, alt='T', allele_freq=0.9, depth=180), codon_pos=3,
                ref_aa='A', alt_aa='V', af_bin='high',
                rule_matches=[make_rule(id=2, reference_identifier='ref', position=3, reference='A', mutation='V', phenotype='unknown', ic50='12.0')],
            ),
        ]
        res_ic50 = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000,
            total_variants=2, variants_in_cds=2, resistance_hits=2, annotations=anns,
        )
        ic50_cfg = {'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 5.0}}
        dt = build_report_context(res_ic50, similarity_high=1, similarity_moderate=0, project_conn=_alg_conn(ic50_cfg))['summary']['drug_table']
        assert dt['has_assessment'] is True and dt['has_final_assessment'] is False
        assert dt['col_count'] == 4
        assert dt['rows'][0]['assessment'] == 'resistant'
        assert dt['rows'][0]['ic50_display'] == '12'
        assert dt['rows'][0]['method_assessments'][0]['assessment_badge_class'] == 'phenotype--resistant'
        lbl = next(ml for ml in dt['method_labels'] if ml['method'] == 'by_ic50')
        assert (lbl['value_header'], lbl['value_field']) == ('Highest IC50', 'ic50_display')

        # by_ic50 without IC50 values -> em dash.
        res_no_ic50 = _single_hit_result(make_rule(reference_identifier='ref', position=2, phenotype='resistant'))
        dt_dash = build_report_context(res_no_ic50, similarity_high=1, similarity_moderate=0, project_conn=_alg_conn(ic50_cfg))['summary']['drug_table']
        assert dt_dash['rows'][0]['ic50_display'] == '\u2014'

        # by_fold_ic50: intermediate when below resistant threshold, shows Highest Fold IC50 column.
        res_fold = _single_hit_result(make_rule(reference_identifier='ref', position=2, phenotype='unknown', fold_ic50='6.5'))
        fold_cfg = {'name': 'drug_interpretation', 'method': 'by_fold_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 5.0}}
        dt_fold = build_report_context(res_fold, similarity_high=1, similarity_moderate=0, project_conn=_alg_conn(fold_cfg))['summary']['drug_table']
        assert dt_fold['has_final_assessment'] is False and dt_fold['col_count'] == 4
        assert dt_fold['rows'][0]['assessment'] == 'intermediate'
        assert dt_fold['rows'][0]['fold_ic50_display'] == '6.5'
        assert dt_fold['rows'][0]['method_assessments'][0]['assessment_badge_class'] == 'phenotype--intermediate'
        flbl = next(ml for ml in dt_fold['method_labels'] if ml['method'] == 'by_fold_ic50')
        assert (flbl['value_header'], flbl['value_field']) == ('Highest Fold IC50', 'fold_ic50_display')

        # by_phenotype preserves database-provided label ('sensitive') with susceptible badge class.
        res_sens = _single_hit_result(make_rule(reference_identifier='ref', position=2, phenotype='sensitive'))
        dt_phen = build_report_context(res_sens, similarity_high=1, similarity_moderate=0, project_conn=_alg_conn({'name': 'drug_interpretation', 'method': 'by_phenotype'}))['summary']['drug_table']
        assert dt_phen['has_assessment'] is True and dt_phen['has_final_assessment'] is False
        assert dt_phen['col_count'] == 4
        assert [c['rank'] for c in dt_phen['phenotype_columns']] == [1]
        assert dt_phen['rows'][0]['method_assessments'][0]['assessment'] == 'sensitive'
        assert dt_phen['rows'][0]['method_assessments'][0]['assessment_badge_class'] == 'phenotype--susceptible'

    def test_multi_method_drug_interpretation_shows_final_assessment(self) -> None:
        res = _single_hit_result(make_rule(reference_identifier='ref', position=2, phenotype='resistant', ic50='8.0', fold_ic50='6.0'))
        conn = _alg_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            {'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 5.0}},
        )
        dt = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn)['summary']['drug_table']
        assert dt['has_assessment'] is True and dt['has_final_assessment'] is True
        assert len(dt['method_labels']) == 2
        assert dt['col_count'] == 7
        assert [c['rank'] for c in dt['phenotype_columns']] == [5]
        assert dt['rows'][0]['assessment'] == 'resistant'
        assert all('assessment_badge_class' in ma for ma in dt['rows'][0]['method_assessments'])

    def test_drug_thresholds_override_multi_tier_and_absence(self) -> None:
        res = _single_hit_result(make_rule(reference_identifier='ref', position=2, ic50='15.0'))
        override_conn = _alg_conn({
            'name': 'drug_interpretation', 'method': 'by_ic50',
            'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0},
            'drug_thresholds': [{'reference': 'ref', 'drug': 'DrugA', 'thresholds': {'susceptible': 0.0, 'intermediate': 2.0, 'resistant': 5.0}}],
        })
        dt = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=override_conn)['summary']['drug_table']
        assert dt['has_drug_thresholds'] is True
        ma = dt['rows'][0]['method_assessments'][0]
        assert ma['assessment'] == 'resistant'
        assert ma['resolved_thresholds'] == {'susceptible': 0.0, 'intermediate': 2.0, 'resistant': 5.0}
        assert ma['threshold_source'] == 'override (reference, drug)'
        html = render_html(res, similarity_high=1, similarity_moderate=0, project_conn=override_conn)
        assert 'Thresholds applied: susceptible=0.0, intermediate=2.0, resistant=5.0' in html
        assert 'override (reference, drug)' in html

        # Absent overrides -> no resolved fields or hover text.
        plain_conn = _alg_conn({'name': 'drug_interpretation', 'method': 'by_phenotype'})
        dt_plain = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=plain_conn)['summary']['drug_table']
        assert dt_plain['has_drug_thresholds'] is False
        assert 'resolved_thresholds' not in dt_plain['rows'][0]['method_assessments'][0]
        assert 'threshold_source' not in dt_plain['rows'][0]['method_assessments'][0]
        html_plain = render_html(res, similarity_high=1, similarity_moderate=0, project_conn=plain_conn)
        assert 'Thresholds applied:' not in html_plain and 'override (reference, drug)' not in html_plain

        # Multi-tier override labels preserved verbatim without collapse.
        res_tier = _single_hit_result(make_rule(reference_identifier='ref', position=2, ic50='3.0'))
        override = {'reference': 'ref', 'drug': 'DrugA', 'thresholds': {'susceptible': 0, 'low-level resistance': 1, 'resistant': 2}}
        tier_conn = _alg_conn({
            'name': 'drug_interpretation', 'method': 'by_ic50',
            'thresholds': {'susceptible': 0.0, 'low-level resistance': 1.0, 'resistant': 2.0},
            'drug_thresholds': [override],
        })
        ctx_tier = build_report_context(res_tier, similarity_high=1, similarity_moderate=0, project_conn=tier_conn)
        assert ctx_tier['summary']['drug_table']['rows'][0]['method_assessments'][0]['resolved_thresholds'] == override['thresholds']
        html_tier = render_html(res_tier, similarity_high=1, similarity_moderate=0, project_conn=tier_conn)
        assert 'Thresholds applied: susceptible=0, low-level resistance=1, resistant=2.' in html_tier
        assert 'intermediate=' not in html_tier

    def test_drug_thresholds_multi_reference_selection_is_deterministic(self) -> None:
        feat_a = make_feature(id=1, reference_id=1, name='gagA', protein='GagA')
        feat_b = make_feature(id=2, reference_id=2, name='polB', protein='PolB')
        ann_a = make_annotation(
            make_variant(chrom='chrom_a', pos=3), feature_name='gagA', codon_pos=2, af_bin='high',
            rule_matches=[make_rule(id=1, feature_name='gagA', feature_id=1, drug_name='DrugA', reference_identifier='refA', position=2, ic50='6.0')],
        )
        ann_b = make_annotation(
            make_variant(chrom='chrom_b', pos=3), feature_name='polB', codon_pos=2, af_bin='high',
            rule_matches=[make_rule(id=2, feature_name='polB', feature_id=2, drug_name='DrugA', reference_identifier='refB', position=2, ic50='6.0')],
        )
        # Insert refB first to ensure deterministic sorted selection picks refA's override.
        result = ProfilingResult(
            project_name='Multi', organism='Organism A', sample_name='samp', vcf_name='in.vcf',
            total_variants=2, variants_in_cds=2, resistance_hits=2, annotations=[ann_b, ann_a],
            references=[
                ReferenceGroup(reference_name='refB', reference_id=2, organism='Organism B', reference_length_nt=1000, query_name='chrom_b', query_sequence='ATGAAAGCTTAA', features=[feat_b], rule_feature_names={'polB'}, feature_matches=[make_match(feat_b)]),
                ReferenceGroup(reference_name='refA', reference_id=1, organism='Organism A', reference_length_nt=1000, query_name='chrom_a', query_sequence='ATGAAAGCTTAA', features=[feat_a], rule_feature_names={'gagA'}, feature_matches=[make_match(feat_a)]),
            ],
        )
        conn = _alg_conn({
            'name': 'drug_interpretation', 'method': 'by_ic50',
            'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0},
            'drug_thresholds': [{'reference': 'refA', 'drug': 'DrugA', 'thresholds': {'susceptible': 0.0, 'intermediate': 2.0, 'resistant': 5.0}}],
        })
        ctx = build_report_context(result, similarity_high=1, similarity_moderate=0, project_conn=conn, features=[feat_b, feat_a])
        row = next(r for r in ctx['summary']['drug_table']['rows'] if r['name'] == 'DrugA')
        ma = row['method_assessments'][0]
        assert ma['assessment'] == 'resistant'
        assert ma['threshold_source'] == 'override (reference, drug)'
        assert ma['resolved_thresholds'] == {'susceptible': 0.0, 'intermediate': 2.0, 'resistant': 5.0}

    def test_drug_alias_rendered_from_drug_table(self) -> None:
        conn = _alg_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            extra_sql=[
                ('CREATE TABLE drug (name TEXT, alias TEXT)', ()),
                ("INSERT INTO drug (name, alias) VALUES ('DrugA', 'DRA')", ()),
            ],
        )
        ctx = build_report_context(_make_result(), similarity_high=1, similarity_moderate=0, project_conn=conn)
        assert ctx['summary']['drug_table']['rows'][0]['name'] == 'DrugA (DRA)'
        assert ctx['summary']['drug_table']['rows'][0]['summary_name'] == 'DRA'
        assert 'DRA' in ctx['summary']['narrative']

    @pytest.mark.parametrize(
        ('ref_name', 'consequence', 'rule_effects', 'has_known_phenotypes', 'expected_comment'),
        [
            pytest.param('NC_001806', 'frameshift', ['frameshift'], True, 'frameshift interpreted as resistant by metadata algorithm (UL23, NC_001806).', id='frameshift_matches'),
            pytest.param('NC_001806.2', 'frameshift', ['frameshift'], True, 'frameshift interpreted as resistant by metadata algorithm (UL23, NC_001806.2).', id='accession_without_version'),
            pytest.param('NC_001806', 'frameshift', ['frameshift'], False, None, id='no_known_phenotypes'),
            pytest.param('NC_001806', 'missense', ['frameshift', 'stop_gained'], True, None, id='non_matching_consequence'),
            pytest.param('NC_001999', 'frameshift', ['frameshift'], True, None, id='reference_mismatch'),
            pytest.param('NC_001806', 'stop_gained', ['stop_gained'], True, 'premature stop interpreted as resistant by metadata algorithm (UL23, NC_001806).', id='stop_gained_matches'),
            pytest.param('NC_001806', 'deletion', ['frameshift', 'deletion'], True, 'in-frame deletion interpreted as resistant by metadata algorithm (UL23, NC_001806).', id='multiple_effects_match'),
        ],
    )
    def test_effect_as_resistant_matrix(
        self,
        ref_name: str,
        consequence: str,
        rule_effects: list[str],
        has_known_phenotypes: bool,
        expected_comment: str | None,
    ) -> None:
        ann = make_annotation(
            make_variant(chrom=ref_name, pos=18, ref='C', alt='CA', depth=200),
            feature_name='UL23', codon_pos=6, ref_aa='P', alt_aa='PfsX', consequence=consequence, af_bin='high',
        )
        result = make_profiling_result(
            project_name='T', reference_name=ref_name, reference_length_nt=1000,
            total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann],
        )
        extra_sql = [
            ('CREATE TABLE resistance_rule (phenotype TEXT, clinical_phenotype TEXT)', ()),
            ('CREATE TABLE resistance_formula_rule (phenotype TEXT, clinical_phenotype TEXT)', ()),
        ]
        if has_known_phenotypes:
            extra_sql.append(('INSERT INTO resistance_rule (phenotype, clinical_phenotype) VALUES (?, ?)', ('resistant', 'unknown')))
        conn = _alg_conn(
            {'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': rule_effects, 'reference': 'NC_001806', 'drug': 'Aciclovir'}]},
            extra_sql=extra_sql,
        )
        ctx = build_report_context(result, similarity_high=1, similarity_moderate=0, project_conn=conn)
        metadata_row = next(
            (r for r in ctx['database_hits']['rows'] if r['drug_key'] == 'Aciclovir' and r['source'] == 'Metadata algorithm'),
            None,
        )
        if expected_comment is None:
            assert metadata_row is None
        else:
            assert metadata_row is not None
            assert expected_comment in metadata_row['comment']
            acv_row = next(r for r in ctx['summary']['drug_table']['rows'] if r['name'] == 'Aciclovir')
            assert acv_row['assessment'] == ''

    def test_case_insensitive_effect_as_resistant_and_in_scope_drugs(self, tmp_path: Path) -> None:
        conn = create_schema(tmp_path / 'ear.db')
        try:
            conn.execute("INSERT INTO project (name, schema_version) VALUES ('p', 15)")
            conn.execute("INSERT INTO reference (project_id, name, length) VALUES (1, 'r1', 30)")
            conn.execute(
                "INSERT INTO feature (reference_id, name, protein, protein_id, start, end, strand, nt_sequence) "
                "VALUES (1, 'gag', 'Gag', 'NP_0001.1', 0, 30, '+', ?)",
                ('ATG' * 10,),
            )
            for d in ('aciclovir', '__formula_component__', 'foscarnet'):
                conn.execute('INSERT INTO drug (project_id, name) VALUES (1, ?)', (d,))
            conn.execute("INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation, phenotype) VALUES (1, 1, 1, 'K', 'E', 'resistant')")
            conn.execute("INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation, phenotype) VALUES (1, 2, 2, 'A', 'V', 'resistant')")
            conn.execute("INSERT INTO resistance_formula_rule (drug_id, formula_id, normalized_expression, phenotype) VALUES (3, 'F1', 'M1', 'resistant')")
            conn.execute('INSERT INTO resistance_formula_rule_member (formula_rule_id, rule_id) VALUES (1, 2)')
            conn.execute("INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) VALUES (1, 'drug_interpretation', ?)", (json.dumps({'name': 'drug_interpretation', 'method': 'by_phenotype'}),))
            conn.execute("INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) VALUES (1, 'effect_as_resistant', ?)", (json.dumps({'name': 'effect_as_resistant', 'rules': [{'feature': 'gag', 'reference': 'r1', 'drug': 'Aciclovir', 'effect': ['frameshift']}]}),))
            conn.commit()

            in_scope = load_in_scope_drug_names(conn, {1})
            assert 'aciclovir' in in_scope and 'foscarnet' in in_scope
            assert '__formula_component__' not in in_scope

            gag = make_feature(name='gag', protein='Gag', nt_sequence='ATG' * 10)
            fs_ann = make_annotation(make_variant(chrom='r1', pos=3, ref='A', alt='AT', allele_freq=0.9, depth=0), feature_name='gag', codon_pos=1, ref_aa='K', alt_aa='KfsX', consequence='frameshift', af_bin='high')
            res = ProfilingResult(
                project_name='p', sample_name='s', vcf_name='s.vcf', annotations=[fs_ann],
                references=[ReferenceGroup(reference_id=1, reference_name='r1', organism='Virus', reference_length_nt=30, query_name='r1', query_sequence='ATG' * 10, features=[gag], feature_matches=[make_match(gag)])],
            )
            ctx = build_report_context(res, features=[gag], similarity_high=1, similarity_moderate=0, project_conn=conn)
            assert any(r['source'] == 'Metadata algorithm' and r['drug_key'] == 'Aciclovir' for r in ctx['database_hits']['rows'])
            by_drug = {r['name'].lower(): r for r in ctx['summary']['drug_table']['rows']}
            assert by_drug['aciclovir']['assessment'] == 'resistant'
        finally:
            conn.close()

    def test_contradictory_drug_narrative_alone_and_with_resistant_drug(self) -> None:
        conn = _alg_conn({'name': 'drug_interpretation', 'method': 'by_phenotype'})
        res_only = _single_hit_result(make_rule(reference_identifier='tiny_ref', position=2, phenotype='contradictory'))
        ctx_only = build_report_context(res_only, similarity_high=1, similarity_moderate=0, project_conn=conn)
        assert ctx_only['summary']['drug_table']['rows'][0]['assessment'] == 'contradictory'
        text = ctx_only['summary']['narrative']
        assert 'contradictory evidence for 1 drug' not in text
        assert 'Drugs assessed as contradictory:' in text and 'DrugA' in text
        assert rank_to_colour(RANK_CONTRADICTORY) in text

        res_both = _single_hit_result(
            make_rule(id=1, drug_name='DrugA', drug_id=1, reference_identifier='tiny_ref', position=2, phenotype='resistant'),
            make_rule(id=2, drug_name='DrugB', drug_id=2, reference_identifier='tiny_ref', position=2, phenotype='contradictory'),
        )
        ctx_both = build_report_context(res_both, similarity_high=1, similarity_moderate=0, project_conn=conn)
        rows = {r['summary_name']: r for r in ctx_both['summary']['drug_table']['rows']}
        assert rows['DrugA']['assessment'] == 'resistant'
        assert rows['DrugB']['assessment'] == 'contradictory'
        assert 'Drugs assessed as resistant' in ctx_both['summary']['narrative']
        assert 'Drugs assessed as contradictory:' in ctx_both['summary']['narrative']
        assert 'DrugB' in ctx_both['summary']['narrative']

    def test_formula_hit_member_alt_resolution_in_database_hits(self) -> None:
        ann_regen = make_annotation(
            make_variant(chrom='r', pos=30, ref='G', alt='A', allele_freq=0.9, depth=0),
            feature_name='pol', codon_pos=10, ref_aa='E', alt_aa='K',
            combined_states=[CodonState(alt_codon='CAA', alt_aa='Q', lower=0.85, upper=0.9, forced_fraction=0.94, accepted=True, member_indices=(0,))],
        )
        rs_regen = ResistanceRuleSet(
            id=1, drug_name='DrugCombo', drug_id=1, phenotype='resistant',
            members=[ResistanceRuleSetMember(id=1, rule_set_id=1, feature_name='pol', feature_id=1, reference_identifier='r', position=10, reference='E', mutation='Q', external_id='M1')],
        )
        hit_regen = FormulaRuleHit(rule_set=rs_regen, matched_variants=[ann_regen], matched_member_ids=['M1'], frechet_lower=0.85)

        rule_m1 = make_rule(id=11, feature_name='pol', drug_name='__formula_component__', drug_id=2, external_id='M1', reference_identifier='r', position=10, reference='E', mutation='K', is_internal_formula_component=True)
        rule_m2 = make_rule(id=12, feature_name='pol', drug_name='__formula_component__', drug_id=2, external_id='M2', reference_identifier='r', position=10, reference='E', mutation='Q', is_internal_formula_component=True)
        ann_shared = make_annotation(
            make_variant(chrom='r', pos=30, ref='G', alt='A', allele_freq=0.9, depth=0),
            feature_name='pol', codon_pos=10, ref_aa='E', alt_aa='K',
            rule_matches=[rule_m1, rule_m2], rule_effect_alt={11: 'K', 12: 'Q'},
        )
        rs_shared = ResistanceRuleSet(
            id=2, drug_name='DrugPair', drug_id=2, phenotype='resistant',
            members=[
                ResistanceRuleSetMember(id=1, rule_set_id=2, feature_name='pol', feature_id=1, reference_identifier='r', position=10, reference='E', mutation='K', external_id='M1'),
                ResistanceRuleSetMember(id=2, rule_set_id=2, feature_name='pol', feature_id=1, reference_identifier='r', position=10, reference='E', mutation='Q', external_id='M2'),
            ],
        )
        hit_shared = FormulaRuleHit(rule_set=rs_shared, matched_variants=[ann_shared, ann_shared], matched_member_ids=['M1', 'M2'], frechet_lower=0.8)
        res = ProfilingResult(project_name='p', sample_name='s', vcf_name='s.vcf', annotations=[ann_regen, ann_shared], formula_hits=[hit_regen, hit_shared])
        by_drug = {r['drug_key']: r['mutation_groups'][0]['muts'] for r in build_database_hits_rows(res)['rows']}
        assert by_drug == {'DrugCombo': ['E11Q'], 'DrugPair': ['E11K', 'E11Q']}


class TestSimilarityAndPotentialEffects:
    """Similarity entry counts, clinical phenotype column visibility, and indel vs SNP filtering."""

    def test_similarity_counts_and_phenotype_metrics(self) -> None:
        ann = make_annotation(make_variant(chrom='ref', pos=6, alt='T', allele_freq=0.5, depth=100), codon_pos=5, ref_aa='L', alt_aa='V', af_bin='high')
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann])
        r_a = make_rule(id=10, drug_name='DrugA', drug_id=1, reference_identifier='ref', position=5, reference='L', mutation='I', phenotype='resistant', clinical_phenotype='intermediate')
        r_b = make_rule(id=11, drug_name='DrugB', drug_id=2, reference_identifier='ref', position=5, reference='L', mutation='I', phenotype='intermediate')
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0, rules=[r_a, r_b])
        assert ctx['similarity_entries']['count'] == 2
        assert len(ctx['similarity_entries']['rows']) == 2
        metrics = {m['label']: m['value'] for m in ctx['similarity_entries']['rows'][0]['metrics']}
        assert metrics['Phenotype'] == 'resistant' and metrics['Clinical phenotype'] == 'intermediate'

    def test_similarity_clinical_phenotype_column_visibility(self) -> None:
        ann = make_annotation(make_variant(chrom='ref', pos=6, alt='T', allele_freq=0.5, depth=100), codon_pos=5, ref_aa='L', alt_aa='V', af_bin='high')
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann])

        # Visible when similarity rule has clinical_phenotype.
        r_clin = make_rule(id=10, reference_identifier='ref', position=5, reference='L', mutation='I', phenotype='unknown', clinical_phenotype='resistant')
        html_clin = render_html(res, similarity_high=1, similarity_moderate=0, rules=[r_clin])
        assert 'Clinical phenotype' in html_clin and 'section-similarity' in html_clin

        # Hidden when all rules have unknown phenotype & clinical_phenotype.
        r_unk = make_rule(id=10, reference_identifier='ref', position=5, reference='L', mutation='I', phenotype='unknown')
        ctx_unk = build_report_context(res, similarity_high=1, similarity_moderate=0, rules=[r_unk])
        assert ctx_unk['similarity_entries']['has_phenotype_metrics'] is False
        assert ctx_unk['similarity_entries']['has_clinical_phenotype_metrics'] is False
        assert 'Phenotype / Clinical phenotype' not in render_html(res, similarity_high=1, similarity_moderate=0, rules=[r_unk])

        # Shown in similarity section when db_hits carry clinical_phenotype even if similarity rules are unknown.
        r_hit = make_rule(id=1, reference_identifier='ref', position=2, phenotype='resistant', clinical_phenotype='resistant')
        ann_hit = make_annotation(make_variant(chrom='ref', pos=3, depth=300), codon_pos=2, af_bin='high', rule_matches=[r_hit])
        r_sim = make_rule(id=2, reference_identifier='ref', position=5, reference='L', mutation='I', phenotype='resistant')
        res_both = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=2, variants_in_cds=2, resistance_hits=1, annotations=[ann_hit, ann])
        html_both = render_html(res_both, similarity_high=1, similarity_moderate=0, rules=[r_hit, r_sim])
        sim_start = html_both.find('section-similarity')
        assert sim_start != -1 and 'Clinical phenotype' in html_both[sim_start:]

    @pytest.mark.parametrize(
        ('mutation', 'expected_len'),
        [pytest.param('E', 0, id='excludes_snp_rule_for_indel'), pytest.param('K3KG', 1, id='keeps_indel_rule_for_indel')],
    )
    def test_potential_effects_indel_vs_snp_rule_filtering(self, mutation: str, expected_len: int) -> None:
        ann = make_annotation(make_variant(chrom='ref', pos=10, alt='AGGG', allele_freq=0.8, depth=120), codon_pos=2, ref_aa='K', alt_aa='KG', consequence='insertion')
        res = make_profiling_result(project_name='Test', organism='test', reference_name='ref', reference_length_nt=12000, sample_name='S1', vcf_name='test.vcf', total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann])
        rule = make_rule(reference_identifier='tiny_ref', position=2, mutation=mutation)
        rows = build_potential_effects_rows(res, rules=[rule], similarity_high=1, similarity_moderate=0)['rows']
        assert len(rows) == expected_len
        if expected_len:
            assert rows[0]['drug'] == 'DrugA' and rows[0]['similarity'] == 'moderate'


class TestCombinedStatesAndFreqLabels:
    """Combined-codon AA effects, row flags, colspan parity, formula sibling tags, and freq_method tags."""

    @staticmethod
    def _aag_result() -> ProfilingResult:
        rule_i = make_rule(id=10, feature_name='testf', drug_name='DrugI', drug_id=1, reference_identifier='ref', position=1, reference='K', mutation='I')
        rule_m = make_rule(id=20, feature_name='testf', drug_name='DrugM', drug_id=2, reference_identifier='ref', position=1, reference='K', mutation='M')
        feat = make_feature(name='testf', protein='TestF', nt_sequence='ATGAAGAAA')
        a_row = make_annotation(
            make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='high',
            is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.5,
            combined_states=[
                CodonState(alt_codon='ATT', alt_aa='I', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1)),
                CodonState(alt_codon='ATG', alt_aa='M', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0,)),
            ],
            rule_matches=[rule_i, rule_m], rule_effect_aa_freq={10: 0.5, 20: 0.5}, rule_effect_alt={10: 'I', 20: 'M'},
        )
        g_row = make_annotation(
            make_variant(chrom='ref', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATT', ref_aa='K', alt_aa='I', af_bin='intermediate',
            is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.5,
            rule_matches=[rule_i], rule_effect_aa_freq={10: 0.5}, rule_effect_alt={10: 'I'},
        )
        return make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000, sample_name='S1', vcf_name='test.vcf',
            total_variants=2, variants_in_cds=2, resistance_hits=3, annotations=[a_row, g_row],
            query_sequence='ATGAAGAAA', feature_matches=[make_match(feat)],
        )

    def test_combined_codon_context_flags_effects_and_db_hit_af_bin(self) -> None:
        ctx = build_report_context(self._aag_result(), similarity_high=1, similarity_moderate=0)
        assert ctx['all_mutations']['has_combinatorial'] is True
        rows = ctx['all_mutations']['rows']
        a_row = next(r for r in rows if r['aa_change'] == 'K2M')
        g_row = next(r for r in rows if r['aa_change'] == 'K2I')
        assert 'K2M | 0.5 |' in a_row['aa_effects'] and 'K2I | 0.5 |' in a_row['aa_effects']
        assert a_row['aa_effects'].count('K2M') == 1
        assert g_row['aa_effects'] == 'K2I | 0.5 | observed'
        assert a_row['variant_freq'] == 1.0 and g_row['variant_freq'] == 0.5
        for row in (a_row, g_row):
            assert row['is_combined_codon_event'] is True and row['combined_member_count'] == 2
            assert 'is_combined_codon_first' not in row and 'is_combined_codon_last' not in row

        drug_i = next(r for r in ctx['database_hits']['rows'] if r['drug_key'] == 'DrugI' and any('K2I' in str(g['muts']) for g in r['mutation_groups']))
        assert drug_i['af_bin'] == 'intermediate'

        # Single-SNP baseline: has_combinatorial False and single effect only.
        ctx_single = build_report_context(_make_result(), similarity_high=1, similarity_moderate=0)
        assert ctx_single['all_mutations']['has_combinatorial'] is False
        assert 'K3E | 0.95 | observed' in ctx_single['all_mutations']['rows'][0]['aa_effects']
        assert ';' not in ctx_single['all_mutations']['rows'][0]['aa_effects']

    def test_combined_codon_html_rendering_and_colspan_parity(self) -> None:
        html_comb = render_html(self._aag_result(), similarity_high=1, similarity_moderate=0)
        assert 'AA effects' in html_comb and 'Combinatorial AA effects' not in html_comb
        assert 'Combined SNP codon' in html_comb and 'combined-codon-yes' in html_comb
        assert 'mutation-row--combined' in html_comb
        assert 'mutation-row--combined--first' not in html_comb and 'mutation-row--combined--last' not in html_comb
        assert 'K2I | 0.5 |' in html_comb and 'K2M | 0.5 |' in html_comb
        assert 'Variant frequency' in html_comb and 'nucleotide frequency' in html_comb and 'amino-acid frequency' in html_comb

        html_single = render_html(_make_result(), similarity_high=1, similarity_moderate=0)
        single_table = re.search(r'<table class="mutation-table">.*?</table>', html_single, re.DOTALL).group(0)
        assert 'mutation-row--combined' not in single_table
        assert 'combined-codon-yes' not in single_table
        assert 'Combined SNP codon' not in single_table

        for html in (html_comb, html_single):
            table = re.search(r'<table class="mutation-table">.*?</table>', html, re.DOTALL).group(0)
            thead = re.search(r'<thead>.*?</thead>', table, re.DOTALL).group(0)
            th_count = len(re.findall(r'<th[ >]', thead))
            col = re.search(r'mutation-alignment-row.*?colspan="(\d+)"', table, re.DOTALL)
            assert col is not None and int(col.group(1)) == th_count

    def test_database_hits_show_combined_state_aa_not_single(self) -> None:
        rule_i = make_rule(id=10, feature_name='testf', drug_name='DrugI', reference_identifier='ref', position=1, reference='K', mutation='I')
        feat = make_feature(name='testf', protein='TestF', nt_sequence='ATGAAGAAA')
        ann = make_annotation(
            make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='high',
            is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.5,
            combined_states=[CodonState(alt_codon='ATT', alt_aa='I', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1))],
            rule_matches=[rule_i], rule_effect_aa_freq={10: 0.5}, rule_effect_alt={10: 'I'},
        )
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=1, variants_in_cds=1, resistance_hits=1, annotations=[ann], query_sequence='ATGAAGAAA', feature_matches=[make_match(feat)])
        hit = next(r for r in build_report_context(res, similarity_high=1, similarity_moderate=0)['database_hits']['rows'] if r['drug_key'] == 'DrugI')
        muts = [m for g in hit['mutation_groups'] for m in g['muts']]
        assert 'K2I' in muts and 'K2M' not in muts

    @pytest.mark.parametrize(
        ('state_codon', 'state_aa', 'expected_consequence'),
        [pytest.param('GGA', 'G', 'missense', id='nonsyn_state_promotes'), pytest.param('GCG', 'A', 'synonymous', id='syn_state_stays_synonymous')],
    )
    def test_combined_member_synonymous_single_display_consequence(
        self, state_codon: str, state_aa: str, expected_consequence: str,
    ) -> None:
        ann = make_annotation(
            make_variant(chrom='ref', pos=4, ref='A', alt='G', allele_freq=0.9, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='GCA', alt_codon='GCG', ref_aa='A', alt_aa='A',
            consequence='synonymous', af_bin='high', is_combined_codon_event=True, combined_member_count=2,
            single_exchange_aa_freq=0.0,
            combined_states=[CodonState(alt_codon=state_codon, alt_aa=state_aa, lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1))],
        )
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann], query_sequence='ATGAAGAAA')
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0)
        assert ctx['all_mutations']['rows'][0]['consequence'] == expected_consequence
        assert ann.consequence == 'synonymous'

    def test_formula_tag_propagates_to_siblings_within_ref_only(self) -> None:
        state = [CodonState(alt_codon='ATT', alt_aa='I', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1))]
        m_a = make_annotation(make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100), feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='high', is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.5, combined_states=state)
        m_b = make_annotation(make_variant(chrom='ref', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100), feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATT', ref_aa='K', alt_aa='I', af_bin='intermediate', is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.5)
        rs = ResistanceRuleSet(
            id=10, drug_name='DrugX', drug_id=1, phenotype='resistant', group_name='FR1', logic_expression='R1 AND R2',
            members=[
                ResistanceRuleSetMember(id=1, rule_set_id=10, feature_name='testf', feature_id=1, reference_identifier='ref', position=1, reference='K', mutation='M', external_id='R1'),
                ResistanceRuleSetMember(id=2, rule_set_id=10, feature_name='testf', feature_id=1, reference_identifier='ref', position=1, reference='K', mutation='I', external_id='R2'),
            ],
        )
        res_same = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=2, variants_in_cds=2, resistance_hits=0, annotations=[m_a, m_b], query_sequence='ATGAAGAAA', formula_hits=[FormulaRuleHit(rule_set=rs, matched_variants=[m_a], matched_member_ids=['R1'])])
        assert all(r['is_formula_hit'] for r in build_report_context(res_same, similarity_high=1, similarity_moderate=0)['all_mutations']['rows'])

        # Cross-reference isolation: same (feature_name, codon_pos) on chrom_b must not be tagged.
        ref1_m = dataclasses.replace(m_a, variant=make_variant(chrom='chrom_a', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100))
        ref2_m = dataclasses.replace(m_a, variant=make_variant(chrom='chrom_b', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100))
        res_multi = ProfilingResult(
            project_name='T', organism='Organism A', sample_name='S1', vcf_name='test.vcf',
            total_variants=2, variants_in_cds=2, resistance_hits=0, annotations=[ref1_m, ref2_m],
            formula_hits=[FormulaRuleHit(rule_set=rs, matched_variants=[ref1_m], matched_member_ids=['R1'])],
            references=[
                ReferenceGroup(reference_name='refA', reference_id=1, organism='Organism A', reference_length_nt=1000, query_name='chrom_a', query_sequence='ATGAAGAAA', rule_feature_names={'testf'}),
                ReferenceGroup(reference_name='refB', reference_id=2, organism='Organism A', reference_length_nt=1000, query_name='chrom_b', query_sequence='ATGAAGAAA', rule_feature_names={'testf'}),
            ],
        )
        by_ref = {r['reference_name']: r for r in build_report_context(res_multi, similarity_high=1, similarity_moderate=0)['all_mutations']['rows']}
        assert by_ref['refA']['is_formula_hit'] is True and by_ref['refB']['is_formula_hit'] is False

    def test_similarity_uses_combined_states_lower_for_binning(self) -> None:
        r_i = make_rule(id=10, feature_name='testf', drug_name='DrugI', drug_id=1, reference_identifier='ref', position=1, reference='K', mutation='I')
        r_m = make_rule(id=20, feature_name='testf', drug_name='DrugM', drug_id=2, reference_identifier='ref', position=1, reference='K', mutation='M')
        ann = make_annotation(
            make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='high',
            is_combined_codon_event=True, combined_member_count=2,
            combined_states=[
                CodonState(alt_codon='ATT', alt_aa='I', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1)),
                CodonState(alt_codon='ATG', alt_aa='M', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0,)),
            ],
        )
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann])
        sim_rows = build_report_context(res, similarity_high=1, similarity_moderate=0, rules=[r_i, r_m])['similarity_entries']['rows']
        # Only cross-comparisons (K2I vs K2M, K2M vs K2I); identical AA exchanges are excluded.
        assert {(r['mutation'], r['rule_change']) for r in sim_rows} == {('K2I', 'K2M'), ('K2M', 'K2I')}
        assert all(r['af_bin'] == 'intermediate' for r in sim_rows)

    def test_similarity_excludes_combined_codon_sibling_hits_and_keeps_novel_states(self) -> None:
        # Promoted 3-SNP combined codon (e.g. N300G): only sibling 1 holds rule_matches after deduplication.
        r_g = make_rule(id=134, feature_name='UL27', drug_name='GCV', drug_id=1, reference_identifier='ref', position=299, reference='N', mutation='G', phenotype='sensitive')
        siblings = [
            make_annotation(
                make_variant(chrom='ref', pos=33757 + i, ref='A', alt='G', allele_freq=1.0, depth=100),
                feature_name='UL27', codon_pos=299, ref_codon='AAT', alt_codon='GGC', ref_aa='N', alt_aa='G', af_bin='high',
                is_combined_codon_event=True, combined_member_count=3, single_exchange_aa_freq=1.0,
                rule_matches=[r_g] if i == 0 else [], rule_effect_aa_freq={134: 1.0} if i == 0 else {}, rule_effect_alt={134: 'G'} if i == 0 else {},
            )
            for i in range(3)
        ]
        res_promoted = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=40000, total_variants=3, variants_in_cds=3, resistance_hits=1, annotations=siblings)
        assert build_potential_effects_rows(res_promoted, rules=[r_g], similarity_high=1, similarity_moderate=0)['rows'] == []

        # Partial-overlap combined codon: sibling 1 holds the K2I DB hit; sibling 2 also carries novel K2N.
        r_i = make_rule(id=10, feature_name='testf', drug_name='DrugI', drug_id=1, reference_identifier='ref', position=1, reference='K', mutation='I')
        m1 = make_annotation(
            make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=0.5, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='intermediate',
            is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.0,
            combined_states=[CodonState(alt_codon='ATT', alt_aa='I', lower=0.4, upper=0.5, forced_fraction=0.8, accepted=True, member_indices=(0, 1))],
            rule_matches=[r_i], rule_effect_aa_freq={10: 0.4}, rule_effect_alt={10: 'I'},
        )
        m2 = make_annotation(
            make_variant(chrom='ref', pos=5, ref='G', alt='T', allele_freq=0.9, depth=100),
            feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='AAT', ref_aa='K', alt_aa='N', af_bin='high',
            is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=0.4,
            combined_states=[
                CodonState(alt_codon='ATT', alt_aa='I', lower=0.4, upper=0.5, forced_fraction=0.8, accepted=True, member_indices=(0, 1)),
                CodonState(alt_codon='AAT', alt_aa='N', lower=0.4, upper=0.5, forced_fraction=0.8, accepted=True, member_indices=(1,)),
            ],
        )
        res_partial = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=2, variants_in_cds=2, resistance_hits=1, annotations=[m1, m2])
        rows = build_potential_effects_rows(res_partial, rules=[r_i], similarity_high=1, similarity_moderate=0)['rows']
        assert [(r['mutation'], r['rule_change']) for r in rows] == [('K2N', 'K2I')]

    @pytest.mark.parametrize(
        ('freq_method', 'freq', 'expected_tag'),
        [
            pytest.param('estimated', 0.6, 'K20M | 0.6 | lower bound', id='estimated_lower_bound'),
            pytest.param('observed', 0.7, 'K20M | 0.7 | observed', id='observed_explicit'),
            pytest.param(None, 0.6, '| observed', id='default_observed'),
        ],
    )
    def test_freq_method_labels_and_legend_without_frechet(
        self, freq_method: str | None, freq: float, expected_tag: str,
    ) -> None:
        feat = make_feature(name='testf', protein='TestF', nt_sequence='AAA' * 20)
        kw = {} if freq_method is None else {'freq_method': freq_method}
        ann = make_annotation(
            make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=0.9, depth=100),
            feature_name='testf', codon_pos=19, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='high',
            is_combined_codon_event=True, combined_member_count=2, single_exchange_aa_freq=freq,
            combined_states=[CodonState(alt_codon='ATG', alt_aa='M', lower=freq, upper=freq, forced_fraction=1.0, accepted=True, member_indices=(0, 1))],
            **kw,
        )
        res = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000, sample_name='S1', vcf_name='test.vcf',
            total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann],
            query_sequence='AAA' * 20, feature_matches=[make_match(feat)],
        )
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0)
        assert expected_tag in ctx['all_mutations']['rows'][0]['aa_effects']
        if freq_method == 'estimated':
            html = render_html(res, similarity_high=1, similarity_moderate=0)
            assert 'K20M | 0.6 | lower bound' in html
            assert 'observed' in html.lower() and 'lower bound' in html.lower()
            assert 'Fréchet' not in html and 'Frechet' not in html


class TestMultiSpeciesUserRefAndMatPeptides:
    """Multi-species headers/columns/cards/badges, user-ref NT columns, and mat_peptide display_name."""

    @pytest.mark.parametrize(
        ('organisms', 'ref_names', 'exp_multi', 'expected_terms'),
        [
            pytest.param(['Human alphaherpesvirus 1', 'Human alphaherpesvirus 2'], ['NC_001806.2', 'NC_001798.2'], True, ['Human alphaherpesvirus 1', 'Human alphaherpesvirus 2'], id='multi_species'),
            pytest.param(['Human alphaherpesvirus 1', 'Human alphaherpesvirus 1'], ['NC_001806.2', 'NC_001806_backup'], False, ['Human alphaherpesvirus 1'], id='same_species_multi_ref'),
            pytest.param(['Human alphaherpesvirus 1'], ['NC_001806.2'], False, ['Human alphaherpesvirus 1', 'NC_001806.2'], id='single_ref'),
        ],
    )
    def test_header_multi_species_detection(
        self, organisms: list[str], ref_names: list[str], exp_multi: bool, expected_terms: list[str],
    ) -> None:
        refs = [
            ReferenceGroup(reference_name=rn, reference_id=i, organism=org, reference_length_nt=1000, query_name=f'chrom_{i}', query_sequence='ACGT')
            for i, (org, rn) in enumerate(zip(organisms, ref_names), start=1)
        ]
        res = ProfilingResult(project_name='Multi', organism=organisms[0], sample_name='samp', vcf_name='in.vcf', references=refs)
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0)
        assert ctx['is_multi_species'] is exp_multi
        meta = ctx['header']['meta_primary']
        for term in expected_terms:
            assert term in meta
        if not exp_multi:
            assert 'multiple' not in meta.lower()

    def test_multi_species_tables_badges_narrative_and_cards(self) -> None:
        res = _make_multi_species_result_with_hits()
        feats = [f for rg in res.references for f in rg.features]
        conn = _alg_conn(
            {'name': 'drug_interpretation'},
            extra_sql=[
                ('CREATE TABLE reference (id INTEGER, name TEXT)', ()),
                ('CREATE TABLE feature (name TEXT, protein TEXT, protein_id TEXT, ncbi_protein_url TEXT, locus_tag TEXT, note TEXT, nt_sequence TEXT, aa_sequence TEXT, start INTEGER, reference_id INTEGER)', ()),
                ('INSERT INTO reference (id, name) VALUES (?, ?)', (1, 'refA')),
                ('INSERT INTO feature (name, protein, protein_id, ncbi_protein_url, locus_tag, note, nt_sequence, aa_sequence, start, reference_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                 ('gagA', 'Capsid protein GagA', 'YP_001', 'https://example.org/YP_001', 'LOC_A', 'note A', 'ATGAAAGCTTAA', 'MKAFGP', 0, 1)),
            ],
        )
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn, features=feats)
        assert ctx['is_multi_species'] is True
        assert {r['feature']: r['reference_name'] for r in ctx['all_mutations']['rows']} == {'gagA': 'refA', 'polB': 'refB'}
        assert {r['reference_name'] for r in ctx['database_hits']['rows']} == {'refA', 'refB'}
        assert {c['name']: c.get('reference_name') for c in ctx['sequence_features']['cards']} == {'gagA': 'refA', 'polB': 'refB'}
        assert {(e['reference_name'], e['feature']) for e in ctx['summary']['mutation_profile']} == {('refA', 'gagA'), ('refB', 'polB')}
        assert 'Organism A' in ctx['summary']['narrative'] and 'Organism B' in ctx['summary']['narrative']
        assert 'Organism A of <strong>Organism A</strong>' not in ctx['summary']['narrative']

        html = render_html(res, similarity_high=1, similarity_moderate=0, project_conn=conn, features=feats)
        assert 'Reference</th>' in html
        assert 'gagA <span class="feature-mutation-reference">(refA)</span>' in html
        assert 'polB <span class="feature-mutation-reference">(refB)</span>' in html
        idx = html.find('id="tab-sequence-feature-information"')
        card_start = html.find('info-card-title">gagA', idx)
        card = html[card_start : html.find('</article>', card_start)]
        assert 0 <= card.find('<strong>Reference:</strong>') < card.find('<strong>Protein:</strong>')
        meta_blocks = [m.group(0) for m in re.finditer(r'<div class="info-card-meta">.*?</div>', card, re.S)]
        assert any('Reference:' in b and 'Protein:' in b for b in meta_blocks)
        assert not [b for b in meta_blocks if 'Reference:' in b and 'Protein:' not in b]

        # Single-species omits reference columns, badges, and card reference lines.
        r_single = _make_result()
        ctx_s = build_report_context(r_single, similarity_high=1, similarity_moderate=0, project_conn=conn)
        assert ctx_s['is_multi_species'] is False
        assert 'test' in ctx_s['summary']['narrative']
        assert all('reference_name' not in e for e in ctx_s['summary']['mutation_profile'])
        html_s = render_html(r_single, similarity_high=1, similarity_moderate=0)
        assert 'Reference</th>' not in html_s
        assert 'feature-mutation-reference' not in html_s[html_s.find('</style>'):]
        s_idx = html_s.find('id="tab-sequence-feature-information"')
        if s_idx != -1:
            s_card = html_s[html_s.find('info-card-title', s_idx) :]
            assert '<strong>Reference:</strong>' not in s_card[: s_card.find('</article>')]

    def test_multi_ref_same_species_feature_cards_and_unmapped_chrom(self, tmp_path: Path) -> None:
        mconn = create_schema(tmp_path / 'multiref.db')
        try:
            mconn.execute("INSERT INTO project (name, schema_version) VALUES ('p', 15)")
            mconn.execute("INSERT INTO reference (project_id, name, length) VALUES (1, 'ref1', 30)")
            mconn.execute("INSERT INTO reference (project_id, name, length) VALUES (1, 'ref2', 30)")
            mconn.execute(
                "INSERT INTO feature (reference_id, name, protein, protein_id, start, end, strand, nt_sequence) "
                "VALUES (1, 'pol', 'Pol1', 'NP_1111.1', 0, 30, '+', ?)",
                ('ATG' * 10,),
            )
            mconn.commit()
            f1 = make_feature(id=1, reference_id=1, name='pol', protein='Pol1', nt_sequence='ATG' * 10)
            f2 = make_feature(id=2, reference_id=2, name='pol', protein='Pol2', nt_sequence='ATG' * 10)
            mres = ProfilingResult(
                project_name='p', sample_name='s', is_fasta_mode=True,
                annotations=[
                    make_annotation(make_variant(chrom='q1', pos=3, allele_freq=1.0, depth=0), feature_name='pol', codon_pos=1),
                    make_annotation(make_variant(chrom='q2', pos=6, ref='G', alt='A', allele_freq=1.0, depth=0), feature_name='pol', codon_pos=2, ref_aa='A', alt_aa='T'),
                    make_annotation(make_variant(chrom='unmapped_chrom', pos=9, allele_freq=1.0, depth=0), feature_name='pol', codon_pos=3, ref_aa='M', alt_aa='V'),
                ],
                references=[
                    ReferenceGroup(reference_id=1, reference_name='ref1', organism='Virus', reference_length_nt=30, query_name='q1', query_sequence='ATG' * 10, features=[f1], feature_matches=[make_match(f1)]),
                    ReferenceGroup(reference_id=2, reference_name='ref2', organism='Virus', reference_length_nt=30, query_name='q2', query_sequence='ATG' * 10, features=[f2], feature_matches=[make_match(f2)]),
                ],
            )
            ctx = build_report_context(mres, features=[f1, f2], similarity_high=1, similarity_moderate=0, project_conn=mconn)
            by_ref = {c['reference_name']: c for c in ctx['sequence_features']['cards']}
            assert set(by_ref) == {'ref1', 'ref2'}
            assert all(c['observed_variants'] == 1 for c in by_ref.values())
            assert by_ref['ref1']['protein_id'] == 'NP_1111.1'
            assert by_ref['ref2']['protein_id'] == '' and by_ref['ref2']['ncbi_protein_url'] == ''
            assert ctx['sequence_features']['show_reference'] is True
            html = render_html(mres, features=[f1, f2], similarity_high=1, similarity_moderate=0, project_conn=mconn)
            assert '<strong>Reference:</strong> ref1' in html and '<strong>Reference:</strong> ref2' in html
        finally:
            mconn.close()

    def test_all_mutations_user_ref_nt_change_vcf_vs_fasta(self) -> None:
        vcf_res = _make_result()
        vcf_res.annotations[0].variant = make_variant(
            chrom='ref', pos=3, ref='A', alt='G', user_chrom='userchr', user_pos=10, user_ref='T', user_alt='C',
        )
        ctx_vcf = build_report_context(vcf_res, similarity_high=1, similarity_moderate=0)
        row_vcf = ctx_vcf['all_mutations']['rows'][0]
        assert ctx_vcf['all_mutations']['has_user_ref_column'] is True
        assert row_vcf['nt_change_stored'] == 'A4G' and row_vcf['nt_change_user'] == 'T11C'
        assert 'nt_change' not in row_vcf
        html_vcf = render_html(vcf_res, similarity_high=1, similarity_moderate=0)
        assert 'NT change stored reference' in html_vcf
        assert '<th>NT change user reference</th>' in html_vcf and 'T11C' in html_vcf

        fasta_res = _make_result(is_fasta_mode=True)
        ctx_fa = build_report_context(fasta_res, similarity_high=1, similarity_moderate=0)
        assert ctx_fa['all_mutations']['has_user_ref_column'] is False
        assert ctx_fa['all_mutations']['rows'][0]['nt_change_stored'] == 'A4G'
        assert ctx_fa['all_mutations']['rows'][0]['nt_change_user'] == ''
        html_fa = render_html(fasta_res, similarity_high=1, similarity_moderate=0)
        assert 'NT change stored reference' in html_fa
        assert '<th>NT change user reference</th>' not in html_fa

    @pytest.mark.parametrize(
        ('name', 'protein', 'feature_type', 'expected'),
        [
            pytest.param('pol_mat_peptide_1', 'Protease', 'mat_peptide', 'Protease', id='mat_peptide_with_protein'),
            pytest.param('pol_mat_peptide_1', '', 'mat_peptide', 'pol_mat_peptide_1', id='mat_peptide_no_protein'),
            pytest.param('gag', 'Group-specific antigen', 'CDS', 'gag', id='cds_keeps_name'),
        ],
    )
    def test_mat_peptide_display_name_and_context_labels(
        self, name: str, protein: str, feature_type: str, expected: str,
    ) -> None:
        feat = make_feature(name=name, protein=protein, start=0, end=300, nt_sequence='A' * 300, feature_type=feature_type)
        assert feat.display_name == expected
        res = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000,
            total_variants=1, variants_in_cds=1, resistance_hits=1,
            annotations=[make_annotation(
                make_variant(chrom='ref', pos=3), feature_name=name, codon_pos=1, af_bin='high',
                rule_matches=[make_rule(feature_name=name, reference_identifier='ref', position=1)],
            )],
        )
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0, features=[feat])
        assert ctx['database_hits']['rows'][0]['mutation_groups'][0]['feature'] == expected
        assert ctx['all_mutations']['rows'][0]['feature'] == expected


class TestHtmlRenderingHardeningAndConfig:
    """XSS escaping, structure completeness, empty/metrics/coverage/translation/alignment HTML, AF config, Fréchet bins."""

    @pytest.mark.parametrize(
        ('kwargs', 'raw', 'escaped'),
        [
            pytest.param({'sample_name': '<script>alert(1)</script>', 'vcf_name': 'safe.vcf'}, '<script>alert(1)</script>', '&lt;script&gt;alert(1)&lt;/script&gt;', id='sample_name_xss'),
            pytest.param({'sample_name': 'safe', 'vcf_name': '"><img src=x onerror=alert(1)>'}, '<img src=x onerror=alert(1)>', '&lt;img src=x onerror=alert(1)&gt;', id='vcf_name_xss'),
        ],
    )
    def test_user_controlled_fields_are_html_escaped(self, kwargs: dict, raw: str, escaped: str) -> None:
        res = make_profiling_result(project_name='Test', reference_name='ref', reference_length_nt=1000, total_variants=0, variants_in_cds=0, resistance_hits=0, annotations=[], **kwargs)
        html = render_html(res, similarity_high=1, similarity_moderate=0)
        assert raw not in html and escaped in html

    def test_html_structure_assets_controls_badges_and_empty_state(self) -> None:
        r = _make_result()
        conn = _alg_conn(
            {},
            extra_sql=[
                ('CREATE TABLE reference (id INTEGER, name TEXT)', ()),
                ('CREATE TABLE feature (name TEXT, protein TEXT, protein_id TEXT, ncbi_protein_url TEXT, locus_tag TEXT, note TEXT, start INTEGER, end INTEGER, strand TEXT, codon_start INTEGER, nt_sequence TEXT, aa_sequence TEXT, reference_id INTEGER)', ()),
                ('INSERT INTO reference (id, name) VALUES (?, ?)', (1, 'ref')),
                ('INSERT INTO feature (name, protein, protein_id, ncbi_protein_url, locus_tag, note, start, end, strand, codon_start, nt_sequence, aa_sequence, reference_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                 ('gag', 'Capsid protein', 'YP_009137097.1', 'https://www.ncbi.nlm.nih.gov/protein/YP_009137097.1/', 'UL23', 'Thymidine kinase', 0, 12, '+', 0, 'ATGAAAGCTTAA', 'MKAFGP', 1)),
            ],
        )
        cards = load_feature_cards(conn, r.reference_name, {'gag'})
        assert len(cards) == 1 and cards[0]['protein_id'] == 'YP_009137097.1' and cards[0]['aa_sequence'] == 'MKAFGP'

        html = render_html(r, similarity_high=1, similarity_moderate=0, project_conn=conn)
        for token in (
            '<header class="report-header">', 'id="tab-summary"', 'id="tab-database-hits"',
            'data-tab="database-hits"', 'Mutations in Database', 'Mutations found in database',
            '<dt>Mutations in database</dt>',
            'id="tab-all-mutations"', 'class="db-hit-table"', 'class="mutation-table"', 'id="plot-modal"',
            'Sequence Assessment', 'Total mutations', 'Single rule hits', 'Matching entries',
            'db-hit-pill--single', 'createFacetedTable', 'mutation-filter-menu',
            'mutation-row--expandable', 'mutation-alignment-row', 'aln-block', 'aln-affected',
            'Coding orientation:', 'Interpretation Summary', 'data-lang="en"', 'data-lang="de"',
            'data-lang="fr"', 'data-lang="es"', '>EN<', '>DE<', 'A4G', 'K3E',
        ):
            assert token in html
        body_markup = html.split('<body>', 1)[1].split('<script>', 1)[0]
        assert 'Database Hits' not in body_markup
        assert 'Database hits' not in body_markup
        assert '&lt;style&gt;' not in html and '&amp;#10003;' not in html
        assert 'aln-cell aln-mutation' not in html

        r_fa = _make_result()
        r_fa.annotations[0].is_fasta_mode = True
        minimal_conn = sqlite3.connect(':memory:')
        minimal_conn.row_factory = sqlite3.Row
        minimal_conn.execute('CREATE TABLE reference (id INTEGER, name TEXT)')
        minimal_conn.execute('CREATE TABLE feature (name TEXT, start INTEGER, end INTEGER, strand TEXT, codon_start INTEGER, nt_sequence TEXT, reference_id INTEGER)')
        minimal_conn.execute('INSERT INTO reference VALUES (1, "ref")')
        minimal_conn.execute('INSERT INTO feature VALUES ("gag", 0, 12, "+", 0, "ATGAAAGCTTAA", 1)')
        minimal_conn.commit()
        assert 'Alignment' in render_html(r_fa, similarity_high=1, similarity_moderate=0, project_conn=minimal_conn)

        empty = make_profiling_result(project_name='Test', reference_name='ref', reference_length_nt=1000, sample_name='empty', vcf_name='empty.vcf', total_variants=0, variants_in_cds=0, resistance_hits=0, annotations=[])
        html_empty = render_html(empty, similarity_high=1, similarity_moderate=0)
        assert 'No mutations found in database' in html_empty
        assert 'No mutations found in database for this sample.' in html_empty
        assert 'No similarity matches found for this sample.' in html_empty

    def test_indel_and_frameshift_html_formatting(self) -> None:
        anns = [
            make_annotation(make_variant(chrom='ref', pos=3, ref='C', alt='CG', allele_freq=0.9, depth=300), codon_pos=2, ref_codon='AAA', alt_codon='AAAGGG', ref_aa='K', alt_aa='KG', consequence='insertion', af_bin='high'),
            make_annotation(make_variant(chrom='ref', pos=3, ref='A', alt='AG', allele_freq=0.9, depth=300), codon_pos=2, ref_aa='K', alt_aa='KfsX', consequence='frameshift', af_bin='high'),
            make_annotation(make_variant(chrom='ref', pos=6, ref='AC', alt='A', allele_freq=0.8, depth=250), codon_pos=3, ref_aa='P', alt_aa='PfsX', consequence='frameshift', af_bin='high'),
            make_annotation(make_variant(chrom='ref', pos=47663, ref='GG', alt='G', allele_freq=0.8, depth=250), feature_name='UL23', codon_pos=47, ref_aa='P', alt_aa='PfsX', consequence='frameshift', af_bin='high', is_fasta_mode=True),
        ]
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=100000, total_variants=4, variants_in_cds=4, resistance_hits=0, annotations=anns)
        html = render_html(res, similarity_high=1, similarity_moderate=0)
        for token in ('C4CG', 'K3KG', 'A4AG', 'AC7A', 'GG47664G'):
            assert token in html
        assert 'GG47664<u><strong>fsX</strong></u>' not in html

    def test_summary_narrative_unassessed_gaps_and_partial_coverage_bar(self) -> None:
        # Unassessed rule positions with coverage gaps -> mentioned in narrative, no detail table.
        r = _make_result()
        r.coverage_gaps = [CoverageGap(feature_name='gag', codon_start=2, codon_end=2)]
        rules = [
            make_rule(id=2, drug_name='DrugA', reference_identifier='tiny_ref', position=2),
            make_rule(id=3, drug_name='DrugB', drug_id=2, reference_identifier='tiny_ref', position=5, reference='A', mutation='V'),
        ]
        ctx = build_report_context(r, similarity_high=1, similarity_moderate=0, rules=rules)
        assert 'could not be assessed' in ctx['summary']['narrative'] and 'gag' in ctx['summary']['narrative'].lower()
        html = render_html(r, similarity_high=1, similarity_moderate=0, rules=rules)
        assert 'Unassessed rule positions' not in html and "id='section-unassessed'" not in html

        # Without coverage gaps -> not mentioned.
        r_no_gap = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[make_annotation(make_variant(chrom='ref', pos=3, depth=200), codon_pos=2, af_bin='high')], coverage_gaps=[])
        assert 'could not be assessed' not in build_report_context(r_no_gap, similarity_high=1, similarity_moderate=0, rules=rules[:1])['summary']['narrative']

        # High-impact + organism narrative + multi-feature coverage gaps.
        hit_rule = make_rule(id=1, reference_identifier='tiny_ref', position=2, clinical_phenotype='resistant', fold_ic50='>10x')
        sim_rule = make_rule(id=2, drug_name='DrugB', drug_id=2, reference_identifier='tiny_ref', position=5, reference='L', mutation='I', phenotype='intermediate', clinical_phenotype='resistant', ic50='5-10 uM')
        res_hi = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000, organism='Human alphaherpesvirus 1',
            total_variants=3, variants_in_cds=3, resistance_hits=1,
            annotations=[
                make_annotation(make_variant(chrom='ref', pos=3, depth=200), codon_pos=2, af_bin='high', rule_matches=[hit_rule]),
                make_annotation(make_variant(chrom='ref', pos=6, alt='T', allele_freq=0.5, depth=100), codon_pos=5, ref_aa='L', alt_aa='V', af_bin='high'),
                make_annotation(make_variant(chrom='ref', pos=10, alt='AG', allele_freq=0.8, depth=120), codon_pos=6, ref_aa='P', alt_aa='PfsX', consequence='frameshift', af_bin='high'),
            ],
            coverage_gaps=[CoverageGap(feature_name='gag', codon_start=5, codon_end=10), CoverageGap(feature_name='rt', codon_start=20, codon_end=25)],
        )
        narr = build_report_context(res_hi, similarity_high=1, similarity_moderate=0, rules=[hit_rule, sim_rule])['summary']['narrative']
        assert 'no final drug interpretation algorithm is configured' in narr
        assert 'high-impact variant' in narr and 'Human alphaherpesvirus 1' in narr
        assert 'incomplete sequence data' in narr and 'gag' in narr.lower() and 'rt' in narr.lower()

        # Partial coverage renders empty bar placeholder.
        f_cov = make_feature(id=1, name='cov_gene', protein='', nt_sequence='ATGAAATTT')
        f_unm = make_feature(id=2, name='unmapped_gene', protein='', start=10, nt_sequence='ATGAAATTT')
        partial = make_profiling_result(
            project_name='p', reference_name='ref', sample_name='s', vcf_name='s.vcf', coverage_assessed=True,
            annotations=[
                make_annotation(make_variant(chrom='ref', pos=3, allele_freq=0.9, depth=0), feature_name='cov_gene', codon_pos=1),
                make_annotation(make_variant(chrom='ref', pos=13, allele_freq=0.9, depth=0), feature_name='unmapped_gene', codon_pos=1),
            ],
            feature_matches=[make_match(f_cov)],
        )
        assert 'feature-coverage-bar--empty' in render_html(partial, features=[f_cov, f_unm], similarity_high=1, similarity_moderate=0)

    def test_report_metrics_display_based_on_available_data(self) -> None:
        r_phen = _single_hit_result(make_rule(id=1, drug_name='DrugPhen', reference_identifier='ref', position=2, phenotype='resistant'))
        ctx_p = build_report_context(r_phen, similarity_high=1, similarity_moderate=0)['database_hits']
        assert ctx_p['has_phenotype_metrics'] is True and ctx_p['has_ic50_metrics'] is False and ctx_p['has_clinical_phenotype_metrics'] is False

        r_ic50 = _single_hit_result(make_rule(id=2, drug_name='DrugIc50', drug_id=2, reference_identifier='ref', position=2, phenotype='unknown', ic50='15'))
        assert build_report_context(r_ic50, similarity_high=1, similarity_moderate=0)['database_hits']['has_ic50_metrics'] is True
        assert 'IC50 / Fold IC50' in render_html(r_ic50, similarity_high=1, similarity_moderate=0)

        r_clin = _single_hit_result(make_rule(id=3, drug_name='DrugClin', drug_id=3, reference_identifier='ref', position=2, phenotype='unknown', clinical_phenotype='intermediate'))
        assert build_report_context(r_clin, similarity_high=1, similarity_moderate=0)['database_hits']['has_clinical_phenotype_metrics'] is True
        assert 'Phenotype / Clinical phenotype' in render_html(r_clin, similarity_high=1, similarity_moderate=0)

    def test_af_thresholds_derived_from_config(self) -> None:
        r = _make_result()
        default_t = build_report_context(r, similarity_high=1, similarity_moderate=0)['thresholds']
        assert (default_t['af_high_pct'], default_t['af_intermediate_pct'], default_t['af_low_min_pct'], default_t['combination_fraction_pct']) == (75, 25, 1, 66)

        cfg_bins = dataclasses.replace(CLI_CONFIG, af_bins=CliAfBinsConfig(high=(0.8, 1.0), intermediate=(0.25, 0.8), low=(0.0, 0.25)))
        t_bins = build_report_context(r, similarity_high=1, similarity_moderate=0, cfg=cfg_bins)['thresholds']
        assert (t_bins['af_high_pct'], t_bins['af_intermediate_pct'], t_bins['af_low_min_pct']) == (80, 25, 0)

        cfg_comb = dataclasses.replace(CLI_CONFIG, matching=dataclasses.replace(CLI_CONFIG.matching, min_cooccurrence_combination_fraction=0.9))
        assert build_report_context(r, similarity_high=1, similarity_moderate=0, cfg=cfg_comb)['thresholds']['combination_fraction_pct'] == 90

        cfg_fa = dataclasses.replace(CLI_CONFIG, af_bins_fasta=CliAfBinsConfig(high=(0.9, 1.0), intermediate=(0.3, 0.9), low=(0.0, 0.3)))
        assert build_report_context(dataclasses.replace(r, is_fasta_mode=True), similarity_high=1, similarity_moderate=0, cfg=cfg_fa)['thresholds']['af_high_pct'] == 90

    @pytest.mark.parametrize(('frechet_lower', 'expected_bin'), [(0.1, 'low'), (0.3, 'intermediate'), (0.9, 'high')])
    def test_formula_hit_frechet_af_bins_and_hover(self, frechet_lower: float, expected_bin: str) -> None:
        member = make_annotation(make_variant(chrom='ref', pos=4, ref='A', alt='T', allele_freq=0.9, depth=100), feature_name='testf', codon_pos=1, ref_codon='AAG', alt_codon='ATG', ref_aa='K', alt_aa='M', af_bin='high')
        rs = ResistanceRuleSet(
            id=10, drug_name='DrugX', drug_id=1, phenotype='resistant', score='4.0',
            group_name='FR1', logic_expression='R1 AND R2',
            members=[ResistanceRuleSetMember(id=1, rule_set_id=10, feature_name='testf', feature_id=1, reference_identifier='ref', position=1, reference='K', mutation='M', external_id='R1')],
        )
        hit = FormulaRuleHit(rule_set=rs, matched_variants=[member], matched_member_ids=['R1'], frechet_lower=frechet_lower, forced_fraction=1.0, member_count=2)
        res = make_profiling_result(project_name='T', reference_name='ref', reference_length_nt=1000, sample_name='S1', vcf_name='test.vcf', total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[member], query_sequence='ATGAAGAAA', formula_hits=[hit])
        rows = [r for r in build_report_context(res, similarity_high=1, similarity_moderate=0)['database_hits']['rows'] if r['drug_key'] == 'DrugX']
        assert len(rows) == 1 and rows[0]['af_bin'] == expected_bin
        if frechet_lower == 0.3:
            html = render_html(res, similarity_high=1, similarity_moderate=0)
            for phrase in ('members of a combination rule', 'guaranteed minimum', 'combined-codon', 'variant allele frequency'):
                assert phrase in html

    def test_publication_url_fallback_and_encoding(self) -> None:
        assert _publication_url(Publication(id=0, doi='   ', title='', pubmed_id=' 12345 ', raw_input='')) == 'https://pubmed.ncbi.nlm.nih.gov/12345/'
        assert _publication_url(Publication(id=0, doi='10.1000/a b#c', title='', pubmed_id='', raw_input='')) == 'https://doi.org/10.1000/a%20b%23c'


class TestDrugKindReportSurfaces:
    """Resolved singular/plural drug-kind labels across HTML report tabs, narrative, tables, and exports."""

    @staticmethod
    def _two_antibody_result() -> ProfilingResult:
        feat = make_feature(name='f', protein='F')
        ann = make_annotation(
            make_variant(chrom='ref', pos=3), feature_name='f', codon_pos=2, af_bin='high',
            rule_matches=[
                make_rule(id=1, feature_name='f', drug_name='Ab1', reference_identifier='ref', position=2),
                make_rule(id=2, feature_name='f', drug_name='Ab2', reference_identifier='ref', position=2),
            ],
        )
        return make_profiling_result(
            project_name='T', organism='RSV', reference_name='ref', reference_length_nt=1000,
            total_variants=1, variants_in_cds=1, resistance_hits=2, annotations=[ann],
            feature_matches=[make_match(feat)],
        )

    @pytest.mark.parametrize(
        ('drug_rows', 'expected_singular', 'expected_plural'),
        [
            ([('acyclovir', 'antiviral'), ('__formula_component__', 'drug')], 'Antiviral', 'Antivirals'),
            ([('nirsevimab', 'antibody'), ('__formula_component__', 'drug')], 'Antibody', 'Antibodies'),
            ([('acyclovir', 'antiviral'), ('nirsevimab', 'antibody')], 'Drug', 'Drugs'),
        ],
        ids=['antiviral', 'antibody', 'mixed-fallback'],
    )
    def test_html_report_renders_resolved_labels_and_keeps_drug_tab_id_stable(
        self,
        drug_rows: list[tuple[str, str]],
        expected_singular: str,
        expected_plural: str,
    ) -> None:
        with closing(_alg_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            {'name': 'drug_groups', 'groups': {'ClassA': ['DrugA']}},
            drug_rows=drug_rows,
            include_project=True,
        )) as conn:
            res = _make_result()
            ctx = build_report_context(res, project_conn=conn)
            html = render_html(res, project_conn=conn)

        assert ctx['drug_kind_label'] == expected_singular
        assert ctx['drug_kind_plural'] == expected_plural
        assert ctx['tabs'][-1] == {'id': 'drug-information', 'label': f'{expected_singular} Information'}

        assert 'data-tab="drug-information"' in html
        assert f'{expected_singular} Information' in html
        assert 'id="tab-drug-information"' in html
        assert f'<h2 class="summary-tile-title">{expected_singular} Interpretation</h2>' in html
        assert f'<th>{expected_singular}</th>' in html
        assert f'<summary>{expected_singular} class</summary>' in html
        assert f'<summary>{expected_singular}</summary>' in html
        assert f'{expected_singular} sensitivity data' in html
        assert f'{expected_plural} assessed as resistant:' in html
        assert f'for 1 {expected_singular.lower()}.' in html

    def test_html_narrative_plural_uses_resolved_labels(self) -> None:
        with closing(_alg_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            drug_rows=[('ab1', 'antibody'), ('ab2', 'antibody')],
            include_project=True,
        )) as conn:
            html = render_html(self._two_antibody_result(), project_conn=conn)
        assert 'for 2 antibodies.' in html
        assert 'Antibodies assessed as resistant:' in html

    def test_html_narrative_no_algorithm_uses_resolved_labels(self) -> None:
        with closing(_alg_conn(
            {'name': 'drug_groups', 'groups': {'mAbs': ['Ab1']}},
            drug_rows=[('ab1', 'antibody')],
            include_project=True,
        )) as conn:
            ctx = build_report_context(self._two_antibody_result(), project_conn=conn)
        assert 'no final antibody interpretation algorithm is configured.' in ctx['summary']['narrative']

    def test_html_empty_state_uses_resolved_labels(self) -> None:
        feat = make_feature(name='f', protein='F')
        empty_res = make_profiling_result(
            project_name='T', organism='RSV', reference_name='ref', reference_length_nt=1000,
            total_variants=0, variants_in_cds=0, resistance_hits=0, annotations=[],
            feature_matches=[make_match(feat)],
        )
        with closing(_alg_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            drug_rows=[('ab1', 'antibody')],
            include_project=True,
        )) as conn:
            html = render_html(empty_res, project_conn=conn)
        assert 'no in-scope antibodies were available for interpretation.' in html
        assert 'No detected antibodies were found for this sample.' in html

    def test_tsv_and_json_export_headers_remain_unchanged_for_antibody_db(self, tmp_path: Path) -> None:
        res = _make_result()
        with (
            closing(_alg_conn(drug_rows=[('druga', 'drug')], include_project=True)) as conn_drug,
            closing(_alg_conn(drug_rows=[('druga', 'antibody')], include_project=True)) as conn_ab,
        ):
            out_drug = export_results(
                res, tmp_path / 'drug', project_conn=conn_drug,
                extra_export_formats={'tsv', 'json'}, output_html_path=tmp_path / 'drug' / 's.report.html',
            )
            out_ab = export_results(
                res, tmp_path / 'ab', project_conn=conn_ab,
                extra_export_formats={'tsv', 'json'}, output_html_path=tmp_path / 'ab' / 's.report.html',
            )

        assert out_drug['tsv'].read_text().splitlines()[0] == out_ab['tsv'].read_text().splitlines()[0]
        assert '\tdrug\t' in out_ab['tsv'].read_text().splitlines()[0]
        payload_drug = json.loads(out_drug['json'].read_text())
        payload_ab = json.loads(out_ab['json'].read_text())
        # project_content_hash reflects the distinct drug.kind rows; every other exported field/key is unchanged.
        assert payload_drug['provenance'].pop('project_content_hash') != payload_ab['provenance'].pop('project_content_hash')
        assert payload_drug == payload_ab
