"""Tests for respro.report.plots (tracks, split features, coverage gap bounds, mat_peptide layouts, multi-ref scoping)."""

from __future__ import annotations

import matplotlib.pyplot as plt
import pytest

from respro.db.models import (
    CoverageGap,
    FeatureRecord,
    FeatureSegment,
    ProfilingResult,
    ReferenceGroup,
)
from respro.report.plots import (
    _assign_feature_tracks,
    _build_lollipop_figure,
    _coverage_gap_nt_bounds,
    _draw_feature_track,
    _draw_genome_overview,
    render_lollipop_plot_bytes,
)
from tests.conftest import make_profiling_result
from tests.helpers.models import (
    make_annotation,
    make_feature,
    make_match,
    make_rule,
    make_variant,
)


def _split_ul30() -> FeatureRecord:
    return make_feature(
        name='UL30', protein='UL30', start=10, end=36, strand='-', nt_sequence='A' * 12,
        segments=(
            FeatureSegment(segment_index=0, start=30, end=36),
            FeatureSegment(segment_index=1, start=10, end=16),
        ),
    )


def _mat_peptide(name: str, start: int, end: int, *, parent: str = 'pol', fid: int = 20) -> FeatureRecord:
    return make_feature(
        id=fid, name=name, protein=name, start=start, end=end,
        nt_sequence='A' * (end - start), feature_type='mat_peptide', parent_feature_name=parent,
    )


def _hit_result_for_features(feature_names: list[str]) -> ProfilingResult:
    annotations = [
        make_annotation(
            make_variant(chrom='ref', pos=100 + idx),
            feature_name=fname, codon_pos=5, af_bin='high',
            rule_matches=[make_rule(id=idx, feature_name=fname, feature_id=20 + idx, reference_identifier='ref', position=5)],
        )
        for idx, fname in enumerate(feature_names, start=1)
    ]
    return make_profiling_result(
        project_name='Test', organism='test', reference_name='ref', reference_length_nt=5000,
        sample_name='S1', vcf_name='test.vcf',
        total_variants=len(annotations), variants_in_cds=len(annotations),
        resistance_hits=len(annotations), annotations=annotations,
    )


class TestSplitFeatureAndTrackLayout:
    """Split-exon rendering, track assignment, and reverse-strand coverage gap bounds."""

    def test_genome_overview_draws_one_block_per_segment_in_genomic_order(self) -> None:
        feat = _split_ul30()
        fig, ax = plt.subplots()
        try:
            _draw_genome_overview(ax, [feat], {feat.name}, reference_length_nt=50)
            assert [r.get_x() for r in ax.patches] == [11, 31]
            assert [r.get_width() for r in ax.patches] == [6, 6]
            assert [t.get_text() for t in ax.texts] == ['UL30']
        finally:
            plt.close(fig)

    def test_feature_track_draws_full_box_and_intron_gap(self) -> None:
        feat = _split_ul30()
        fig, ax = plt.subplots()
        try:
            _draw_feature_track(ax, feat)
            assert [r.get_x() for r in ax.patches] == [11, 17]
            assert [r.get_width() for r in ax.patches] == [26, 14]
            assert [t.get_text() for t in ax.texts] == ['← UL30 ←']
        finally:
            plt.close(fig)

    @pytest.mark.parametrize(
        ('feat_a', 'feat_b', 'expected'),
        [
            pytest.param(
                make_feature(
                    id=1, name='fa', protein='FA', start=10, end=100, nt_sequence='',
                    segments=(FeatureSegment(0, 10, 20), FeatureSegment(1, 30, 40)),
                ),
                make_feature(id=2, name='fb', protein='FB', start=50, end=70, nt_sequence=''),
                {'fa': 0, 'fb': 0},
                id='uses_plotted_segment_span',
            ),
            pytest.param(
                make_feature(id=1, name='fa', protein='FA', start=0, end=50, nt_sequence=''),
                make_feature(id=2, name='fb', protein='FB', start=30, end=80, nt_sequence=''),
                {'fa': 0, 'fb': 1},
                id='overlapping_separate_tracks',
            ),
        ],
    )
    def test_assign_feature_tracks(self, feat_a: FeatureRecord, feat_b: FeatureRecord, expected: dict[str, int]) -> None:
        assert _assign_feature_tracks([feat_a, feat_b]) == expected

    def test_reverse_strand_coverage_gap_bounds_include_terminal_codons(self) -> None:
        feat = make_feature(name='REV', protein='Rev', start=100, end=130, strand='-', nt_sequence='A' * 30)
        gap = CoverageGap(feature_name='REV', codon_start=0, codon_end=2)
        assert _coverage_gap_nt_bounds(feat, gap) == (121, 130)


