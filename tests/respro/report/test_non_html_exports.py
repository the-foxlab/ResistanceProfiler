"""Tests for respro.report.non_html_exports (PDF template/drug rows/summary helpers and JSON export)."""

from __future__ import annotations

import dataclasses
import json
from contextlib import closing
from pathlib import Path

from jinja2 import BaseLoader, Environment

from respro.config.cli_settings import CLI_CONFIG, CliAfBinsConfig
from respro.db.models import (
    FormulaRuleHit,
    ProfilingResult,
    Publication,
    ReferenceGroup,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
)
from respro.db.results import load_run_reference_groups, save_run
from respro.db.schema import init_results_db
from respro.report.html.main import build_report_context
from respro.report.non_html_exports import (
    _build_pdf_drug_rows,
    _build_pdf_summary_context,
    _condense_pdf_narrative,
    _load_pdf_template_text,
    export_results,
    write_json,
    write_tsv,
)
from tests.conftest import make_profiling_result
from tests.helpers.db_factory import make_report_db_conn
from tests.helpers.models import make_annotation, make_feature, make_match, make_rule, make_variant


def _sample_result() -> ProfilingResult:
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
        feature_matches=[make_match(feat)],
    )


class TestPdfTemplateAndSummaryHelpers:
    """Autoescape safety for PDF templates and PDF narrative/summary helpers."""

    def test_pdf_template_escapes_user_title_and_preserves_bundled_css(self) -> None:
        malicious = '<script>alert(1)</script>'
        result = make_profiling_result(
            project_name='Test', reference_name='ref', reference_length_nt=1000,
            sample_name=malicious, vcf_name='safe.vcf',
            total_variants=0, variants_in_cds=0, resistance_hits=0, annotations=[],
        )
        ctx = build_report_context(result, similarity_high=1, similarity_moderate=0)
        env = Environment(loader=BaseLoader(), autoescape=True)
        rendered = env.from_string(_load_pdf_template_text()).render(
            context=ctx, print_css='.report-container { color: red; }',
        )
        assert malicious not in rendered
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in rendered
        assert '.report-container { color: red; }' in rendered
        assert '&lt;style&gt;' not in rendered

    def test_condense_narrative_and_empty_pdf_summary_context(self) -> None:
        assert _condense_pdf_narrative('Para one.<br><br>Drugs assessed as resistant: DrugA.') == 'Para one.'
        empty_res = ProfilingResult(project_name='p', sample_name='s', vcf_name='s.vcf')
        pdf_ctx = _build_pdf_summary_context(
            empty_res,
            {'summary': {'narrative': '', 'has_narrative': False, 'drug_table': {'rows': []}}, 'is_multi_species': False},
            None, None, None,
        )
        assert pdf_ctx['summary']['has_narrative'] is False

    def test_pdf_template_renders_resolved_drug_kind_labels_and_empty_state(self) -> None:
        with closing(make_report_db_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            drug_rows=[('nirsevimab', 'antibody')],
        )) as conn:
            env = Environment(loader=BaseLoader(), autoescape=True)
            pdf_ctx = _build_pdf_summary_context(_sample_result(), None, conn, None, None)
            rendered = env.from_string(_load_pdf_template_text()).render(context=pdf_ctx, print_css='')
            assert '<div class="section-title">Antibody Summary</div>' in rendered
            assert '<th>Antibody</th>' in rendered

            empty_res = ProfilingResult(project_name='p', sample_name='s', vcf_name='s.vcf')
            empty_ctx = _build_pdf_summary_context(empty_res, None, conn, None, None)
            rendered_empty = env.from_string(_load_pdf_template_text()).render(context=empty_ctx, print_css='')
            assert 'No antibody interpretation rows available.' in rendered_empty


