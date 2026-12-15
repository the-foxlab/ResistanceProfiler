"""Regression tests for database-hit rendering in reports."""

from __future__ import annotations

from contextlib import closing

import pytest

from respro.db.models import (
    AnnotatedVariant,
    FeatureRecord,
    FormulaRuleHit,
    ProfilingResult,
    Publication,
    ResistanceRule,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
    VariantCall,
)
from respro.report.html.main import build_report_context, render_html
from respro.report.html.tables import (
    build_database_hits_rows as _build_database_hits_rows,
)
from respro.report.html.tables import (
    build_unconfirmed_formula_hits_rows as _build_unconfirmed_formula_hits_rows,
)
from respro.report.non_html_exports import _build_pdf_summary_context
from respro.report.plots import render_lollipop_plot_bytes
from tests.conftest import REPO_ROOT, make_profiling_result
from tests.helpers.db_factory import make_report_db_conn


def _make_formula_only_result() -> tuple[ProfilingResult, list[FeatureRecord]]:
    feature = FeatureRecord(
        id=1,
        reference_id=1,
        name='gag',
        protein='Gag',
        start=0,
        end=12,
        strand='+',
        codon_start=0,
        nt_sequence='ATGAAAGCTTAA',
    )
    variant = VariantCall(chrom='tiny_ref', pos=3, ref='A', alt='G', allele_freq=0.95, depth=500)
    internal_rule = ResistanceRule(
        id=1,
        feature_name='gag',
        feature_id=1,
        drug_name='__formula_component__',
        drug_id=1,
        reference_identifier='tiny_ref',
        position=1,
        reference='K',
        mutation='E',
        phenotype='unknown',
        external_id='mut_a',
        is_internal_formula_component=True,
    )
    ann = AnnotatedVariant(
        variant=variant,
        feature_name='gag',
        codon_pos=1,
        ref_codon='AAA',
        alt_codon='GAA',
        ref_aa='K',
        alt_aa='E',
        consequence='missense',
        rule_matches=[internal_rule],
    )
    rule_set = ResistanceRuleSet(
        id=1,
        drug_name='DrugA',
        drug_id=1,
        phenotype='resistant',
        group_name='formula_1',
    )
    result = make_profiling_result(
        project_name='Test Project',
        reference_name='tiny_ref',
        sample_name='sample01',
        vcf_name='sample.vcf',
        reference_length_nt=12,
        total_variants=1,
        variants_in_cds=1,
        resistance_hits=0,
        annotations=[ann],
        formula_hits=[FormulaRuleHit(rule_set=rule_set, matched_variants=[ann])],
    )
    return result, [feature]


def test_render_lollipop_plot_labels_formula_only_member_hits() -> None:
    result, features = _make_formula_only_result()

    svg_bytes = render_lollipop_plot_bytes(result, features, fmt='svg')

    assert svg_bytes is not None
    assert len(result.database_hit_annotations) == 1
    assert not result.annotations[0].is_resistance_hit
    assert 'K2E' in svg_bytes.decode('utf-8')


def test_report_css_expands_plot_modal_panel() -> None:
    css_text = (REPO_ROOT / 'respro' / 'report' / 'static' / 'report.css').read_text(
        encoding='utf-8'
    )

    assert '.plot-modal-panel' in css_text
    assert 'width: 80vw;' in css_text


# ─── _build_database_hits_rows ────────────────────────────────────────────────

def _make_variant(pos: int = 3, af: float = 0.9) -> VariantCall:
    return VariantCall(chrom='ref', pos=pos, ref='A', alt='G', allele_freq=af, depth=200)


def _make_annotation(
    variant: VariantCall,
    feature: str = 'UL23',
    codon_pos: int = 1,
    ref_aa: str = 'K',
    alt_aa: str = 'R',
    af_bin: str = 'high',
    rules: list[ResistanceRule] | None = None,
) -> AnnotatedVariant:
    return AnnotatedVariant(
        variant=variant,
        feature_name=feature,
        codon_pos=codon_pos,
        ref_codon='AAA',
        alt_codon='AGA',
        ref_aa=ref_aa,
        alt_aa=alt_aa,
        consequence='missense',
        af_bin=af_bin,
        rule_matches=rules or [],
    )