class TestMatPeptidePlotLogic:
    """mat_peptide plot row layouts, parent CDS highlights, and boundary overlays."""

    def test_single_mat_peptide_layout_titles_and_parent_highlight(self) -> None:
        parent = make_feature(id=10, name='pol', protein='Pol', start=0, end=3000, nt_sequence='A' * 3000)
        mp = _mat_peptide('p2', 100, 500)
        fig = _build_lollipop_figure(_hit_result_for_features(['p2']), [parent, mp])
        try:
            assert fig is not None
            assert len(fig.axes) == 4
            titles = [ax.get_title(loc='left') or ax.get_title() for ax in fig.axes]
            assert titles[0] == 'p2 variants'
            assert titles.count('Genome overview') == 1
            assert titles.count('CDS overview') + titles.count('Mature Peptide overview') == 2
            assert 'pol' in [t.get_text() for t in fig.axes[-1].texts]

            parent_track = next(
                ax for ax in fig.axes if ax.get_title(loc='left') == 'CDS overview' and ax.get_ylim()[1] > 1.2
            )
            assert 'p2' in [t.get_text() for t in parent_track.texts]
        finally:
            if fig:
                plt.close(fig)

    @pytest.mark.parametrize(
        ('same_parent', 'exp_axes', 'exp_overviews', 'exp_parent_tracks', 'peptides'),
        [
            pytest.param(True, 6, 3, 1, ['p2', 'p7'], id='same_parent_shared_track'),
            pytest.param(False, 7, 4, 2, ['p2', 'gp120'], id='different_parents_two_tracks'),
        ],
    )
    def test_multi_mat_peptide_parent_track_grouping(
        self,
        same_parent: bool,
        exp_axes: int,
        exp_overviews: int,
        exp_parent_tracks: int,
        peptides: list[str],
    ) -> None:
        parent_a = make_feature(id=10, name='pol', protein='Pol', start=0, end=3000, nt_sequence='A' * 3000)
        if same_parent:
            features = [parent_a, _mat_peptide('p2', 0, 500, fid=20), _mat_peptide('p7', 500, 1000, fid=21)]
        else:
            parent_b = make_feature(id=11, name='env', protein='Env', start=3000, end=6000, nt_sequence='A' * 3000)
            features = [
                parent_a, parent_b,
                _mat_peptide('p2', 0, 500, parent='pol', fid=20),
                _mat_peptide('gp120', 3000, 4500, parent='env', fid=21),
            ]
        fig = _build_lollipop_figure(_hit_result_for_features(peptides), features)
        try:
            assert fig is not None
            assert len(fig.axes) == exp_axes
            titles = [ax.get_title(loc='left') or ax.get_title() for ax in fig.axes]
            assert titles.count('Genome overview') == 1
            assert titles.count('CDS overview') + titles.count('Mature Peptide overview') == exp_overviews
            for p in peptides:
                assert f'{p} variants' in titles
            parent_tracks = [
                ax for ax in fig.axes if ax.get_title(loc='left') == 'CDS overview' and ax.get_ylim()[1] > 1.2
            ]
            assert len(parent_tracks) == exp_parent_tracks
            track_texts = [[t.get_text() for t in ax.texts] for ax in parent_tracks]
            for p in peptides:
                assert any(p in texts for texts in track_texts)
        finally:
            if fig:
                plt.close(fig)

    def test_cds_track_draws_mat_peptide_separators_and_labels(self) -> None:
        parent = make_feature(id=10, name='pol', protein='Pol', start=0, end=3000, nt_sequence='A' * 3000)
        mp1 = _mat_peptide('p2', 0, 500, fid=20)
        mp2 = _mat_peptide('p7', 500, 1000, fid=21)
        fig, ax = plt.subplots()
        try:
            _draw_feature_track(ax, parent, mat_peptide_overlays=[mp1, mp2], rule_feature_names={'P2'})
            vline_xs = {
                int(round(float(seg[0][0])))
                for col in ax.collections
                if hasattr(col, 'get_segments')
                for seg in col.get_segments()
                if len(seg) == 2 and seg[0][0] == seg[1][0] and seg[0][1] != seg[1][1]
            }
            assert vline_xs == {1, 501, 1001}
            text_labels = [t.get_text() for t in ax.texts]
            assert 'p2' in text_labels and 'p7' in text_labels
        finally:
            plt.close(fig)