class TestBuildPdfDrugRows:
    """Field mapping and badge-class normalization in _build_pdf_drug_rows."""

    def test_single_method_by_phenotype_normalizes_badges_and_dashes(self) -> None:
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, depth=200), codon_pos=2, af_bin='high',
            rule_matches=[make_rule(reference_identifier='ref', position=2)],
        )
        res = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000,
            total_variants=1, variants_in_cds=1, resistance_hits=1, annotations=[ann],
        )
        conn = make_report_db_conn({'name': 'drug_interpretation', 'method': 'by_phenotype'})
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn)
        row = _build_pdf_drug_rows(ctx['summary']['drug_table'])[0]
        assert row['method_badge_classes_by_method']['by_phenotype'] == 'is-resistant'
        assert row['ic50_display'] == '\u2014'
        assert row['fold_ic50_display'] == '\u2014'

    def test_by_ic50_picks_highest_ic50_and_exposes_value_header(self) -> None:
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
        res = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000,
            total_variants=2, variants_in_cds=2, resistance_hits=2, annotations=anns,
        )
        conn = make_report_db_conn({
            'name': 'drug_interpretation', 'method': 'by_ic50',
            'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 5.0},
        })
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn)
        drug_table = ctx['summary']['drug_table']
        row = _build_pdf_drug_rows(drug_table)[0]
        assert row['ic50_display'] == '12'
        assert row['fold_ic50_display'] == '\u2014'
        ic50_label = next(ml for ml in drug_table['method_labels'] if ml['method'] == 'by_ic50')
        assert ic50_label['value_header'] == 'Highest IC50'
        assert ic50_label['value_field'] == 'ic50_display'

    def test_multi_method_badge_classes_and_final_assessment(self) -> None:
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, depth=200), codon_pos=2, af_bin='high',
            rule_matches=[make_rule(reference_identifier='ref', position=2, ic50='8.0', fold_ic50='6.0')],
        )
        res = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000,
            total_variants=1, variants_in_cds=1, resistance_hits=1, annotations=[ann],
        )
        conn = make_report_db_conn(
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            {'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 5.0}},
        )
        ctx = build_report_context(res, similarity_high=1, similarity_moderate=0, project_conn=conn)
        row = _build_pdf_drug_rows(ctx['summary']['drug_table'])[0]
        assert row['method_badge_classes_by_method'] == {
            'by_phenotype': 'is-resistant',
            'by_ic50': 'is-intermediate',
        }
        assert row['assessment_badge_class'] == 'is-resistant'


class TestJsonExportAndCrossExportConsistency:
    """JSON export top-level schema and consistency with HTML export."""

    def test_json_export_schema_and_html_consistency(self, tmp_path: Path) -> None:
        result = _sample_result()
        html_path = tmp_path / 'sample.report.html'
        outputs = export_results(
            result, tmp_path, extra_export_formats={'json'}, output_html_path=html_path,
            project_db_path=tmp_path / 'nested' / 'my_project.db',
        )
        raw_text = outputs['json'].read_text(encoding='utf-8')
        assert str(tmp_path) not in raw_text
        payload = json.loads(raw_text)
        assert set(payload.keys()) == {
            'format_version', 'provenance', 'run', 'variant_result', 'coverage_gap',
            'formula_rule_hit', 'sample_classification', 'references',
        }
        assert payload['format_version'] == 2
        assert payload['run']['project_db_path'] == 'my_project.db'
        assert isinstance(payload['provenance'], dict)
        assert isinstance(payload['run'], dict)
        for key in ('variant_result', 'coverage_gap', 'formula_rule_hit', 'sample_classification', 'references'):
            assert isinstance(payload[key], list)

        html = html_path.read_text(encoding='utf-8')
        assert payload['run']['sample_name'] == result.sample_name
        assert payload['run']['reference_name'] == result.reference_name
        assert payload['run']['sample_name'] in html
        assert payload['run']['reference_name'] in html
        assert str(len(payload['variant_result'])) in html

    def test_json_export_is_deterministic_and_preserves_explicit_provenance(self, tmp_path: Path) -> None:
        result = _sample_result()
        custom_prov = {
            'respro_version': '0.3.3',
            'project_content_hash': 'a' * 64,
            'config_digest': 'b' * 64,
            'inputs': {'vcf': {'filename': 'orig.vcf', 'sha256': 'c' * 64}},
        }
        p1 = write_json(result, tmp_path / 'r1.results.json', project_db_path=tmp_path / 'dir_one' / 'demo.db', provenance=custom_prov)
        p2 = write_json(result, tmp_path / 'r2.results.json', project_db_path=tmp_path / 'dir_two' / 'demo.db', provenance=custom_prov)
        bytes_1, bytes_2 = p1.read_bytes(), p2.read_bytes()
        assert bytes_1 == bytes_2
        payload = json.loads(bytes_1.decode('utf-8'))
        assert payload['provenance'] == custom_prov
        assert payload['run']['project_db_path'] == 'demo.db'

    def test_export_results_forwards_custom_cfg_and_normalizes_profiled_features_with_save_run(
        self, tmp_path: Path,
    ) -> None:
        padded_feat = make_feature(name=' gag ', protein='Gag')
        blank_feat = make_feature(id=2, name='   ', protein='Blank')
        rg = ReferenceGroup(
            reference_name='ref', reference_id=1, organism='test', reference_length_nt=100,
            query_name='q1', query_sequence='ATGAAAGCTTAA',
            feature_matches=[make_match(padded_feat), make_match(blank_feat)],
        )
        result = ProfilingResult(
            project_name='Test', sample_name='S1', vcf_name='s.vcf',
            references=[rg],
        )
        custom_cfg = dataclasses.replace(
            CLI_CONFIG,
            af_bins=CliAfBinsConfig(high=(0.60, 1.0), intermediate=(0.10, 0.59), low=(0.0, 0.09)),
        )
        with closing(make_report_db_conn(include_project=True)) as pconn:
            out_default = export_results(
                result, tmp_path / 'default', project_conn=pconn,
                extra_export_formats={'json'}, output_html_path=tmp_path / 'default' / 's.report.html',
            )
            out_custom = export_results(
                result, tmp_path / 'custom', project_conn=pconn, cfg=custom_cfg,
                extra_export_formats={'json'}, output_html_path=tmp_path / 'custom' / 's.report.html',
            )
            with closing(init_results_db(tmp_path / 'res.db')) as rconn:
                run_id = save_run(rconn, tmp_path / 'proj.db', pconn, result)
                db_groups = load_run_reference_groups(rconn, run_id)

        payload_default = json.loads(out_default['json'].read_text(encoding='utf-8'))
        payload_custom = json.loads(out_custom['json'].read_text(encoding='utf-8'))
        assert payload_custom['provenance']['config_digest'] != payload_default['provenance']['config_digest']
        assert payload_custom['references'][0]['profiled_feature_names'] == ['gag']
        assert db_groups[0]['profiled_feature_names'] == ['gag']

    def test_write_tsv_is_byte_identical_with_unconfirmed_formula_hits(self, tmp_path: Path) -> None:
        base_result = _sample_result()
        with_unconf = _sample_result()
        rs = ResistanceRuleSet(
            id=9, drug_name='ComboDrug', drug_id=9, phenotype='resistant',
            group_name='c1', logic_expression='(M1 AND M2)',
            members=[
                ResistanceRuleSetMember(
                    id=1, rule_set_id=9, feature_name='gag', feature_id=1,
                    reference_identifier='tiny_ref', position=2, reference='K', mutation='E', external_id='M1',
                ),
            ],
        )
        with_unconf.unconfirmed_formula_hits = [
            FormulaRuleHit(
                rule_set=rs, matched_variants=with_unconf.annotations, matched_member_ids=['M1'],
                frechet_lower=0.0, frechet_upper=0.5, forced_fraction=0.0,
                min_cooccurrence_threshold=0.5, confirmed=False,
                member_frequencies={'M1': 0.5}, member_count=1,
            ),
        ]

        tsv_base = write_tsv(base_result, tmp_path / 'base.results.tsv')
        tsv_unconf = write_tsv(with_unconf, tmp_path / 'unconf.results.tsv')
        assert tsv_base.read_bytes() == tsv_unconf.read_bytes()
