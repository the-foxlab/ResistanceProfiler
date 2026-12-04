"""Tests for respro.report.alignment_visualization (FASTA/VCF mini-alignments, indels, combined codons, ref mismatches)."""

from __future__ import annotations

import re

import pytest
from Bio.Seq import Seq

from respro.db.models import CodonState
from respro.report.alignment_visualization import (
    FeatureAlignment,
    _affected_nt_positions,
    _apply_vcf_overlay,
    build_alignment_html,
    build_feature_alignments,
)
from tests.helpers.models import make_annotation, make_feature, make_match, make_variant


def _make_alignment(
    nt_sequence: str,
    query: str | None = None,
    *,
    name: str = 'F',
    start: int = 0,
    strand: str = '+',
    match_strand: str | None = None,
    cigar: str | None = None,
    identity: float = 1.0,
):
    feat = make_feature(name=name, start=start, nt_sequence=nt_sequence, strand=strand)
    q = nt_sequence if query is None else query
    m = make_match(
        feat,
        identity=identity,
        query_end=len(q),
        strand=strand if match_strand is None else match_strand,
        cigar=f'{len(nt_sequence)}M' if cigar is None else cigar,
    )
    return build_feature_alignments(q, [m])[name]


def _extract_query_seq(html: str) -> str:
    m = re.search(
        r"<span class='aln-label'>(?:Query|FASTA)</span><span class='aln-seq'>(.*?)</span></div>",
        html,
    )
    assert m is not None
    return ''.join(re.findall(r"<span class='aln-cell[^']*'>([^<]+)</span>", m.group(1)))