class TestMultiReferencePlotScoping:
    """Per-reference annotation scoping and targeted-sequencing merging in lollipop plots."""

    @staticmethod
    def _build_two_chrom_result(*, shared_reference_id: bool) -> tuple[ProfilingResult, list[FeatureRecord]]:
        fname = 'gag' if shared_reference_id else 'UL23'
        feat_a = make_feature(id=1, reference_id=1, name=fname, protein='P')
        feat_b = feat_a if shared_reference_id else make_feature(id=2, reference_id=2, name=fname, protein='P')
        ref_b_name = 'refA' if shared_reference_id else 'refB'
        ref_b_id = 1 if shared_reference_id else 2
        ann_a = make_annotation(
            make_variant(chrom='chrom_a', pos=3, ref='A', alt='G'),
            feature_name=fname, codon_pos=1, ref_aa='A', alt_aa='B', af_bin='high',
            rule_matches=[make_rule(id=1, feature_name=fname, feature_id=1, drug_name='DrugA', reference_identifier='refA', position=2, reference='A', mutation='B')],
        )
        ann_b = make_annotation(
            make_variant(chrom='chrom_b', pos=6, ref='C', alt='T'),
            feature_name=fname, codon_pos=2, ref_codon='CCC', alt_codon='CAC', ref_aa='C', alt_aa='D', af_bin='high',
            rule_matches=[make_rule(id=2, feature_name=fname, feature_id=feat_b.id, drug_name='DrugB', drug_id=2, reference_identifier=ref_b_name, position=3, reference='C', mutation='D')],
        )
        references = [
            ReferenceGroup(
                reference_name='refA', reference_id=1, organism='Organism A',
                reference_length_nt=1000, query_name='chrom_a', query_sequence='ATGAAAGCTTAA',
                features=[feat_a], rule_feature_names={fname}, feature_matches=[make_match(feat_a)],
            ),
            ReferenceGroup(
                reference_name=ref_b_name, reference_id=ref_b_id,
                organism='Organism A' if shared_reference_id else 'Organism B',
                reference_length_nt=1000, query_name='chrom_b', query_sequence='ATGAAAGCTTAA',
                features=[feat_b], rule_feature_names={fname}, feature_matches=[make_match(feat_b)],
            ),
        ]
        result = ProfilingResult(
            project_name='Multi', organism='Organism A', sample_name='samp', vcf_name='in.vcf',
            total_variants=2, variants_in_cds=2, resistance_hits=2,
            annotations=[ann_a, ann_b], references=references,
        )
        return result, ([feat_a] if shared_reference_id else [feat_a, feat_b])

    def test_distinct_references_do_not_leak_same_named_feature_annotations(self) -> None:
        result, features = self._build_two_chrom_result(shared_reference_id=False)
        svg = (render_lollipop_plot_bytes(result, features, fmt='svg') or b'').decode('utf-8', errors='replace')
        assert 'refA' in svg and 'refB' in svg
        assert svg.count('A2B') == 1
        assert svg.count('C3D') == 1

    def test_targeted_sequencing_merges_chroms_sharing_reference_id(self) -> None:
        result, features = self._build_two_chrom_result(shared_reference_id=True)
        svg = (render_lollipop_plot_bytes(result, features, fmt='svg') or b'').decode('utf-8', errors='replace')
        assert svg.count('refA') == 1
        assert 'A2B' in svg and 'C3D' in svg


class TestLollipopSvgLegendsAndDeterminism:
    """Coverage-gap/intron legend toggling and hash-seed-independent SVG determinism."""

    def test_svg_non_covered_and_intron_legend_presence(self) -> None:
        feat = make_feature(name='gag', protein='Gag')
        ann = make_annotation(
            make_variant(chrom='ref', pos=3), feature_name='gag', codon_pos=2, af_bin='high',
            rule_matches=[make_rule(reference_identifier='tiny_ref', position=2)],
        )
        res = make_profiling_result(
            project_name='Test', organism='test', reference_name='ref', reference_length_nt=12000,
            sample_name='S1', vcf_name='test.vcf', total_variants=1, variants_in_cds=1,
            resistance_hits=1, annotations=[ann], query_sequence='ATGAAAGCTTAA',
            feature_matches=[make_match(feat)],
        )
        svg_no_gaps = render_lollipop_plot_bytes(res, [feat], fmt='svg')
        assert svg_no_gaps is not None
        assert b'non covered' not in svg_no_gaps
        assert b'Intron (non-coding)' not in svg_no_gaps

        res.coverage_gaps = [CoverageGap(feature_name='gag', codon_start=2, codon_end=2)]
        svg_gaps = render_lollipop_plot_bytes(res, [feat], fmt='svg')
        assert svg_gaps is not None
        assert b'non covered' in svg_gaps
        assert b'#6b7280' in svg_gaps
        assert b'opacity: 0.12' in svg_gaps

    def test_svg_plot_deterministic_across_subprocesses(self) -> None:
        import os
        import subprocess
        import sys
        import textwrap

        script = textwrap.dedent("""\
            import sys
            from respro.db.models import AnnotatedVariant, FeatureRecord, ProfilingResult, VariantCall
            from respro.report.plots import render_lollipop_plot_bytes
            feat = FeatureRecord(id=1, reference_id=1, name='gag', protein='Gag', start=0, end=90, strand='+', nt_sequence='ATG' * 30)
            ann = AnnotatedVariant(
                variant=VariantCall(chrom='r', pos=3, ref='A', alt='G', allele_freq=0.9),
                feature_name='gag', codon_pos=1, ref_aa='K', alt_aa='E', consequence='missense',
            )
            res = ProfilingResult(project_name='p', sample_name='s', vcf_name='s.vcf', annotations=[ann])
            data = render_lollipop_plot_bytes(res, [feat], fmt='svg')
            assert data is not None
            sys.stdout.buffer.write(data)
        """)
        out1 = subprocess.check_output([sys.executable, '-c', script], env={**os.environ, 'PYTHONHASHSEED': '1'})
        out2 = subprocess.check_output([sys.executable, '-c', script], env={**os.environ, 'PYTHONHASHSEED': '42'})
        assert out1 == out2
        assert b'<dc:date>' not in out1