def _make_single_rule(drug: str = 'Aciclovir', source: str = 'HerpesDrugDB') -> ResistanceRule:
    return ResistanceRule(
        id=1,
        feature_name='UL23',
        feature_id=1,
        drug_name=drug,
        drug_id=1,
        reference_identifier='HSV1',
        position=1,
        reference='K',
        mutation='R',
        phenotype='resistant',
        source=source,
    )


class TestBuildDatabaseHitsRows:
    def test_single_rule_produces_one_row(self) -> None:
        rule = _make_single_rule()
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        assert ctx['count'] == 1
        assert len(ctx['rows']) == 1

    def test_single_rule_row_fields(self) -> None:
        rule = _make_single_rule(drug='Aciclovir', source='HerpesDrugDB')
        ann = _make_annotation(_make_variant(), af_bin='high', rules=[rule])
        result = ProfilingResult(annotations=[ann])

        row = _build_database_hits_rows(result)['rows'][0]

        assert row['drug'] == 'Aciclovir'
        assert row['mutation_groups'] == [{'feature': 'UL23', 'muts': ['K2R']}]
        assert row['af_bin'] == 'high'
        assert row['source'] == 'HerpesDrugDB'

    def test_single_rule_phenotype_in_metrics(self) -> None:
        rule = _make_single_rule()
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        row = _build_database_hits_rows(result)['rows'][0]

        assert any(m['label'] == 'Phenotype' and m['value'] == 'resistant' for m in row['metrics'])

    def test_unknown_phenotype_excluded_from_metrics(self) -> None:
        rule = ResistanceRule(
            id=2, feature_name='UL23', feature_id=1, drug_name='DrugX', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='unknown', clinical_phenotype='unknown',
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        row = _build_database_hits_rows(result)['rows'][0]

        assert row['metrics'] == []

    def test_ic50_fold_ic50_score_included_when_present(self) -> None:
        rule = ResistanceRule(
            id=3, feature_name='UL23', feature_id=1, drug_name='DrugX', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='unknown', ic50='0.5 µM', fold_ic50='3.2', score='8',
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        row = _build_database_hits_rows(result)['rows'][0]
        metric_labels = [m['label'] for m in row['metrics']]

        assert 'IC50' in metric_labels
        assert 'Fold IC50' in metric_labels
        assert 'Score' in metric_labels

    def test_formula_rule_af_bin_from_frechet_lower(self) -> None:
        """A formula hit's AF bin comes from frechet_lower, not a hardcoded 'high'."""
        internal_rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='__formula_component__',
            drug_id=1, reference_identifier='HSV1', position=1,
            reference='K', mutation='R', phenotype='unknown',
            external_id='mut_a', is_internal_formula_component=True,
        )
        ann = _make_annotation(_make_variant(), af_bin='intermediate', rules=[internal_rule])
        rule_set = ResistanceRuleSet(
            id=1, drug_name='Aciclovir', drug_id=1, phenotype='resistant', group_name='combo_1',
        )
        result = ProfilingResult(
            annotations=[ann],
            formula_hits=[FormulaRuleHit(
                rule_set=rule_set, matched_variants=[ann], frechet_lower=0.3,
            )],
        )

        row = _build_database_hits_rows(result)['rows'][0]

        assert row['af_bin'] == 'intermediate'

    def test_formula_rule_mutations_joined_as_list(self) -> None:
        internal_a = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='__formula_component__',
            drug_id=1, reference_identifier='HSV1', position=1,
            reference='K', mutation='R', phenotype='unknown',
            external_id='mut_a', is_internal_formula_component=True,
        )
        internal_b = ResistanceRule(
            id=2, feature_name='UL23', feature_id=1, drug_name='__formula_component__',
            drug_id=1, reference_identifier='HSV1', position=5,
            reference='T', mutation='A', phenotype='unknown',
            external_id='mut_b', is_internal_formula_component=True,
        )
        ann_a = _make_annotation(_make_variant(pos=3), rules=[internal_a])
        ann_b = _make_annotation(
            _make_variant(pos=15), codon_pos=5, ref_aa='T', alt_aa='A', rules=[internal_b],
        )
        rule_set = ResistanceRuleSet(
            id=1, drug_name='Aciclovir', drug_id=1, phenotype='resistant', group_name='combo_1',
        )
        result = ProfilingResult(
            annotations=[ann_a, ann_b],
            formula_hits=[FormulaRuleHit(rule_set=rule_set, matched_variants=[ann_a, ann_b])],
        )

        row = _build_database_hits_rows(result)['rows'][0]

        assert row['mutation_groups'] == [{'feature': 'UL23', 'muts': ['K2R', 'T6A']}]

    def test_formula_component_rules_excluded_from_single_rows(self) -> None:
        internal_rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='__formula_component__',
            drug_id=1, reference_identifier='HSV1', position=1,
            reference='K', mutation='R', phenotype='unknown',
            external_id='mut_a', is_internal_formula_component=True,
        )
        ann = _make_annotation(_make_variant(), rules=[internal_rule])
        rule_set = ResistanceRuleSet(
            id=1, drug_name='Aciclovir', drug_id=1, phenotype='resistant', group_name='combo_1',
        )
        result = ProfilingResult(
            annotations=[ann],
            formula_hits=[FormulaRuleHit(rule_set=rule_set, matched_variants=[ann])],
        )

        ctx = _build_database_hits_rows(result)

        # exactly one row from the formula hit; the internal component rule must not produce a row
        assert ctx['count'] == 1
        assert ctx['rows'][0]['drug'] == 'Aciclovir'

    def test_rows_sorted_by_drug_name(self) -> None:
        rule_z = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Zovirax', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant',
        )
        rule_a = ResistanceRule(
            id=2, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=2,
            reference_identifier='HSV1', position=2, reference='T', mutation='A',
            phenotype='resistant',
        )
        ann_z = _make_annotation(_make_variant(pos=3), rules=[rule_z])
        ann_a = _make_annotation(_make_variant(pos=6), codon_pos=2, ref_aa='T', alt_aa='A', rules=[rule_a])
        result = ProfilingResult(annotations=[ann_z, ann_a])

        rows = _build_database_hits_rows(result)['rows']

        assert rows[0]['drug'] == 'Aciclovir'
        assert rows[1]['drug'] == 'Zovirax'

    def test_has_publications_false_when_no_pubs(self) -> None:
        rule = _make_single_rule()
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        assert not ctx['has_publications']

    def test_has_publications_true_when_pub_present(self) -> None:
        pub = Publication(id=1, doi='10.1/test', title='Test paper', pubmed_id='', raw_input='')
        rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant', publications=[pub],
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        assert ctx['has_publications']
        row = ctx['rows'][0]
        assert row['pub_citations'][0]['num'] == 1
        assert row['pub_citations'][0]['url'] == 'https://doi.org/10.1/test'
        bib = ctx['bibliography'][0]
        assert bib['label'] == 'Test paper'
        assert bib['url'] == 'https://doi.org/10.1/test'

    def test_publication_deduplication(self) -> None:
        pub = Publication(id=1, doi='10.1/test', title='Paper', pubmed_id='', raw_input='')
        rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant',
            publications=[pub, pub],  # same pub twice
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        assert len(ctx['rows'][0]['pub_citations']) == 1
        assert len(ctx['bibliography']) == 1

    def test_display_names_applied_to_mutation_label(self) -> None:
        rule = _make_single_rule()
        ann = _make_annotation(_make_variant(), feature='UL23', rules=[rule])
        result = ProfilingResult(annotations=[ann])

        row = _build_database_hits_rows(result, display_names={'UL23': 'Thymidine kinase'})['rows'][0]

        assert row['mutation_groups'] == [{'feature': 'Thymidine kinase', 'muts': ['K2R']}]

    def test_empty_result_returns_empty_context(self) -> None:
        result = ProfilingResult()

        ctx = _build_database_hits_rows(result)

        assert ctx['rows'] == []
        assert ctx['count'] == 0