class TestBuildAlignmentHtmlFasta:
    """FASTA-mode alignment bars, SNP/synonymous highlights, and CIGAR indels."""

    def test_fasta_snp_renders_match_bars_and_highlights_aligned_base(self) -> None:
        aln = _make_alignment('AAACCCGGG', 'AAATCCGGG', name='FASTA')
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, ref='CCC', alt='TCC', allele_freq=0.0, depth=0),
            feature_name='FASTA', codon_pos=1, ref_codon='CCC', alt_codon='TCC',
            ref_aa='P', alt_aa='S', af_bin='high', is_fasta_mode=True,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert html.count("<span class='aln-cell aln-match-cell'>|</span>") == 8
        assert "<span class='aln-cell aln-affected'>T</span>" in html

    def test_fasta_synonymous_snp_highlights_anchor_base(self) -> None:
        aln = _make_alignment('AAACCCGGG', 'AAATCCGGG', name='FASTASYN')
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, ref='C', alt='T', allele_freq=0.0, depth=0),
            feature_name='FASTASYN', codon_pos=1, ref_codon='GGC', alt_codon='GGC',
            ref_aa='G', alt_aa='G', consequence='synonymous', af_bin='high', is_fasta_mode=True,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert html.count('aln-cell aln-affected') == 1
        assert "<span class='aln-cell aln-affected'>T</span>" in html

    def test_fasta_mode_iupac_base_is_not_overwritten(self) -> None:
        aln = _make_alignment('AAACCCGGG', 'AAAYCCGGG', name='IUPAC', identity=8 / 9)
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, ref='C', alt='T', allele_freq=0.5, depth=0),
            feature_name='IUPAC', codon_pos=1, is_fasta_mode=True,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert _extract_query_seq(html) == 'AAAYCCGGG'
        assert "<span class='aln-cell aln-affected'>Y</span>" in html

    @pytest.mark.parametrize(
        ('name', 'nt_seq', 'query', 'strand', 'match_strand', 'cigar', 'pos', 'ref', 'alt', 'codon_pos', 'consequence', 'ctx', 'expected_char', 'is_fasta'),
        [
            pytest.param('UL23', 'ATGACCCCCAAGGCC', 'ATGACCCCAAGGCC', '+', '+', '8M1D6M', 7, 'CC', 'C', 2, 'deletion', 2, '-', False, id='cigar_deletion'),
            pytest.param('UL23', 'TAGCGTGGGCATTTTCTG', 'TAGCGTGGCATTTTCTG', '+', '+', '6M1D12M', 5, 'TG', 'T', 1, 'frameshift', 2, '-', True, id='fasta_frameshift_del'),
            pytest.param('UL23INS', 'ATGCCCAAAGGG', 'ATGCGCCCAAAGGG', '+', '+', '4M1I8M', 3, 'C', 'CG', 1, 'insertion', 1, 'G', True, id='fasta_insertion'),
            pytest.param('REVDEL', 'ATGGGGTTT', str(Seq('ATGGGTTT').reverse_complement()), '-', '-', '3M1D5M', 4, 'CC', 'C', 1, 'frameshift', 1, '-', True, id='fasta_rev_frameshift_del'),
        ],
    )
    def test_cigar_indel_highlights_exact_column(
        self,
        name: str,
        nt_seq: str,
        query: str,
        strand: str,
        match_strand: str,
        cigar: str,
        pos: int,
        ref: str,
        alt: str,
        codon_pos: int,
        consequence: str,
        ctx: int,
        expected_char: str,
        is_fasta: bool,
    ) -> None:
        aln = _make_alignment(nt_seq, query, name=name, strand=strand, match_strand=match_strand, cigar=cigar)
        ann = make_annotation(
            make_variant(chrom='ref', pos=pos, ref=ref, alt=alt, allele_freq=0.0, depth=0),
            feature_name=name, codon_pos=codon_pos, consequence=consequence, is_fasta_mode=is_fasta,
        )
        html = str(build_alignment_html(ann, aln, context_codons=ctx))
        assert 'aln-mutation' not in html
        assert html.count('aln-cell aln-affected') == 1
        assert f"<span class='aln-cell aln-affected'>{expected_char}</span>" in html

    def test_reverse_feature_codon_spacing_follows_cds_direction(self) -> None:
        aln = _make_alignment('AAACCCGGG', 'AAACCCGGG', name='REV', strand='-', match_strand='+')
        ann = make_annotation(
            make_variant(chrom='ref', pos=4, ref='C', alt='T', allele_freq=0.0, depth=0),
            feature_name='REV', codon_pos=1, ref_codon='CCC', alt_codon='CTC', ref_aa='P', alt_aa='L',
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert (
            "<span class='aln-cell'>C</span><span class='aln-cell'>C</span>"
            "<span class='aln-cell'>C</span><span class='aln-sep'></span>"
        ) in html


class TestBuildAlignmentHtmlVcfOverlay:
    """VCF-mode overlay for SNPs, deletions, insertions, and long deletion context expansion."""

    def test_vcf_snp_overlay_renders_match_bars_and_highlights_anchor(self) -> None:
        aln = _make_alignment('AAACCCGGG', name='VCF', start=100)
        ann = make_annotation(
            make_variant(chrom='ref', pos=103, ref='C', alt='T', allele_freq=0.0, depth=0),
            feature_name='VCF', codon_pos=1, af_bin='high', is_fasta_mode=False,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert "<span class='aln-label'>Query</span>" in html
        assert html.count("<span class='aln-cell aln-match-cell'>|</span>") == 8
        assert "<span class='aln-cell aln-affected'>T</span>" in html

    @pytest.mark.parametrize(
        ('pos', 'ref', 'alt', 'consequence', 'expected_char'),
        [
            pytest.param(3, 'CC', 'C', 'deletion', '-', id='deletion_gap_after_anchor'),
            pytest.param(3, 'C', 'CG', 'insertion', 'G', id='insertion_does_not_highlight_anchor'),
        ],
    )
    def test_vcf_indel_highlights_only_indel_column_not_anchor(
        self, pos: int, ref: str, alt: str, consequence: str, expected_char: str,
    ) -> None:
        aln = _make_alignment('ATGCCCAAAGGG', name='INDEL')
        ann = make_annotation(
            make_variant(chrom='ref', pos=pos, ref=ref, alt=alt, allele_freq=0.0, depth=0),
            feature_name='INDEL', codon_pos=1, consequence=consequence, is_fasta_mode=False,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert html.count('aln-cell aln-affected') == 1
        assert f"<span class='aln-cell aln-affected'>{expected_char}</span>" in html

    @pytest.mark.parametrize(
        ('start', 'strand', 'match_strand', 'pos', 'codon_pos'),
        [
            pytest.param(0, '+', '+', 3, 1, id='plus_strand'),
            pytest.param(100, '-', '+', 120, 3, id='minus_strand'),
        ],
    )
    def test_vcf_long_deletion_expands_alignment_context(
        self, start: int, strand: str, match_strand: str, pos: int, codon_pos: int,
    ) -> None:
        aln = _make_alignment('A' * 30, name='DLONG', start=start, strand=strand, match_strand=match_strand)
        ann = make_annotation(
            make_variant(chrom='ref', pos=pos, ref='A' * 10, alt='A', allele_freq=0.0, depth=0),
            feature_name='DLONG', codon_pos=codon_pos, consequence='deletion', is_fasta_mode=False,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert html.count("<span class='aln-cell aln-affected'>-</span>") == 9


class TestCombinedCodonMemberAlignment:
    """Combined-codon members highlight and overlay only their own SNP without partner labels."""

    @staticmethod
    def _combined_state() -> list[CodonState]:
        return [
            CodonState(
                alt_codon='ACG', alt_aa='T', lower=0.5, upper=0.5,
                forced_fraction=1.0, accepted=True, member_indices=(0, 1),
            )
        ]

    @pytest.mark.parametrize(
        ('pos', 'ref', 'alt', 'expected_set'),
        [
            pytest.param(3, 'T', 'A', {3}, id='first_member_pos3'),
            pytest.param(5, 'T', 'G', {5}, id='partner_member_pos5'),
        ],
    )
    def test_affected_nt_positions_plus_strand_highlights_only_own_snp(
        self, pos: int, ref: str, alt: str, expected_set: set[int],
    ) -> None:
        aln = _make_alignment('ATGTCTAAAAAA', name='COMB')
        ann = make_annotation(
            make_variant(chrom='ref', pos=pos, ref=ref, alt=alt, allele_freq=0.0, depth=0),
            feature_name='COMB', codon_pos=1, ref_codon='TCT', alt_codon='ACG',
            ref_aa='S', alt_aa='T', is_combined_codon_event=True,
            combined_member_count=2, combined_states=self._combined_state(),
        )
        affected = _affected_nt_positions(ann, aln, aln.codon_start + ann.codon_pos * 3)
        assert affected == expected_set

    def test_affected_nt_positions_minus_strand_maps_to_native_pos(self) -> None:
        query = str(Seq('AAATCCGGG').reverse_complement())
        aln = _make_alignment('AAACCCGGG', query, name='RCOMB', strand='-', match_strand='+')
        ann = make_annotation(
            make_variant(chrom='ref', pos=5, ref='C', alt='T', allele_freq=0.0, depth=0),
            feature_name='RCOMB', codon_pos=1, ref_codon='CCC', alt_codon='CTC',
            ref_aa='P', alt_aa='L', is_combined_codon_event=True, combined_member_count=2,
        )
        assert _affected_nt_positions(ann, aln, aln.codon_start + ann.codon_pos * 3) == {5}

    @pytest.mark.parametrize('is_combined', [True, False], ids=['combined_member', 'single_snp'])
    def test_alignment_html_has_no_partner_label(self, is_combined: bool) -> None:
        aln = _make_alignment('ATGTCTAAAAAA', name='COMB')
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, ref='T', alt='A', allele_freq=0.0, depth=0),
            feature_name='COMB', codon_pos=1, ref_codon='TCT',
            alt_codon='ACG' if is_combined else 'ACT',
            ref_aa='S', alt_aa='T',
            is_combined_codon_event=is_combined,
            combined_member_count=2 if is_combined else 1,
            combined_states=self._combined_state() if is_combined else [],
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert 'partner' not in html.lower()
        assert "<span class='aln-cell aln-affected'>A</span>" in html

    def test_apply_vcf_overlay_plus_strand_overlays_only_own_snp(self) -> None:
        aln = _make_alignment('ATGTCTAAAAAA', name='VOVER')
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, ref='T', alt='A', allele_freq=0.0, depth=0),
            feature_name='VOVER', codon_pos=1, ref_codon='TCT', alt_codon='ACG',
            ref_aa='S', alt_aa='T', is_combined_codon_event=True,
            combined_member_count=2, is_fasta_mode=False,
        )
        _, new_query, _, _, _ = _apply_vcf_overlay(
            ann, aln, aln.aligned_ref, aln.aligned_query,
            aln.aln_coding_pos, aln.aln_native_pos, aln.aln_native_anchor_pos,
        )
        pos_map = {cpos: new_query[i] for i, cpos in enumerate(aln.aln_coding_pos) if cpos in (3, 4, 5)}
        assert pos_map == {3: 'A', 4: 'C', 5: 'T'}

    def test_apply_vcf_overlay_minus_strand_writes_native_alt(self) -> None:
        query = str(Seq('AAACCCGGG').reverse_complement())
        aln = _make_alignment('AAACCCGGG', query, name='RCOMB2', strand='-', match_strand='+')
        ann = make_annotation(
            make_variant(chrom='ref', pos=5, ref='C', alt='T', allele_freq=0.0, depth=0),
            feature_name='RCOMB2', codon_pos=1, ref_codon='CCC', alt_codon='CTC',
            ref_aa='P', alt_aa='L', is_combined_codon_event=True,
            combined_member_count=2, is_fasta_mode=False,
        )
        _, new_query, _, _, _ = _apply_vcf_overlay(
            ann, aln, aln.aligned_ref, aln.aligned_query,
            aln.aln_coding_pos, aln.aln_native_pos, aln.aln_native_anchor_pos,
        )
        native_5 = [new_query[i] for i, npos in enumerate(aln.aln_native_pos) if npos == 5]
        assert native_5 == ['T']


class TestRefMismatchOverlappingVcfAlignment:
    """Mini-alignment overlay when a VCF call overlaps an internal-vs-supplied reference mismatch."""

    @pytest.mark.parametrize(
        ('strand', 'supplied', 'pos', 'ref', 'ref_alt', 'vcf_alt', 'user_ref', 'exp_ref_seq', 'exp_vcf_seq'),
        [
            pytest.param('+', 'AAATCCGGG', 3, 'C', 'T', 'G', 'T', 'AAATCCGGG', 'AAAGCCGGG', id='plus_strand'),
            pytest.param('-', str(Seq('AAATCCGGG').reverse_complement()), 5, 'G', 'A', 'C', 'A', 'CCCGGATTT', 'CCCGGCTTT', id='minus_strand'),
        ],
    )
    def test_substitution_at_ref_mismatch_displays_distinct_alleles(
        self,
        strand: str,
        supplied: str,
        pos: int,
        ref: str,
        ref_alt: str,
        vcf_alt: str,
        user_ref: str,
        exp_ref_seq: str,
        exp_vcf_seq: str,
    ) -> None:
        aln = _make_alignment('AAACCCGGG', supplied, name='SUB', strand=strand, identity=8 / 9)
        ref_ann = make_annotation(
            make_variant(chrom='ref', pos=pos, ref=ref, alt=ref_alt, allele_freq=0.6, depth=0, source='reference_derived'),
            feature_name='SUB', codon_pos=1, is_fasta_mode=False,
        )
        vcf_ann = make_annotation(
            make_variant(
                chrom='ref', pos=pos, ref=ref, alt=vcf_alt, allele_freq=0.4, depth=0,
                source='vcf_derived', user_chrom='ref', user_pos=pos, user_ref=user_ref, user_alt=vcf_alt,
            ),
            feature_name='SUB', codon_pos=1, is_fasta_mode=False,
        )
        html_ref = str(build_alignment_html(ref_ann, aln, context_codons=1))
        html_vcf = str(build_alignment_html(vcf_ann, aln, context_codons=1))
        assert _extract_query_seq(html_ref) == exp_ref_seq
        assert f"<span class='aln-cell aln-affected'>{ref_alt}</span>" in html_ref
        assert _extract_query_seq(html_vcf) == exp_vcf_seq
        assert f"<span class='aln-cell aln-affected'>{vcf_alt}</span>" in html_vcf

    def test_substitution_over_ref_deletion_displays_vcf_base(self) -> None:
        aln = _make_alignment('AAACCCGGG', 'AAACCGGG', name='SUBDEL', cigar='3M1D5M', identity=8 / 9)
        ann = make_annotation(
            make_variant(chrom='ref', pos=3, ref='C', alt='G', allele_freq=0.5, depth=0, source='vcf_derived'),
            feature_name='SUBDEL', codon_pos=1, is_fasta_mode=False,
        )
        html = str(build_alignment_html(ann, aln, context_codons=1))
        assert _extract_query_seq(html) == 'AAAGCCGGG'
        assert "<span class='aln-cell aln-affected'>G</span>" in html

    def test_insertion_at_ref_insertion_replaces_instead_of_duplicating(self) -> None:
        aln = _make_alignment('ATGCCCAAAGGG', 'ATGCTTTCCAAAGGG', name='INSOVR', cigar='4M3I8M', identity=12 / 15)
        ref_ins = make_annotation(
            make_variant(chrom='ref', pos=3, ref='C', alt='CTTT', allele_freq=0.5, depth=0, source='reference_derived'),
            feature_name='INSOVR', codon_pos=1, consequence='insertion', is_fasta_mode=False,
        )
        vcf_same = make_annotation(
            make_variant(chrom='ref', pos=3, ref='C', alt='CGGG', allele_freq=0.3, depth=0, source='vcf_derived'),
            feature_name='INSOVR', codon_pos=1, consequence='insertion', is_fasta_mode=False,
        )
        vcf_short = make_annotation(
            make_variant(chrom='ref', pos=3, ref='C', alt='CA', allele_freq=0.2, depth=0, source='vcf_derived'),
            feature_name='INSOVR', codon_pos=1, consequence='frameshift', is_fasta_mode=False,
        )
        assert _extract_query_seq(str(build_alignment_html(ref_ins, aln, context_codons=1))) == 'ATGCTTTCCAAA'
        html_same = str(build_alignment_html(vcf_same, aln, context_codons=1))
        assert _extract_query_seq(html_same) == 'ATGCGGGCCAAA'
        assert html_same.count("<span class='aln-cell aln-affected'>G</span>") == 3
        html_short = str(build_alignment_html(vcf_short, aln, context_codons=1))
        assert _extract_query_seq(html_short) == 'ATGCACCAAA'
        assert html_short.count('aln-cell aln-affected') == 1
        assert "<span class='aln-cell aln-affected'>A</span>" in html_short

    def test_insertion_at_ref_insertion_minus_strand(self) -> None:
        supplied = str(Seq('ATGCCCGGGTTT').reverse_complement())
        aln = _make_alignment('ATGGGGTTT', supplied, name='INSREV', strand='-', cigar='3M3I6M', identity=9 / 12)
        ref_ins = make_annotation(
            make_variant(chrom='ref', pos=5, ref='C', alt='CGGG', allele_freq=0.6, depth=0, source='reference_derived'),
            feature_name='INSREV', codon_pos=1, consequence='insertion', is_fasta_mode=False,
        )
        vcf_ins = make_annotation(
            make_variant(chrom='ref', pos=5, ref='C', alt='CTTT', allele_freq=0.4, depth=0, source='vcf_derived'),
            feature_name='INSREV', codon_pos=1, consequence='insertion', is_fasta_mode=False,
        )
        assert _extract_query_seq(str(build_alignment_html(ref_ins, aln, context_codons=1))) == 'AAACCCGGGCAT'
        html_vcf = str(build_alignment_html(vcf_ins, aln, context_codons=1))
        assert _extract_query_seq(html_vcf) == 'AAACCCTTTCAT'
        assert html_vcf.count("<span class='aln-cell aln-affected'>T</span>") == 3

    def test_shorter_vcf_deletion_inside_longer_ref_deletion_restores_flanks(self) -> None:
        aln = _make_alignment('ATGAAACCCGGGTTT', 'ATGGGGTTT', name='DELOVR', cigar='3M6D6M', identity=9 / 15)
        ref_del = make_annotation(
            make_variant(chrom='ref', pos=2, ref='GAAACCC', alt='G', allele_freq=0.5, depth=0, source='reference_derived'),
            feature_name='DELOVR', codon_pos=0, consequence='deletion', is_fasta_mode=False,
        )
        left_del = make_annotation(
            make_variant(chrom='ref', pos=2, ref='GAAA', alt='G', allele_freq=0.3, depth=0, source='vcf_derived'),
            feature_name='DELOVR', codon_pos=0, consequence='deletion', is_fasta_mode=False,
        )
        right_del = make_annotation(
            make_variant(chrom='ref', pos=5, ref='ACCC', alt='A', allele_freq=0.2, depth=0, source='vcf_derived'),
            feature_name='DELOVR', codon_pos=1, consequence='deletion', is_fasta_mode=False,
        )
        assert _extract_query_seq(str(build_alignment_html(ref_del, aln, context_codons=3))) == 'ATG------GGGTTT'
        html_left = str(build_alignment_html(left_del, aln, context_codons=3))
        assert _extract_query_seq(html_left) == 'ATG---CCCGGGTTT'
        assert html_left.count("<span class='aln-cell aln-affected'>-</span>") == 3
        html_right = str(build_alignment_html(right_del, aln, context_codons=3))
        assert _extract_query_seq(html_right) == 'ATGAAA---GGGTTT'
        assert html_right.count("<span class='aln-cell aln-affected'>-</span>") == 3

    def test_complex_deletion_over_ref_insertion_updates_anchor_and_strips_embedded_ins(self) -> None:
        aln = _make_alignment('ATGCCCAAAGGG', 'ATGTCCCAAAGGG', name='DELCMP', cigar='3M1I9M', identity=12 / 13)
        ann = make_annotation(
            make_variant(chrom='ref', pos=2, ref='GCCC', alt='A', allele_freq=0.5, depth=0, source='vcf_derived'),
            feature_name='DELCMP', codon_pos=0, consequence='deletion', is_fasta_mode=False,
        )
        html = str(build_alignment_html(ann, aln, context_codons=2))
        assert _extract_query_seq(html) == 'ATA---AAAGGG'
        assert html.count("<span class='aln-cell aln-affected'>-</span>") == 3

    def test_complex_indel_vcf_overlay_highlighting_and_boundaries(self) -> None:
        """Complex deletions/insertions, pre-applied/left-aligned CIGARs, and 3'-boundary truncation."""
        def _flat_aln(seq: str) -> FeatureAlignment:
            n = len(seq)
            feat = make_feature(name='g', protein='', nt_sequence=seq)
            idx = list(range(n))
            return FeatureAlignment(
                feature_name='g', feature_start=0, feature_end=n, feature_length=n,
                strand='+', codon_start=0, aligned_ref=seq, aligned_query=seq,
                aln_coding_pos=idx, aln_coding_anchor_pos=idx,
                aln_native_pos=idx, aln_native_anchor_pos=idx,
                coding_to_aln_idx=idx, feature=feat,
            )

        aln = _flat_aln('ATGCCCAAA')
        # Anchor-changed deletion ATG>C: C replaces A and T,G become gaps; all 3 affected.
        ann_del = make_annotation(make_variant(chrom='r', pos=0, ref='ATG', alt='C', allele_freq=1.0, depth=0), feature_name='g', codon_pos=0, consequence='deletion')
        _, query_w, *_ = _apply_vcf_overlay(ann_del, aln, 'ATGCCCAAA', 'ATGCCCAAA', list(range(9)), list(range(9)), list(range(9)))
        assert query_w == 'C--CCCAAA'
        assert str(build_alignment_html(ann_del, aln)).count('aln-affected') == 3

        # Complex deletion CATG>CG at pos 3: changed A->G + 2 deleted bases.
        ann_catg = make_annotation(make_variant(chrom='r', pos=3, ref='CATG', alt='CG', allele_freq=1.0, depth=0), feature_name='g', codon_pos=1, consequence='frameshift')
        assert str(build_alignment_html(ann_catg, _flat_aln('AAACATGAA'))).count('aln-affected') == 3

        # Complex insertion AT>AGGG: fresh overlay vs pre-applied vs left-aligned mappy CIGAR.
        ann_ins = make_annotation(make_variant(chrom='r', pos=0, ref='AT', alt='AGGG', allele_freq=1.0, depth=0), feature_name='g', codon_pos=0, consequence='frameshift')
        assert str(build_alignment_html(ann_ins, aln)).count('aln-affected') == 3
        for ref_s, cpos, anchors, c2a in [
            ('AT--GCCCAAA', [0, 1, None, None, 2, 3, 4, 5, 6, 7, 8], [0, 1, 1, 1, 2, 3, 4, 5, 6, 7, 8], [0, 1, 4, 5, 6, 7, 8, 9, 10]),
            ('A--TGCCCAAA', [0, None, None, 1, 2, 3, 4, 5, 6, 7, 8], [0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8], [0, 3, 4, 5, 6, 7, 8, 9, 10]),
        ]:
            aln_existing = FeatureAlignment(
                feature_name='g', feature_start=0, feature_end=9, feature_length=9,
                strand='+', codon_start=0, aligned_ref=ref_s, aligned_query='AGGGGCCCAAA',
                aln_coding_pos=cpos, aln_coding_anchor_pos=anchors,
                aln_native_pos=cpos, aln_native_anchor_pos=anchors,
                coding_to_aln_idx=c2a, feature=aln.feature,
            )
            html_ex = str(build_alignment_html(ann_ins, aln_existing))
            assert html_ex.count('aln-affected') == 3
            assert html_ex.count('>-<') == 2

        # 3'-boundary complex deletion must not overwrite kept prefix bases.
        ann_trunc = make_annotation(make_variant(chrom='r', pos=7, ref='AAGGGG', alt='ACG', allele_freq=1.0, depth=0), feature_name='g', codon_pos=2, consequence='frameshift')
        _, query_t, *_ = _apply_vcf_overlay(ann_trunc, aln, 'ATGCCCAAA', 'ATGCCCAAA', list(range(9)), list(range(9)), list(range(9)))
        assert query_t == 'ATGCCCAAC'

        # Long multi-codon complex deletion expands window without corrupting kept prefix.
        ann_long = make_annotation(make_variant(chrom='r', pos=2, ref='GCCCAAAGTTTGCC', alt='GTTCAAAGTTTG', allele_freq=1.0, depth=0), feature_name='g', codon_pos=0, consequence='frameshift')
        html_long = str(build_alignment_html(ann_long, _flat_aln('ATGCCCAAAGTTTGCCAA'), context_codons=2))
        assert html_long.count('>-<') == 2
        assert html_long.count('aln-affected') == 4