class TestBibliographyRichFormat:
    """Bibliography entries render as 'first Author et al., Year, Journal, Title'."""

    def test_full_rich_fields_format_label(self) -> None:
        pub = Publication(
            id=1, doi='10.1/test', title='A resistance study.',
            pubmed_id='', raw_input='',
            first_author='Smith J', year='2021', journal='Journal of Virology',
        )
        rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant', publications=[pub],
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        bib = ctx['bibliography'][0]
        assert bib['label'] == 'Smith J et al., 2021, Journal of Virology: A resistance study.'

    def test_label_falls_back_to_title_when_rich_fields_absent(self) -> None:
        pub = Publication(
            id=1, doi='10.1/test', title='Title only.', pubmed_id='', raw_input='',
            first_author='', year='', journal='',
        )
        rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant', publications=[pub],
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        assert ctx['bibliography'][0]['label'] == 'Title only.'

    def test_label_uses_available_subset_of_rich_fields(self) -> None:
        pub = Publication(
            id=1, doi='10.1/test', title='Partial study.', pubmed_id='', raw_input='',
            first_author='Doe A', year='', journal='JCM',
        )
        rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant', publications=[pub],
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        # No year → author + journal + title, no dangling commas.
        assert ctx['bibliography'][0]['label'] == 'Doe A et al., JCM: Partial study.'

    def test_label_falls_back_to_raw_input_when_title_absent(self) -> None:
        pub = Publication(
            id=1, doi='', title='', pubmed_id='', raw_input='PMID:12345',
            first_author='', year='', journal='',
        )
        rule = ResistanceRule(
            id=1, feature_name='UL23', feature_id=1, drug_name='Aciclovir', drug_id=1,
            reference_identifier='HSV1', position=1, reference='K', mutation='R',
            phenotype='resistant', publications=[pub],
        )
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = ProfilingResult(annotations=[ann])

        ctx = _build_database_hits_rows(result)

        assert ctx['bibliography'][0]['label'] == 'PMID:12345'


class TestUnconfirmedFormulaHitsHtmlReport:
    """Status column, hover panels, hidden-by-default filter preset, and strict isolation."""

    @staticmethod
    def _make_unconfirmed_pair_result(
        *,
        lower: float,
        upper: float,
        forced: float,
        af_a: float,
        af_b: float,
        include_confirmed: bool = False,
        comment: str = '',
    ) -> ProfilingResult:
        ann_a = _make_annotation(_make_variant(pos=3, af=af_a), feature='RT', codon_pos=40, ref_aa='M', alt_aa='L', af_bin='intermediate')
        ann_b = _make_annotation(_make_variant(pos=15, af=af_b), feature='RT', codon_pos=214, ref_aa='T', alt_aa='Y', af_bin='intermediate')
        rs_unconf = ResistanceRuleSet(
            id=10, drug_name='Zidovudine', drug_id=10, phenotype='resistant', score='15',
            source='Stanford', comment=comment, group_name='tam_combo', logic_expression='(M41L AND T215Y)',
            publications=[Publication(id=1, doi='10.1/combo', title='TAM Paper', pubmed_id='', raw_input='')],
            members=[
                ResistanceRuleSetMember(id=1, rule_set_id=10, feature_name='RT', feature_id=1, reference_identifier='ref', position=40, reference='M', mutation='L', external_id='M41L'),
                ResistanceRuleSetMember(id=2, rule_set_id=10, feature_name='RT', feature_id=1, reference_identifier='ref', position=214, reference='T', mutation='Y', external_id='T215Y'),
            ],
        )
        unconf_hit = FormulaRuleHit(
            rule_set=rs_unconf, matched_variants=[ann_a, ann_b], matched_member_ids=['M41L', 'T215Y'],
            frechet_lower=lower, frechet_upper=upper, forced_fraction=forced,
            min_cooccurrence_threshold=0.5, confirmed=False,
            member_frequencies={'M41L': af_a, 'T215Y': af_b}, member_count=2,
        )
        annotations = [ann_a, ann_b]
        if include_confirmed:
            conf_rule = ResistanceRule(
                id=1, feature_name='RT', feature_id=1, drug_name='Lamivudine', drug_id=1,
                reference_identifier='ref', position=183, reference='M', mutation='V',
                phenotype='resistant', source='Stanford',
            )
            ann_c = _make_annotation(
                _make_variant(pos=27, af=0.95), feature='RT', codon_pos=183, ref_aa='M', alt_aa='V',
                af_bin='high', rules=[conf_rule],
            )
            annotations.append(ann_c)
        result = make_profiling_result(
            project_name='HIV', reference_name='ref', sample_name='S1', vcf_name='s1.vcf',
            total_variants=len(annotations), variants_in_cds=len(annotations),
            resistance_hits=1 if include_confirmed else 0,
            annotations=annotations, formula_hits=[],
        )
        result.unconfirmed_formula_hits = [unconf_hit]
        return result

    def test_empty_unconfirmed_emits_zero_extra_dom_or_status_column(self) -> None:
        rule = _make_single_rule()
        ann = _make_annotation(_make_variant(), rules=[rule])
        result = make_profiling_result(
            project_name='HSV', reference_name='ref', sample_name='S1', vcf_name='s1.vcf',
            total_variants=1, variants_in_cds=1, resistance_hits=1, annotations=[ann],
        )
        ctx = build_report_context(result)
        html = render_html(result, context=ctx)

        assert ctx['database_hits']['has_unconfirmed'] is False
        assert ctx['database_hits']['unconfirmed_count'] == 0
        assert ctx['database_hits']['unconfirmed_rows'] == []
        assert ctx['database_hits']['table_rows'] == ctx['database_hits']['rows']
        db_tab_html = html.split('<div id="tab-database-hits"', 1)[1].split('<div id="tab-similarity', 1)[0]
        assert 'data-filter-group="db-hit-status"' not in db_tab_html
        assert 'db-hit-status-th' not in db_tab_html
        assert 'db-hit-row--unconfirmed' not in db_tab_html
        assert 'data-unconfirmed-hidden-notice' not in db_tab_html
        assert 'data-unconfirmed-disclaimer' not in db_tab_html

    @pytest.mark.parametrize('include_confirmed', [False, True], ids=['zero_confirmed', 'with_confirmed'])
    def test_unconfirmed_hits_preserve_strict_isolation_and_render_status_controls(
        self, include_confirmed: bool,
    ) -> None:
        def _attach_confirmed_formula(res: ProfilingResult) -> None:
            rs_conf = ResistanceRuleSet(
                id=20, drug_name='Tenofovir', drug_id=20, phenotype='resistant',
                group_name='conf_combo', logic_expression='(M41L AND T215Y)',
                members=res.unconfirmed_formula_hits[0].rule_set.members,
            )
            res.formula_hits = [FormulaRuleHit(
                rule_set=rs_conf, matched_variants=res.annotations[:2], matched_member_ids=['M41L', 'T215Y'],
                frechet_lower=0.6, frechet_upper=0.8, forced_fraction=0.75,
                min_cooccurrence_threshold=0.5, confirmed=True,
                member_frequencies={'M41L': 0.8, 'T215Y': 0.8}, member_count=2,
            )]

        with_unconf = self._make_unconfirmed_pair_result(
            lower=0.0, upper=0.5, forced=0.0, af_a=0.45, af_b=0.50, include_confirmed=include_confirmed,
        )
        without_unconf = self._make_unconfirmed_pair_result(
            lower=0.0, upper=0.5, forced=0.0, af_a=0.45, af_b=0.50, include_confirmed=include_confirmed,
        )
        if include_confirmed:
            _attach_confirmed_formula(with_unconf)
            _attach_confirmed_formula(without_unconf)
        without_unconf.unconfirmed_formula_hits = []

        algo_cfg = {'name': 'drug_interpretation', 'method': 'by_phenotype'}
        with closing(make_report_db_conn(algo_cfg)) as conn:
            ctx_with = build_report_context(with_unconf, project_conn=conn)
            ctx_without = build_report_context(without_unconf, project_conn=conn)

        for key in ('header', 'summary', 'all_mutations', 'drugs', 'sequence_features'):
            assert ctx_with[key] == ctx_without[key]
        assert _build_pdf_summary_context(with_unconf, ctx_with, None, None, None) == _build_pdf_summary_context(
            without_unconf, ctx_without, None, None, None,
        )
        assert ctx_with['database_hits']['count'] == (2 if include_confirmed else 0)
        assert ctx_with['database_hits']['has_unconfirmed'] is True
        assert ctx_with['database_hits']['unconfirmed_count'] == 1
        assert len(ctx_with['database_hits']['table_rows']) == ctx_with['database_hits']['count'] + 1
        if not include_confirmed:
            assert ctx_with['header']['badge_label'] == 'No mutations found in database'
            assert ctx_with['summary']['db_hits_summary'] == {'total': 0, 'single_rule_hits': 0, 'formula_rule_hits': 0}

        html = render_html(with_unconf, context=ctx_with)
        assert 'data-filter-group="db-hit-status"' in html
        assert 'db-hit-status-th' in html
        assert 'data-status-value="Unconfirmed"' in html
        assert 'data-freq-value="unconfirmed"' in html
        assert 'data-unconfirmed-hidden-notice' in html
        assert 'data-unconfirmed-disclaimer' in html
        assert 'No guaranteed overlap' in html
        assert '0–50%' in html
        assert 'RT: M41L (45%), T215Y (50%)' in html
        if include_confirmed:
            assert 'guaranteed overlap: 60%, forced fraction: 75% &ge; 50%' in html

    def test_distinct_unconfirmed_reasons_for_zero_lower_vs_below_threshold(self) -> None:
        res_zero = self._make_unconfirmed_pair_result(lower=0.0, upper=0.5, forced=0.0, af_a=0.45, af_b=0.50)
        res_low = self._make_unconfirmed_pair_result(lower=0.2, upper=0.6, forced=1 / 3, af_a=0.60, af_b=0.60)

        row_zero = _build_unconfirmed_formula_hits_rows(res_zero)[0]
        row_low = _build_unconfirmed_formula_hits_rows(res_low)[0]

        assert row_zero['unconfirmed_reason_code'] == 'no_guaranteed_overlap'
        assert '0–50%' in row_zero['unconfirmed_reason'] and 'phase unknown' in row_zero['unconfirmed_reason']
        assert row_zero['af_chip_label'] == '0–50%'
        assert row_zero['member_summary'] == 'RT: M41L (45%), T215Y (50%)'

        assert row_low['unconfirmed_reason_code'] == 'below_threshold'
        assert '33.3%' in row_low['unconfirmed_reason'] and '50%' in row_low['unconfirmed_reason']
        assert '20–60%' in row_low['unconfirmed_reason']
        assert row_low['af_chip_label'] == '20–60%'
        assert row_low['member_summary'] == 'RT: M41L (60%), T215Y (60%)'

    def test_drug_kind_label_propagates_to_status_tooltips_and_disclaimer(self) -> None:
        res = self._make_unconfirmed_pair_result(
            lower=0.0, upper=0.5, forced=0.0, af_a=0.5, af_b=0.5, include_confirmed=True,
        )
        with closing(make_report_db_conn(drug_rows=[('Bamlanivimab', 'antibody')])) as conn:
            html = render_html(res, project_conn=conn)

        assert 'excluded from antibody assessment' in html
        assert 'used in antibody assessment' in html
        assert 'Included in antibody assessment' in html
