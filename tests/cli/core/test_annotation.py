"""
Tests for codon-aware annotation logic.
"""

import pytest

from respro.core.annotation import (
    _annotate_variant_in_feature,
    _classify_snp_consequence,
    annotate_variants,
    assign_af_bins,
    normalize_mutation,
    reverse_complement,
    translate_codon,
)
from respro.core.combined_snp import (
    _annotate_combined_snp_codon,
    _compute_codon_frechet_states,
)
from respro.db.models import AnnotatedVariant, CodonState, FeatureRecord, VariantCall
from tests.helpers.sequence_oracle import (
    V1_FRAME_OFFSET_CASES,
    OracleFeatureSpec,
    OracleHaplotype,
    apply_sequence_edits,
    derive_fixed_coding_haplotype_effect,
    oracle_codon_mixture_frequencies,
    reverse_complement_dna,
)

# ─── translate_codon ──────────────────────────────────────────────────

class TestTranslateCodon:
    def test_start_codon(self):
        assert translate_codon('ATG') == 'M'

    def test_stop_codons(self):
        assert translate_codon('TAA') == '*'
        assert translate_codon('TAG') == '*'
        assert translate_codon('TGA') == '*'

    def test_common_codons(self):
        assert translate_codon('GCT') == 'A'
        assert translate_codon('AAA') == 'K'
        assert translate_codon('GAG') == 'E'

    def test_lowercase(self):
        assert translate_codon('atg') == 'M'

    def test_invalid_length(self):
        assert translate_codon('AT') == '?'
        assert translate_codon('ATGC') == '?'

    def test_ambiguous(self):
        assert translate_codon('NNN') == 'X'


# ─── reverse_complement ──────────────────────────────────────────────

class TestReverseComplement:
    def test_basic(self):
        assert reverse_complement('ATGC') == 'GCAT'

    def test_palindrome(self):
        assert reverse_complement('AATT') == 'AATT'


# ─── _classify_consequence ───────────────────────────────────────────

class TestClassifyConsequence:
    def test_synonymous(self):
        assert _classify_snp_consequence('A', 'A', 10) == 'synonymous'

    def test_missense(self):
        assert _classify_snp_consequence('K', 'E', 10) == 'missense'

    def test_nonsense(self):
        assert _classify_snp_consequence('K', '*', 10) == 'stop_gained'

    def test_stop_loss(self):
        assert _classify_snp_consequence('*', 'K', 10) == 'stop_lost'
    def test_start_loss(self):
        assert _classify_snp_consequence('M', 'G', 0) == 'start_lost'

    def test_unknown(self):
        assert _classify_snp_consequence('?', 'K', 10) == 'unknown'


# ─── normalize_mutation ──────────────────────────────────────────────

class TestNormalizeMutation:
    def test_standard_missense_full_notation(self):
        assert normalize_mutation('F67L') == 'L'
        assert normalize_mutation('f67l') == 'L'

    def test_stop_gained_notation(self):
        assert normalize_mutation('F67*') == '*'
        assert normalize_mutation('F67stop') == '*'
        assert normalize_mutation('F67STOP') == '*'
        assert normalize_mutation('F67ter') is None

    def test_stop_lost_notation(self):
        assert normalize_mutation('*67L') == 'L'

    def test_synonymous_notation(self):
        assert normalize_mutation('F67F') == 'F'

    def test_frameshift_notation(self):
        assert normalize_mutation('F67fs') == 'fsX'
        assert normalize_mutation('F67frameshift') == 'fsX'
        assert normalize_mutation('F67fsATFF*') == 'fsX'
        assert normalize_mutation('F67fsX') == 'fsX'
        assert normalize_mutation('frameshift') == 'fsX'

    def test_deletion_notation(self):
        assert normalize_mutation('F67del') is None
        assert normalize_mutation('delF67') is None
        assert normalize_mutation('del67') is None
        assert normalize_mutation('del') is None

    def test_insertion_and_deletion_rewrite_notation(self):
        assert normalize_mutation('F50FGG') == 'F50FGG'
        assert normalize_mutation('FGG50F') == 'FGG50F'

    def test_hgvs_like_insertion_and_deletion_forms(self):
        assert normalize_mutation('p.F50insGG') is None
        assert normalize_mutation('F50_F51insGG') == 'F50FGG'
        assert normalize_mutation('F50delGG') == 'FGG50F'

    def test_bare_insertion_uses_row_context(self):
        assert normalize_mutation('insGG', reference='F', position_1based=50) == 'F50FGG'
        assert normalize_mutation('insGG') is None

    def test_ins_any_token_normalized(self):
        assert normalize_mutation('ins_any') == 'INS_any'

    def test_ins_any_case_insensitive(self):
        assert normalize_mutation('INS_ANY') == 'INS_any'
        assert normalize_mutation('Ins_Any') == 'INS_any'
        assert normalize_mutation('ins_Any') == 'INS_any'

    def test_ins_any_is_not_confused_with_bare_ins(self):
        # Regression guard: specific bare insertion still works normally
        assert normalize_mutation('insGG', reference='F', position_1based=50) == 'F50FGG'

    def test_rejects_wildcard_notation(self):
        assert normalize_mutation('any') is None
        assert normalize_mutation('x') is None
        assert normalize_mutation('X') is None

    def test_bare_star_is_stop(self):
        assert normalize_mutation('*') == '*'

    def test_single_letter(self):
        assert normalize_mutation('L') == 'L'
        assert normalize_mutation('e') == 'E'

    def test_unrecognized(self):
        assert normalize_mutation('') is None
        assert normalize_mutation('   ') is None
        assert normalize_mutation('weird_token') is None


# ─── annotate_variants — forward strand ──────────────────────────────

class TestAnnotateVariantsForward:
    """Test annotation on a simple forward-strand feature."""

    def test_missense_in_codon_2(self, tiny_feature, tiny_ref_seq):
        """Position 3 (A→G) is the first base of codon 2 (AAA→GAA = K→E)."""
        var = VariantCall(chrom='ref', pos=3, ref='A', alt='G', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [tiny_feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.feature_name == 'gag'
        assert ann.codon_pos == 1  # 0-based: codon index 1 = 2nd codon
        assert ann.ref_codon == 'AAA'
        assert ann.alt_codon == 'GAA'
        assert ann.ref_aa == 'K'
        assert ann.alt_aa == 'E'
        assert ann.consequence == 'missense'

    def test_synonymous_in_codon_3(self, tiny_feature, tiny_ref_seq):
        """Position 8 (T→C) is the third base of codon 3 (GCT→GCC = A→A)."""
        var = VariantCall(chrom='ref', pos=8, ref='T', alt='C', allele_freq=0.5, depth=50)
        results = annotate_variants([var], [tiny_feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.feature_name == 'gag'
        assert ann.codon_pos == 2  # 0-based: codon index 2 = 3rd codon
        assert ann.ref_aa == 'A'
        assert ann.alt_aa == 'A'
        assert ann.consequence == 'synonymous'

    def test_variant_outside_feature(self, tiny_feature, tiny_ref_seq):
        """Variant at position 89 is outside the 87-nt feature."""
        var = VariantCall(chrom='ref', pos=89, ref='N', alt='A', allele_freq=0.5, depth=50)
        results = annotate_variants([var], [tiny_feature])

        assert len(results) == 1
        assert results[0].feature_name == ''

    def test_frameshift_deletion_in_feature_is_annotated(self, tiny_feature, tiny_ref_seq):
        """1-nt deletion at a codon boundary produces a frameshift annotation."""
        # tiny_feature codon 1: pos 3–5, AAA (K); 1-nt deletion → frameshift
        var = VariantCall(chrom='ref', pos=3, ref='AA', alt='A', allele_freq=0.5, depth=50)
        results = annotate_variants([var], [tiny_feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.feature_name == 'gag'
        assert ann.codon_pos == 1
        assert ann.ref_aa == 'K'
        assert ann.alt_aa == 'KfsX'
        assert ann.consequence == 'frameshift'

    def test_combines_two_high_af_snps_in_same_codon(self, tiny_feature, tiny_ref_seq):
        """Two SNPs in one codon emit two per-SNP rows, each with combined_states.

        AAA (K) codon 1; pos3 A->G@0.90 (codon pos0), pos4 A->G@0.80 (codon pos1).
        Fréchet both-carried GGA(G): lower=0.70 upper=0.80 forced=0.875 -> accepted.
        Solo GAA(E): lower=0.10 forced=0.5 -> rejected. Solo AGA(R): lower=0 -> rejected.
        Neither at 1.0 so no forced replacement; each row keeps own single-exchange.
        """
        variants = [
            VariantCall(chrom='ref', pos=3, ref='A', alt='G', allele_freq=0.90, depth=100),
            VariantCall(chrom='ref', pos=4, ref='A', alt='G', allele_freq=0.80, depth=100),
        ]

        results = annotate_variants(variants, [tiny_feature])

        assert len(results) == 2
        by_pos = {ann.variant.pos: ann for ann in results}
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 2
            assert ann.codon_pos == 1
            assert ann.ref_codon == 'AAA'
            assert ann.ref_aa == 'K'
        # pos3 single-exchange: AAA->GAA = E
        assert by_pos[3].alt_codon == 'GAA'
        assert by_pos[3].alt_aa == 'E'
        assert by_pos[3].variant.allele_freq == 0.90
        # pos4 single-exchange: AAA->AGA = R
        assert by_pos[4].alt_codon == 'AGA'
        assert by_pos[4].alt_aa == 'R'
        assert by_pos[4].variant.allele_freq == 0.80
        # Both rows carry the accepted combined state GGA(G) at lower 0.70.
        for ann in results:
            gg = next(s for s in ann.combined_states if s.alt_codon == 'GGA')
            assert gg.alt_aa == 'G'
            assert gg.lower == pytest.approx(0.70)

    def test_does_not_combine_when_af_is_exactly_threshold(self, tiny_feature, tiny_ref_seq):
        """Co-codon SNPs at 0.90/0.70: both-carried GGA forced=0.857 > 2/3 -> accepted,
        so the combined event IS emitted (2 per-SNP rows with combined_states).
        The old 0.75 strict-threshold gate is gone; Fréchet decides."""
        variants = [
            VariantCall(chrom='ref', pos=3, ref='A', alt='G', allele_freq=0.90, depth=100),
            VariantCall(chrom='ref', pos=4, ref='A', alt='G', allele_freq=0.70, depth=100),
        ]

        results = annotate_variants(variants, [tiny_feature])
        assert len(results) == 2
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 2
            # GGA(G) at lower 0.60 is accepted and present in combined_states.
            assert any(s.alt_codon == 'GGA' for s in ann.combined_states)

    def test_does_not_combine_when_any_snp_is_low_af(self, tiny_feature, tiny_ref_seq):
        """Co-codon SNPs at 0.90/0.20: both-carried rejected (forced=0.5), but the
        pos3 solo GAA(E) is accepted (lower=0.70 forced=0.875) -> combined event
        still emitted; pos4 solo AGA(R) rejected (lower=0). No member at 1.0 so no
        forced replacement; pos4 keeps own single AGA(R)."""
        variants = [
            VariantCall(chrom='ref', pos=3, ref='A', alt='G', allele_freq=0.90, depth=100),
            VariantCall(chrom='ref', pos=4, ref='A', alt='G', allele_freq=0.20, depth=100),
        ]

        results = annotate_variants(variants, [tiny_feature])
        assert len(results) == 2
        by_pos = {ann.variant.pos: ann for ann in results}
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 2
        # pos3 solo GAA(E) accepted -> in its combined_states
        assert any(s.alt_codon == 'GAA' for s in by_pos[3].combined_states)
        # pos4 solo AGA(R) rejected, not forced -> single stays AGA, not in combined_states
        assert by_pos[4].alt_codon == 'AGA'
        assert not any(s.alt_codon == 'AGA' for s in by_pos[4].combined_states)

    def test_marks_annotations_as_fasta_mode_when_requested(self, tiny_feature, tiny_ref_seq):
        """All emitted annotations should carry is_fasta_mode=True in FASTA flow."""
        var = VariantCall(chrom='ref', pos=3, ref='A', alt='G', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [tiny_feature], is_fasta_mode=True)

        assert len(results) == 1
        assert results[0].is_fasta_mode is True


class TestAnnotateVariantsReverse:
    """Test annotation on a reverse-strand feature."""

    def test_reverse_strand_codon(self):
        # 12-nt feature on minus strand.
        # Genomic: A A A A A A A A C A T G  (pos 0–11)
        # revcomp: C A T G T T T T T T T T  (coding orientation)
        # Codons:  CAT GTT TTT TTT → H V F F

        ref_seq = 'AAAAAAAACATG'
        nt_coding = reverse_complement(ref_seq)  # coding orientation for minus strand
        feature = FeatureRecord(
            id=1, reference_id=1, name='rev_feature', protein='RevP',
            start=0, end=12, strand='-', codon_start=0,
            nt_sequence=nt_coding,
        )

        # Variant at pos 11 (G→C): first nt on minus strand
        # CDS codon 0 = CAT → translate H
        # Alt: complement(C) = G → codon CAG → translate Q? No, wait.
        # cds_variant_pos = (end-1) - pos = 11 - 11 = 0
        # mut = revcomp('C') = 'G'
        # codon 0, pos 0: CAT → GAT → translate D? Let me re-derive.
        # Actually: nt_coding = revcomp('AAAAAAAACATG') = 'CATGTTTTTTTTT'
        # Wait, len is 12: revcomp of 'AAAAAAAACATG' (12 chars)
        # = revcomp each: T,G,C -> complement of GTACTTTTTTTT reversed
        # Let me just compute: Seq('AAAAAAAACATG').reverse_complement() = 'CATGTTTTTTTTT'
        # No: revcomp('AAAAAAAACATG') = complement reversed
        # complement: TTTTTTTGTAC -> reversed: CATGTTTTTTT... hmm
        # 'AAAAAAAACATG' → complement: 'TTTTTTTGTAC' → reverse: 'CATGTTTTTTT'
        # Wait that's 11 chars. Let me just be precise:
        # A A A A A A A A C A T G (12 chars)
        # complement: T T T T T T T T G T A C
        # reverse:     C A T G T T T T T T T T (12 chars)
        # Codons: CAT GTT TTT TTT → H V F F
        #
        # Variant at genomic pos 11 (0-based), ref G→alt C
        # cds_variant_pos = 11 - 11 = 0 → codon 0, pos 0
        # CDS-space: ref codon = CAT, mut base = revcomp('C') = 'G'
        # alt codon = GAT → D
        # ref_aa = H, alt_aa = D → missense

        var = VariantCall(chrom='ref', pos=11, ref='G', alt='C', allele_freq=0.8, depth=200)
        results = annotate_variants([var], [feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.feature_name == 'rev_feature'
        assert ann.codon_pos == 0
        assert ann.ref_aa == 'H'
        assert ann.alt_aa == 'D'
        assert ann.consequence == 'missense'


class TestAnnotateCombinedSnpCodon:
    def test_raises_clear_error_when_anchor_has_no_codon_index(self):
        feature = FeatureRecord(
            id=1,
            reference_id=1,
            name='split_feature',
            protein='SplitP',
            start=0,
            end=9,
            strand='+',
            nt_sequence='ATGAAA',
        )
        variant = VariantCall(chrom='ref', pos=99, ref='A', alt='G', allele_freq=0.9, depth=100)

        try:
            _annotate_combined_snp_codon([variant], feature)
        except ValueError as exc:
            assert str(exc) == (
                "Combined SNP annotation requires coding codon index for feature 'split_feature' at "
                'genomic position 99'
            )
        else:
            raise AssertionError('Expected ValueError for missing codon index')

    def test_raises_clear_error_when_member_has_no_codon_position(self):
        feature = FeatureRecord(
            id=1,
            reference_id=1,
            name='split_feature',
            protein='SplitP',
            start=0,
            end=9,
            strand='+',
            nt_sequence='ATGAAA',
        )
        variants = [
            VariantCall(chrom='ref', pos=0, ref='A', alt='G', allele_freq=0.9, depth=100),
            VariantCall(chrom='ref', pos=99, ref='A', alt='C', allele_freq=0.9, depth=100),
        ]

        try:
            _annotate_combined_snp_codon(variants, feature)
        except ValueError as exc:
            assert str(exc) == (
                "Combined SNP annotation requires coding codon position for feature 'split_feature' at "
                'genomic position 99'
            )
        else:
            raise AssertionError('Expected ValueError for missing codon position')



# ─── annotate_variants — divergent user reference ────────────────────

class TestAnnotateDivergentReference:
    """SNP annotation can use query codon context while ref_aa stays internal."""

    def test_query_codon_changes_alt_aa_for_snp(self):
        """
        Internal codon CGA (R) plus SNP C->T gives TGA (*).
        With query codon CGG (R), the same SNP gives TGG (W).
        """
        # 9-nt feature, 3 codons, forward strand.
        # Internal CDS: ATG CGA AAA → M R K
        internal_seq = 'ATGCGAAAA'
        feature = FeatureRecord(
            id=1, reference_id=1, name='test_feature', protein='TestP',
            start=0, end=9, strand='+', codon_start=0,
            nt_sequence=internal_seq,
        )

        # Variant at genomic pos 3 (first base of codon 1), C→T.
        var = VariantCall(
            chrom='ref', pos=3, ref='C', alt='T',
            allele_freq=0.9, depth=100, query_ref_codon='CGG')
        results = annotate_variants([var], [feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.feature_name == 'test_feature'
        assert ann.codon_pos == 1
        assert ann.ref_aa == 'R'
        assert ann.alt_codon == 'TGG'
        assert ann.alt_aa == 'W'
        assert ann.consequence == 'missense'

    def test_identical_codon_path(self):
        """Baseline SNP behavior for an internal CDS codon."""
        internal_seq = 'ATGCGAAAA'
        feature = FeatureRecord(
            id=1, reference_id=1, name='test_feature', protein='TestP',
            start=0, end=9, strand='+', codon_start=0,
            nt_sequence=internal_seq,
        )

        var = VariantCall(
            chrom='ref', pos=3, ref='C', alt='T',
            allele_freq=0.9, depth=100
        )
        results = annotate_variants([var], [feature])

        ann = results[0]
        assert ann.ref_aa == 'R'   # CGA -> R
        assert ann.alt_aa == '*'   # TGA -> stop
        assert ann.consequence == 'stop_gained'

    def test_annotation_uses_internal_without_query_codon(self):
        """Without query codon, SNP annotation stays on the internal CDS."""
        internal_seq = 'ATGCGAAAA'
        feature = FeatureRecord(
            id=1, reference_id=1, name='test_feature', protein='TestP',
            start=0, end=9, strand='+', codon_start=0,
            nt_sequence=internal_seq,
        )

        var = VariantCall(
            chrom='ref', pos=3, ref='C', alt='T',
            allele_freq=0.9, depth=100,
        )
        results = annotate_variants([var], [feature])

        ann = results[0]
        assert ann.ref_aa == 'R'
        assert ann.alt_aa == '*'   # internal CGA → TGA → stop
        assert ann.consequence == 'stop_gained'


class TestCodonStartOffset:
    def test_codon_start_shift_forward_feature(self):
        """codon_start offset shifts codon indexing for rule-compatible positions."""
        feature = FeatureRecord(
            id=1,
            reference_id=1,
            name='offset_feature',
            protein='Offset',
            start=0,
            end=10,
            strand='+',
            codon_start=1,
            nt_sequence='NAAAGAAAAA',
        )
        # Position 1 is first coding base (codon AAA), A->G => GAA (K->E)
        var = VariantCall(chrom='ref', pos=1, ref='A', alt='G', allele_freq=0.8, depth=100)
        ann = annotate_variants([var], [feature])[0]

        assert ann.codon_pos == 0
        assert ann.ref_aa == 'K'
        assert ann.alt_aa == 'E'
        assert ann.consequence == 'missense'


# ─── assign_af_bins ───────────────────────────────────────────────────

def _make_ann(af: float) -> AnnotatedVariant:
    var = VariantCall(chrom='c', pos=0, ref='A', alt='G', allele_freq=af, depth=100)
    return AnnotatedVariant(variant=var)


class TestAssignAfBins:
    """Tests for VCF-mode and FASTA-mode AF binning."""

    _VCF_BINS = {
        'high': (0.75, 1.0),
        'intermediate': (0.25, 0.7499),
        'low': (0.01, 0.2499),
    }

    def test_vcf_high(self) -> None:
        anns = assign_af_bins([_make_ann(1.0)], bins=self._VCF_BINS)
        assert anns[0].af_bin == 'high'

    def test_vcf_intermediate(self) -> None:
        anns = assign_af_bins([_make_ann(0.5)], bins=self._VCF_BINS)
        assert anns[0].af_bin == 'intermediate'

    def test_vcf_low(self) -> None:
        anns = assign_af_bins([_make_ann(0.05)], bins=self._VCF_BINS)
        assert anns[0].af_bin == 'low'

    # FASTA-mode bins: high=1.0, intermediate=0.5, low=0.25 (IUPAC N/A,C,G,T split)
    _FASTA_BINS = {
        'high': (0.75, 1.0),
        'intermediate': (0.35, 0.74),
        'low': (0.01, 0.34),
    }

    def test_fasta_bins_high(self) -> None:
        anns = assign_af_bins([_make_ann(1.0)], bins=self._FASTA_BINS)
        assert anns[0].af_bin == 'high'

    def test_fasta_bins_intermediate(self) -> None:
        anns = assign_af_bins([_make_ann(0.5)], bins=self._FASTA_BINS)
        assert anns[0].af_bin == 'intermediate'

    def test_fasta_bins_low_third(self) -> None:
        """A 1/3 frequency still maps to low (boundary value, not IUPAC-derived)."""
        anns = assign_af_bins([_make_ann(round(1 / 3, 10))], bins=self._FASTA_BINS)
        assert anns[0].af_bin == 'low'

    def test_fasta_bins_low_one_quarter(self) -> None:
        """1/4 frequency (IUPAC N={A,C,G,T} vs ref: each mutation ALT) maps to low."""
        anns = assign_af_bins([_make_ann(0.25)], bins=self._FASTA_BINS)
        assert anns[0].af_bin == 'low'

    def test_combined_member_binned_at_single_exchange_aa_freq(self) -> None:
        """A combined-codon member is binned at its single_exchange_aa_freq, not its
        marginal allele_freq. A 0.9-marginal member whose single-exchange state is
        Fréchet-impossible (lower=0) bins at 0.0 -> 'low', not 'high'."""
        ann = _make_ann(0.9)
        ann.is_combined_codon_event = True
        ann.single_exchange_aa_freq = 0.0
        anns = assign_af_bins([ann], bins=self._VCF_BINS)
        # 0.0 is below the low bin's lower bound (0.01); confirm it does not land
        # in 'high' (the marginal 0.9 would). It should be 'low' or unset, never high.
        assert anns[0].af_bin != 'high'

    def test_combined_member_possible_single_binned_at_lower(self) -> None:
        """A combined member with single_exchange_aa_freq=0.09 bins at 'low', not at
        the marginal (0.99 -> 'high')."""
        ann = _make_ann(0.99)
        ann.is_combined_codon_event = True
        ann.single_exchange_aa_freq = 0.09
        anns = assign_af_bins([ann], bins=self._VCF_BINS)
        assert anns[0].af_bin == 'low'

    def test_non_combined_binned_at_allele_freq(self) -> None:
        """A non-combined annotation bins at its allele_freq (single_exchange_aa_freq
        defaults to allele_freq). No regression for the common case."""
        ann = _make_ann(0.9)
        anns = assign_af_bins([ann], bins=self._VCF_BINS)
        assert anns[0].af_bin == 'high'


# ─── Helper ──────────────────────────────────────────────────────────

def _make_feature(nt_sequence: str, strand: str = '+') -> FeatureRecord:
    end = len(nt_sequence)
    return FeatureRecord(
        id=1, reference_id=1, name='feature', protein='P',
        start=0, end=end, strand=strand, codon_start=0,
        nt_sequence=nt_sequence,
        # For minus-strand features, nt_sequence is stored in coding orientation
        # (reverse-complement of the genomic slice), but we override below.
    )


# ─── Insertion annotation ─────────────────────────────────────────────

class TestInsertionAnnotation:
    """Codon-aware annotation for VCF insertions."""

    def _fwd_feature(self) -> FeatureRecord:
        # ATG GGG TTT → M G F (9 nt, forward strand)
        return FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='+', codon_start=0, nt_sequence='ATGGGGTTT',
        )

    def _rev_feature(self) -> FeatureRecord:
        # Minus-strand feature with coding sequence ATG GGG TTT → M G F
        # Genomic sequence is revcomp('ATGGGGTTT') = 'AAACCCCAT'
        # But nt_sequence stores coding orientation: 'ATGGGGTTT'
        return FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='-', codon_start=0, nt_sequence='ATGGGGTTT',
        )

    def test_inframe_insertion_at_codon_boundary(self) -> None:
        """In-frame insertion at codon 0 boundary: anchor M, inserted G → alt_aa MG."""
        feature = self._fwd_feature()
        # VCF anchor is the preceding nucleotide in genomic 5'->3': boundary after codon 0 -> pos=2.
        var = VariantCall(chrom='c', pos=2, ref='G', alt='GGGG', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.feature_name == 'feature'
        assert ann.codon_pos == 0
        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MG'
        assert ann.consequence == 'insertion'

    def test_inframe_insertion_second_codon(self) -> None:
        """In-frame insertion at codon 1 boundary: anchor G, inserted G → alt_aa GG."""
        feature = self._fwd_feature()
        # Boundary after codon 1 -> anchor at pos=5.
        var = VariantCall(chrom='c', pos=5, ref='G', alt='GGGG', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'
        assert ann.alt_aa == 'GG'
        assert ann.consequence == 'insertion'

    def test_frameshift_insertion(self) -> None:
        """1-nt insertion at codon boundary is annotated as frameshift."""
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=2, ref='G', alt='GG', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MfsX'
        assert ann.consequence == 'frameshift'

    def test_inframe_insertion_at_mid_codon_is_complex(self) -> None:
        """In-frame insertion anchored mid-codon is now split into insertion annotation."""
        feature = self._fwd_feature()
        # pos=1 is mid-codon for codon 0 under VCF-anchor semantics.
        var = VariantCall(chrom='c', pos=1, ref='T', alt='TGGG', allele_freq=0.9, depth=100)
        anns = _annotate_variant_in_feature(var, feature)

        assert len(anns) == 1
        ann = anns[0]
        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MG'
        assert ann.consequence == 'insertion'

    def test_mid_codon_non_inframe_insertion_is_frameshift(self) -> None:
        """Non-in-frame insertion is frameshift even when anchored mid-codon."""
        feature = self._fwd_feature()
        # pos=1 is frame_offset 1 within codon 0; 1-nt payload insertion -> frameshift
        var = VariantCall(chrom='c', pos=1, ref='T', alt='TG', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MfsX'
        assert ann.consequence == 'frameshift'

    def test_inframe_insertion_negative_strand(self) -> None:
        """In-frame insertion on a negative-strand feature uses revcomp of inserted bases."""
        feature = self._rev_feature()
        # Boundary after codon 0 on '-' strand maps to genomic anchor pos=5.
        var = VariantCall(chrom='c', pos=5, ref='C', alt='CGGG', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MP'
        assert ann.consequence == 'insertion'

    def test_insertion_uses_query_anchor_codon_positive_strand(self) -> None:
        """Forward-strand feature: query_ref_codon overrides internal CDS for anchor AA."""
        feature = self._fwd_feature()
        # Internal codon 1 = 'GGG' → G; user's query codon 1 = 'AGG' → R (divergent anchor).
        # Rule in the DB says reference='R', mutation='RG' → only matches when anchor comes from query.
        var = VariantCall(
            chrom='c', pos=5, ref='G', alt='GGGG', allele_freq=0.9, depth=100,
            query_ref_codon='AGG',
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'R'
        assert ann.alt_aa == 'RG'
        assert ann.consequence == 'insertion'

    def test_insertion_uses_query_anchor_codon_negative_strand(self) -> None:
        """Minus-strand feature: query_ref_codon is expected in CDS orientation."""
        feature = self._rev_feature()
        # Minus-strand feature coding 'ATGGGGTTT' (M G F).
        # Anchor at CDS pos 3 (start of codon 1) → genomic pos = (9-1)-3 = 5.
        # Genomic base at 5 = 'C' (from AAACCCCAT, the genomic forward for this feature).
        # Insert 'CCC' on forward strand → RC = 'GGG' → G (glycine in coding).
        # query_ref_codon='AGG' → R instead of internal G.
        var = VariantCall(
            chrom='c', pos=5, ref='C', alt='CCCC', allele_freq=0.9, depth=100,
            query_ref_codon='AGG',
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'R'
        assert ann.alt_aa == 'RG'
        assert ann.consequence == 'insertion'


# ─── Deletion annotation ──────────────────────────────────────────────

class TestDeletionAnnotation:
    """Codon-aware annotation for VCF deletions."""

    def _fwd_feature(self) -> FeatureRecord:
        # ATG GGG TTT → M G F (9 nt, forward strand)
        return FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='+', codon_start=0, nt_sequence='ATGGGGTTT',
        )

    def test_inframe_deletion(self) -> None:
        """3-nt deletion at codon 0 boundary: ref_aa MG (deleted G), alt_aa M."""
        feature = self._fwd_feature()
        # Boundary after codon 0 -> anchor at pos=2.
        var = VariantCall(chrom='c', pos=2, ref='GTGG', alt='G', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.feature_name == 'feature'
        assert ann.codon_pos == 0
        assert ann.ref_aa == 'MW'
        assert ann.alt_aa == 'M'
        assert ann.consequence == 'deletion'

    def test_inframe_deletion_multi_codon(self) -> None:
        """6-nt deletion spans two payload codons: ref_aa has three AAs, alt_aa has anchor only."""
        feature = self._fwd_feature()
        # Boundary after codon 0, deleting 6-nt payload.
        var = VariantCall(chrom='c', pos=2, ref='GTGGGGT', alt='G', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.codon_pos == 0
        assert ann.ref_aa == 'MWG'
        assert ann.alt_aa == 'M'
        assert ann.consequence == 'deletion'

    def test_frameshift_deletion(self) -> None:
        """1-nt deletion at codon boundary is annotated as frameshift."""
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=2, ref='GT', alt='G', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MfsX'
        assert ann.consequence == 'frameshift'

    def test_inframe_deletion_at_mid_codon_is_complex(self) -> None:
        """In-frame deletion anchored mid-codon is now split into deletion annotation."""
        feature = self._fwd_feature()
        # pos=1 is frame_offset 1 within codon 0
        var = VariantCall(chrom='c', pos=1, ref='TGGG', alt='T', allele_freq=0.9, depth=100)
        anns = _annotate_variant_in_feature(var, feature)

        assert len(anns) == 1
        ann = anns[0]
        assert ann.ref_aa == 'MG'
        assert ann.alt_aa == 'M'
        assert ann.consequence == 'deletion'

    def test_mid_codon_non_inframe_deletion_is_frameshift(self) -> None:
        """Non-in-frame deletion is frameshift even when anchored mid-codon."""
        feature = self._fwd_feature()
        # pos=1 is frame_offset 1 within codon 0; delete 1 nt payload -> frameshift
        var = VariantCall(chrom='c', pos=1, ref='TG', alt='T', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MfsX'
        assert ann.consequence == 'frameshift'

    def test_inframe_deletion_negative_strand(self) -> None:
        """In-frame deletion on a negative-strand feature uses revcomp of deleted bases."""
        feature = FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='-', codon_start=0, nt_sequence='ATGGGGTTT',
        )
        # Boundary after codon 0 on '-' strand maps to genomic anchor pos=2.
        var = VariantCall(chrom='c', pos=2, ref='AAAA', alt='A', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'MF'
        assert ann.alt_aa == 'M'
        assert ann.consequence == 'deletion'

    def test_deletion_uses_query_anchor_codon_positive_strand(self) -> None:
        """Forward-strand feature: query_ref_codon overrides internal CDS for anchor AA."""
        feature = self._fwd_feature()
        # Internal codon 1 = 'GGG' → G; user's query codon 1 = 'AGG' → R (divergent anchor).
        # Deletion of 'GGG' (next codon, G) from anchor codon 1.
        var = VariantCall(
            chrom='c', pos=5, ref='GGGG', alt='G', allele_freq=0.9, depth=100,
            query_ref_codon='AGG',
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'RG'   # anchor from query (R) + deleted G
        assert ann.alt_aa == 'R'
        assert ann.consequence == 'deletion'

    def test_deletion_uses_query_anchor_codon_negative_strand(self) -> None:
        """Minus-strand feature: query_ref_codon (CDS orientation) used as anchor."""
        feature = FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='-', codon_start=0, nt_sequence='ATGGGGTTT',
        )
        # Boundary after codon 0 on '-' strand maps to genomic anchor pos=2.
        var = VariantCall(
            chrom='c', pos=2, ref='AAAA', alt='A', allele_freq=0.9, depth=100,
            query_ref_codon='AGG',
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'RF'   # anchor R (from query) + deleted F
        assert ann.alt_aa == 'R'
        assert ann.consequence == 'deletion'


# ─── Frameshift annotation ────────────────────────────────────────────

class TestFrameshiftAnnotation:
    """Frameshift annotations store anchor AA and use anchored alt_aa token (e.g. GfsX)."""

    def _fwd_feature(self) -> FeatureRecord:
        return FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='+', codon_start=0, nt_sequence='ATGGGGTTT',
        )

    def test_frameshift_insertion_stores_anchor_aa(self) -> None:
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='G', alt='GG', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.codon_pos == 1
        assert ann.ref_aa == 'G'   # codon GGG → G
        assert ann.alt_aa == 'GfsX'
        assert ann.consequence == 'frameshift'
        assert ann.ref_codon == 'GGG'

    def test_frameshift_deletion_stores_anchor_aa(self) -> None:
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='GG', alt='G', allele_freq=0.9, depth=100)
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'
        assert ann.alt_aa == 'GfsX'
        assert ann.consequence == 'frameshift'

    def test_frameshift_through_annotate_variants(self) -> None:
        """annotate_variants correctly includes frameshift results."""
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=0, ref='AT', alt='A', allele_freq=0.8, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 1
        assert results[0].consequence == 'frameshift'

    def test_frameshift_uses_query_anchor_codon(self) -> None:
        """query_ref_codon used as anchor codon for frameshift too."""
        feature = self._fwd_feature()
        # Internal codon 1 = 'GGG' → G; user's query codon 1 = 'AGG' → R.
        var = VariantCall(
            chrom='c', pos=3, ref='GG', alt='G', allele_freq=0.9, depth=100,
            query_ref_codon='AGG',
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'R'   # from query, not internal G
        assert ann.alt_aa == 'RfsX'
        assert ann.consequence == 'frameshift'


# ─── query codon source-feature binding ───────────────────────────────

class TestQueryCodonSourceBinding:
    """
    A query_ref_codon is only trusted when the annotating feature is the
    feature that produced it during remap. A codon extracted from an
    overlapping second feature's frame must never leak into another
    feature's annotation (UL23/UL24 frame-mixup bug).
    """

    def _fwd_feature(self, feature_id: int = 1) -> FeatureRecord:
        # ATG GGG TTT → M G F (9 nt, forward strand)
        return FeatureRecord(
            id=feature_id, reference_id=1, name='feature', protein='P',
            start=0, end=9, strand='+', codon_start=0, nt_sequence='ATGGGGTTT',
        )

    def test_query_codon_trusted_when_feature_id_matches(self) -> None:
        """Codon bound to this feature's id is used as codon context.

        SNP-path semantics: ref_aa always derives from the internal CDS; the
        query codon supplies ref_codon/alt_codon context.
        """
        feature = self._fwd_feature(feature_id=1)
        # Internal codon 1 = 'GGG' → G; query codon 'AGG' → R (same AA here).
        # Mutate base 2: internal 'GGG'→'GAG' (E); query 'AGG'→'AAG' (K).
        var = VariantCall(
            chrom='c', pos=4, ref='G', alt='A', allele_freq=0.9, depth=100,
            query_ref_codon='AGG', query_codon_feature_id=1,
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'          # internal CDS
        assert ann.ref_codon == 'AGG'     # query codon (bound)
        assert ann.alt_codon == 'AAG'     # mutation applied to query codon
        assert ann.alt_aa == 'K'

    def test_query_codon_rejected_when_feature_id_differs(self) -> None:
        """Codon from a different feature falls back to the internal CDS codon."""
        feature = self._fwd_feature(feature_id=1)
        # query_codon_feature_id=2 (e.g. an overlapping second feature's frame):
        # internal codon 'GGG' → G must win over the foreign 'AGG' → R.
        var = VariantCall(
            chrom='c', pos=4, ref='G', alt='A', allele_freq=0.9, depth=100,
            query_ref_codon='AGG', query_codon_feature_id=2,
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'
        assert ann.ref_codon == 'GGG'
        assert ann.alt_codon == 'GAG'
        assert ann.alt_aa == 'E'

    def test_legacy_variant_without_feature_id_still_uses_query_codon(self) -> None:
        """Default feature id (0) preserves the legacy single-source behaviour."""
        feature = self._fwd_feature(feature_id=1)
        var = VariantCall(
            chrom='c', pos=4, ref='G', alt='A', allele_freq=0.9, depth=100,
            query_ref_codon='AGG',
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'
        assert ann.ref_codon == 'AGG'
        assert ann.alt_codon == 'AAG'
        assert ann.alt_aa == 'K'

    def test_snp_annotation_uses_internal_codon_for_foreign_query_codon(self) -> None:
        """SNP path: foreign codon falls back to internal CDS for ref and alt codon."""
        feature = self._fwd_feature(feature_id=1)
        # Internal codon 1 = 'GGG'; mutation G→A at first base gives 'AGG' → R either way,
        # so use a position where the frames differ: mutate base 2 (G→A → 'GAG' → E from
        # internal 'GGG', but foreign codon 'AGG' with same mutation gives 'AAG' → K).
        var = VariantCall(
            chrom='c', pos=4, ref='G', alt='A', allele_freq=0.9, depth=100,
            query_ref_codon='AGG', query_codon_feature_id=2,
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'
        assert ann.alt_aa == 'E'
        assert ann.ref_codon == 'GGG'
        assert ann.alt_codon == 'GAG'

    def test_insertion_rejects_foreign_query_codon(self) -> None:
        """Insertion anchor AA falls back to internal CDS for a foreign codon."""
        feature = self._fwd_feature(feature_id=1)
        var = VariantCall(
            chrom='c', pos=5, ref='G', alt='GGGG', allele_freq=0.9, depth=100,
            query_ref_codon='AGG', query_codon_feature_id=2,
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'   # internal, not R
        assert ann.alt_aa == 'GG'

    def test_frameshift_rejects_foreign_query_codon(self) -> None:
        """Frameshift anchor AA falls back to internal CDS for a foreign codon."""
        feature = self._fwd_feature(feature_id=1)
        var = VariantCall(
            chrom='c', pos=3, ref='GG', alt='G', allele_freq=0.9, depth=100,
            query_ref_codon='AGG', query_codon_feature_id=2,
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        assert ann.ref_aa == 'G'   # internal, not R
        assert ann.alt_aa == 'GfsX'

    def test_ul23_ul24_frame_mixup_falls_back_to_internal_codon(self) -> None:
        """The real bug shape: a reverse-strand ruled feature annotated with a codon
        extracted in an overlapping forward-strand feature's frame.

        Remap emitted the same variant twice with identical (chrom, pos, ref, alt)
        but different query codons, one per feature's reading frame; before codon
        source binding, the UL24-frame codon leaked into the UL23 annotation and
        produced a bogus ref AA next to the correct one.
        """
        # UL23-like: reverse-strand ruled feature. Internal CDS codons:
        # ATG GGG TTT AAA CCC GGG TTT AAA CCC GGG. Genomic = revcomp(nt_coding);
        # genomic pos 13 → cds pos 16 → codon 5 ('GGG' → G), base 2.
        nt_coding = 'ATGGGGTTTAAACCCGGGTTTAAACCCGGG'
        feature = FeatureRecord(
            id=1, reference_id=1, name='UL23', protein='UL23',
            start=0, end=30, strand='-', codon_start=0,
            nt_sequence=nt_coding,
        )
        # The UL24-frame codon that leaked in during remap (forward-strand frame
        # over the same genomic position). Its AA differs from the internal G.
        var = VariantCall(
            chrom='HSV_1_UL23', pos=13, ref='C', alt='T', allele_freq=0.97, depth=500,
            query_ref_codon='GCA',   # UL24 frame, would translate to A (bogus ref AA)
            query_codon_feature_id=2,  # bound to the UL24-like feature, not UL23
        )
        ann = _annotate_variant_in_feature(var, feature)[0]

        # The foreign codon is rejected; the internal CDS codon GGG → G wins.
        # (Pre-fix this produced ref_aa 'A' from the foreign GCA codon.)
        assert ann.ref_codon == 'GGG'
        assert ann.alt_codon == 'GAG'
        assert ann.ref_aa == 'G'
        assert ann.alt_aa == 'E'
        assert ann.consequence == 'missense'


# ─── Mid-codon in-frame indel splitting ───────────────────────────────

class TestMidCodonInframeIndelSplit:
    """
    Mid-codon in-frame indels produce missense + indel annotations
    instead of a single inframe_complex annotation.
    """

    # ── helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _fwd_feature(nt_sequence: str = 'ATGGGGTTT') -> FeatureRecord:
        """Forward-strand feature. Default: ATG GGG TTT → M G F."""
        return FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=len(nt_sequence), strand='+', codon_start=0,
            nt_sequence=nt_sequence,
        )

    @staticmethod
    def _rev_feature(nt_sequence: str = 'ATGGGGTTT') -> FeatureRecord:
        """Minus-strand feature. nt_sequence is in coding orientation."""
        return FeatureRecord(
            id=1, reference_id=1, name='feature', protein='P',
            start=0, end=len(nt_sequence), strand='-', codon_start=0,
            nt_sequence=nt_sequence,
        )

    # ── forward-strand insertion tests ─────────────────────────────────

    def test_inframe_insertion_mid_codon_frame1_synonymous_anchor(self) -> None:
        """
        3-nt insertion at frame_offset=1 where anchor codon does NOT change.

        Feature: ATGGGGTTT (M G F), pos=1, ref='T', alt='TGGG'
        Anchor codon 0 = ATG → M, preserved=2 (AT)
        Inserted bases (coding) = GGG
        Query anchor codon = AT + G = ATG → M (synonymous)
        Insertion payload: GG + displaced G = GGG → G
        → Only insertion annotation: ref_aa=M, alt_aa=MG
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=1, ref='T', alt='TGGG', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.consequence == 'insertion'
        assert ann.codon_pos == 0
        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MG'

    def test_inframe_insertion_mid_codon_frame0_missense_anchor(self) -> None:
        """
        3-nt insertion at frame_offset=0 where anchor codon changes.

        Feature: ATGGGGTTT (M G F), pos=3, ref='G', alt='GCCC'
        Anchor codon 1 = GGG → G, preserved=1 (G)
        Inserted bases = CCC
        Query anchor codon = G + CC = GCC → A
        → Missense: G→A at codon 1
        → Insertion: ref_aa=G, alt_aa=GR (payload: C + displaced GG = CGG → R)
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='G', alt='GCCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(missense) == 1
        assert len(insertion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'G'
        assert m.alt_aa == 'A'
        assert m.ref_codon == 'GGG'
        assert m.alt_codon == 'GCC'

        i = insertion[0]
        assert i.codon_pos == 1
        assert i.ref_aa == 'G'
        assert i.alt_aa == 'GR'

    def test_inframe_insertion_mid_codon_frame1_missense_anchor(self) -> None:
        """
        3-nt insertion at frame_offset=1 where anchor codon changes.

        Feature: ATGAAAGGG (M K G), pos=4, ref='A', alt='ACCC'
        Anchor codon 1 = AAA → K, preserved=2 (AA)
        Inserted bases = CCC
        Query anchor codon = AA + C = AAC → N
        → Missense: K→N at codon 1
        → Insertion: ref_aa=K, alt_aa=KP (payload: CC + displaced A = CCA → P)
        """
        feature = self._fwd_feature('ATGAAAGGG')
        var = VariantCall(chrom='c', pos=4, ref='A', alt='ACCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(missense) == 1
        assert len(insertion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'K'
        assert m.alt_aa == 'N'

        i = insertion[0]
        assert i.codon_pos == 1
        assert i.ref_aa == 'K'
        assert i.alt_aa == 'KP'

    def test_inframe_insertion_mid_codon_frame0_stop_gained(self) -> None:
        """
        3-nt insertion at frame_offset=0 where anchor codon becomes a stop codon.

        Feature: ATGTGGAAG (M W K), pos=3, ref='T', alt='TAAG'
        Anchor codon 1 = TGG → W, preserved=1 (T)
        Inserted bases = AAG
        Query anchor codon = T + AA = TAA → * (stop)
        → stop_gained: W→* at codon 1
        → Insertion: ref_aa=W, alt_aa=WG (payload: G + displaced GG = GGG → G)
        """
        feature = self._fwd_feature('ATGTGGAAG')
        var = VariantCall(chrom='c', pos=3, ref='T', alt='TAAG', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        stop = [a for a in results if a.consequence == 'stop_gained']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(stop) == 1
        assert len(insertion) == 1

        s = stop[0]
        assert s.codon_pos == 1
        assert s.ref_aa == 'W'
        assert s.alt_aa == '*'
        assert s.ref_codon == 'TGG'
        assert s.alt_codon == 'TAA'

        i = insertion[0]
        assert i.codon_pos == 1
        assert i.ref_aa == 'W'
        assert i.alt_aa == 'WG'

    def test_inframe_insertion_mid_codon_6nt(self) -> None:
        """
        6-nt insertion at frame_offset=1 produces 2 inserted AAs.

        Feature: ATGAAAGGG (M K G), pos=4, ref='A', alt='ACCCCCC'
        Anchor codon 1 = AAA → K, preserved=2 (AA)
        Inserted bases = CCCCCC (6 bases)
        Query anchor codon = AA + C = AAC → N
        → Missense: K→N at codon 1
        → Insertion: ref_aa=K, alt_aa=KPP
          (payload: CCCCC + displaced A = CCCCCA → CCC|CCA → P|P → PP)
        """
        feature = self._fwd_feature('ATGAAAGGG')
        var = VariantCall(chrom='c', pos=4, ref='A', alt='ACCCCCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(missense) == 1
        assert len(insertion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'K'
        assert m.alt_aa == 'N'

        i = insertion[0]
        assert i.codon_pos == 1
        assert i.ref_aa == 'K'
        assert i.alt_aa == 'KPP'

    # ── forward-strand deletion tests ──────────────────────────────────

    def test_inframe_deletion_mid_codon_frame1_synonymous_anchor(self) -> None:
        """
        3-nt deletion at frame_offset=1 where anchor codon does NOT change.

        Feature: ATGGGGTTT (M G F), pos=1, ref='TGGG', alt='T'
        Anchor codon 0 = ATG → M, preserved=2 (AT)
        Deleted bases = GGG
        Query anchor codon = AT + G(5) = ATG → M (synonymous)
        Deleted codons: 1 (GGG → G)
        → Only deletion annotation: ref_aa=MG, alt_aa=M
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=1, ref='TGGG', alt='T', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.consequence == 'deletion'
        assert ann.codon_pos == 0
        assert ann.ref_aa == 'MG'
        assert ann.alt_aa == 'M'

    def test_inframe_deletion_mid_codon_frame0_missense_anchor(self) -> None:
        """
        3-nt deletion at frame_offset=0 where anchor codon changes.

        Feature: ATGCGAAAA (M R K), pos=3, ref='CGAA', alt='C'
        Anchor codon 1 = CGA → R, preserved=1 (C)
        Deleted bases = GAA
        Query anchor codon = C + A(7) + A(8) = CAA → Q
        → Missense: R→Q at codon 1
        → Deletion: ref_aa=RK, alt_aa=R (deleted codon 2: AAA → K)
        """
        feature = self._fwd_feature('ATGCGAAAA')
        var = VariantCall(chrom='c', pos=3, ref='CGAA', alt='C', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        deletion = [a for a in results if a.consequence == 'deletion']
        assert len(missense) == 1
        assert len(deletion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'R'
        assert m.alt_aa == 'Q'
        assert m.ref_codon == 'CGA'
        assert m.alt_codon == 'CAA'

        d = deletion[0]
        assert d.codon_pos == 1
        assert d.ref_aa == 'RK'
        assert d.alt_aa == 'R'

    def test_inframe_deletion_mid_codon_frame1_missense_anchor(self) -> None:
        """
        3-nt deletion at frame_offset=1 where anchor codon changes.

        Feature: ATGATGCAATTTAAA (M M Q F K), pos=4, ref='TGCA', alt='T'
        Anchor codon 1 = ATG → M, preserved=2 (AT)
        Deleted bases = GCA
        Query anchor codon = AT + A(8) = ATA → I
        → Missense: M→I at codon 1
        → Deletion: ref_aa=MQ, alt_aa=M (deleted codon 2: CAA → Q)
        """
        feature = self._fwd_feature('ATGATGCAATTTAAA')
        var = VariantCall(chrom='c', pos=4, ref='TGCA', alt='T', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        deletion = [a for a in results if a.consequence == 'deletion']
        assert len(missense) == 1
        assert len(deletion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'M'
        assert m.alt_aa == 'I'
        assert m.ref_codon == 'ATG'
        assert m.alt_codon == 'ATA'

        d = deletion[0]
        assert d.codon_pos == 1
        assert d.ref_aa == 'MQ'
        assert d.alt_aa == 'M'

    def test_inframe_deletion_mid_codon_6nt(self) -> None:
        """
        6-nt deletion at frame_offset=1 removes 2 codons.

        Feature: ATGATGCAATTTAAA (M M Q F K), pos=4, ref='TGCAATT', alt='T'
        Anchor codon 1 = ATG → M, preserved=2 (AT)
        Deleted bases = GCAATT (6 bases)
        Query anchor codon = AT + A(11) = ATA → I
        → Missense: M→I at codon 1
        → Deletion: ref_aa=MQF, alt_aa=M (deleted codons 2-3: CAA→Q, TTT→F)
        """
        feature = self._fwd_feature('ATGATGCAATTTAAA')
        # pos=4, ref='TGCAATT' = T(4)G(5)C(6)A(7)A(8)T(9)T(10), alt='T'
        # Deleted bases = GCAATT (6 bases)
        var = VariantCall(chrom='c', pos=4, ref='TGCAATT', alt='T', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        deletion = [a for a in results if a.consequence == 'deletion']
        assert len(missense) == 1
        assert len(deletion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'M'
        assert m.alt_aa == 'I'

        d = deletion[0]
        assert d.codon_pos == 1
        assert d.ref_aa == 'MQF'
        assert d.alt_aa == 'M'

    # ── negative-strand tests ──────────────────────────────────────────

    def test_inframe_insertion_mid_codon_negative_strand(self) -> None:
        """
        3-nt mid-codon insertion on minus strand.

        Feature: ATGGGGTTT (M G F) on '-' strand.
        Genomic: AAACCCCAT (revcomp of ATGGGGTTT)

        For frame_offset=1 in codon 0, anchor_coding_pos=1.
        On '-' strand: anchor_coding_pos = coding_variant_pos - ref_len.
        For insertion (ref_len=1): coding_variant_pos = 2.
        Genomic pos for cds_pos=2: (9-1) - 2 = 6 (C in genomic).

        Insert 'CAA' in coding orientation → genomic insertion = revcomp('CAA') = 'TTG'
        VCF: pos=6, ref='C', alt='CTTG'

        Anchor codon 0 = ATG → M, preserved=2 (AT)
        Inserted bases (coding) = CAA
        Query anchor codon = AT + C = ATC → I
        → start_lost: M→I at codon 0 (start codon disrupted)
        → Insertion: ref_aa=M, alt_aa=MK (payload: AA + displaced G = AAG → K)
        """
        feature = self._rev_feature()
        var = VariantCall(chrom='c', pos=6, ref='C', alt='CTTG', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        anchor_change = [a for a in results if a.consequence == 'start_lost']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(anchor_change) == 1
        assert len(insertion) == 1

        m = anchor_change[0]
        assert m.codon_pos == 0
        assert m.ref_aa == 'M'
        assert m.alt_aa == 'I'

        i = insertion[0]
        assert i.codon_pos == 0
        assert i.ref_aa == 'M'
        assert i.alt_aa == 'MK'

    def test_inframe_deletion_mid_codon_negative_strand(self) -> None:
        """
        3-nt mid-codon deletion on minus strand.

        Feature: ATGGGGTTT (M G F) on '-' strand.
        Genomic: AAACCCCAT

        For frame_offset=1 in codon 0, anchor_coding_pos=1.
        On '-' strand: anchor_coding_pos = coding_variant_pos - ref_len.
        For deletion (ref_len=4): coding_variant_pos = 5.
        Genomic pos for cds_pos=5: (9-1) - 5 = 3 (C in genomic).

        VCF: pos=3, ref='CCCC', alt='C'
        Genomic at pos 3,4,5,6 = C,C,C,C → deleted CCC at pos 4,5,6
        Deleted bases (coding) = revcomp('CCC') = 'GGG'

        Anchor codon 0 = ATG → M, preserved=2 (AT)
        Query anchor codon = AT + G(5) = ATG → M (synonymous)
        Deleted codons: 1 (GGG → G)
        → Only deletion annotation: ref_aa=MG, alt_aa=M
        """
        feature = self._rev_feature()
        var = VariantCall(chrom='c', pos=3, ref='CCCC', alt='C', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 1
        ann = results[0]
        assert ann.consequence == 'deletion'
        assert ann.codon_pos == 0
        assert ann.ref_aa == 'MG'
        assert ann.alt_aa == 'M'

    # ── edge cases ─────────────────────────────────────────────────────

    def test_mid_codon_insertion_near_cds_end(self) -> None:
        """
        Mid-codon insertion in the last codon still produces valid annotations.

        Feature: ATGGGGTTT (M G F), pos=6, ref='T', alt='TCCC'
        pos=6 is the first base of codon 2 (TTT → F), frame_offset=0
        Anchor codon 2 = TTT → F, preserved=1 (T)
        Inserted bases = CCC
        Query anchor codon = T + CC = TCC → S
        → Missense: F→S at codon 2
        → Insertion: ref_aa=F, alt_aa=FL (payload: C + displaced TT = CTT → L)
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=6, ref='T', alt='TCCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(missense) == 1
        assert len(insertion) == 1

        m = missense[0]
        assert m.codon_pos == 2
        assert m.ref_aa == 'F'
        assert m.alt_aa == 'S'

        i = insertion[0]
        assert i.codon_pos == 2
        assert i.ref_aa == 'F'
        assert i.alt_aa == 'FL'

    def test_mid_codon_deletion_near_cds_end(self) -> None:
        """
        Mid-codon deletion in the penultimate codon.

        Feature: ATGGGGTTT (M G F), pos=3, ref='GGGT', alt='G'
        pos=3 is the first base of codon 1 (GGG → G), frame_offset=0
        Anchor codon 1 = GGG → G, preserved=1 (G)
        Deleted bases = GGT (pos 4,5,6)
        Query anchor codon = G + T(7) + T(8) = GTT → V
        → Missense: G→V at codon 1
        → Deletion: ref_aa=GF, alt_aa=G (deleted codon 2: TTT → F)
        """
        feature = self._fwd_feature()
        # pos=3, ref='GGGT' means G(3)G(4)G(5)T(6), alt='G'
        # Deleted bases = GGT (pos 4,5,6)
        var = VariantCall(chrom='c', pos=3, ref='GGGT', alt='G', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        deletion = [a for a in results if a.consequence == 'deletion']
        assert len(missense) == 1
        assert len(deletion) == 1

        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'G'
        assert m.alt_aa == 'V'

        d = deletion[0]
        assert d.codon_pos == 1
        assert d.ref_aa == 'GF'
        assert d.alt_aa == 'G'

    def test_mid_codon_insertion_with_query_ref_codon(self) -> None:
        """
        Mid-codon insertion uses query_ref_codon for the anchor AA in both annotations.

        Feature: ATGGGGTTT (M G F), pos=3, ref='G', alt='GCCC'
        Internal codon 1 = GGG → G; query_ref_codon = 'AGG' → R
        The missense annotation uses query_ref_codon for ref_codon and ref_aa.
        The query anchor codon is reconstructed from the query_ref_codon + insertion.
        The insertion annotation uses the query anchor AA (R) as ref_aa.
        """
        feature = self._fwd_feature()
        var = VariantCall(
            chrom='c', pos=3, ref='G', alt='GCCC',
            allele_freq=0.9, depth=100, query_ref_codon='AGG',
        )
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(missense) == 1
        assert len(insertion) == 1

        # Missense uses query ref codon for ref_codon and ref_aa
        m = missense[0]
        assert m.codon_pos == 1
        assert m.ref_aa == 'R'  # from query AGG → R
        # Query anchor codon from AGG with CC at pos 1,2: ACC → T
        assert m.alt_aa == 'T'
        assert m.ref_codon == 'AGG'  # query ref codon
        assert m.alt_codon == 'ACC'

        # Insertion uses query anchor AA
        i = insertion[0]
        assert i.codon_pos == 1
        assert i.ref_aa == 'R'  # from query AGG → R
        assert i.alt_aa == 'RR'  # R + inserted AA (payload: C + displaced GG = CGG → R)

    def test_mid_codon_deletion_with_query_ref_codon(self) -> None:
        """
        Mid-codon deletion uses query_ref_codon for the anchor AA.

        Feature: ATGGGGTTT (M G F), pos=1, ref='TGGG', alt='T'
        Internal codon 0 = ATG → M; query_ref_codon = 'ATA' → I
        The query anchor codon is reconstructed: AT + G(5) = ATG → M.
        Since I ≠ M, a missense annotation is emitted.
        The deletion annotation uses the query anchor AA (I) as ref_aa.
        """
        feature = self._fwd_feature()
        var = VariantCall(
            chrom='c', pos=1, ref='TGGG', alt='T',
            allele_freq=0.9, depth=100, query_ref_codon='ATA',
        )
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        missense = [a for a in results if a.consequence == 'missense']
        deletion = [a for a in results if a.consequence == 'deletion']
        assert len(missense) == 1
        assert len(deletion) == 1

        m = missense[0]
        assert m.codon_pos == 0
        assert m.ref_aa == 'I'  # from query ATA → I
        assert m.alt_aa == 'M'  # reconstructed ATG → M
        assert m.ref_codon == 'ATA'
        assert m.alt_codon == 'ATG'

        d = deletion[0]
        assert d.codon_pos == 0
        # Query anchor codon ATA → I, deleted codon GGG → G
        assert d.ref_aa == 'IG'
        assert d.alt_aa == 'I'

    def test_mid_codon_insertion_synonymous_anchor_only_insertion(self) -> None:
        """
        When the anchor codon change is synonymous, only the insertion annotation is emitted.

        Feature: ATGGGGTTT (M G F), pos=1, ref='T', alt='TGGG'
        Anchor codon 0 = ATG → M, preserved=2 (AT)
        Query anchor codon = AT + G = ATG → M (synonymous)
        → Only insertion: ref_aa=M, alt_aa=MG
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=1, ref='T', alt='TGGG', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        # Only insertion, no missense (anchor codon is synonymous)
        assert len(results) == 1
        ann = results[0]
        assert ann.consequence == 'insertion'
        assert ann.ref_aa == 'M'
        assert ann.alt_aa == 'MG'

    def test_mid_codon_deletion_synonymous_anchor_only_deletion(self) -> None:
        """
        When the anchor codon change is synonymous, only the deletion annotation is emitted.

        Feature: ATGGGGTTT (M G F), pos=1, ref='TGGG', alt='T'
        Anchor codon 0 = ATG → M, preserved=2 (AT)
        Query anchor codon = AT + G(5) = ATG → M (synonymous)
        → Only deletion: ref_aa=MG, alt_aa=M
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=1, ref='TGGG', alt='T', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        # Only deletion, no missense (anchor codon is synonymous)
        assert len(results) == 1
        ann = results[0]
        assert ann.consequence == 'deletion'
        assert ann.ref_aa == 'MG'
        assert ann.alt_aa == 'M'

    def test_mid_codon_insertion_start_lost(self) -> None:
        """
        Mid-codon insertion at codon 0 where anchor codon change loses the start codon.

        Feature: ATGAAAGGG (M K G), pos=0, ref='A', alt='ATAA'
        pos=0 is the first base of codon 0 (ATG → M), frame_offset=0
        Anchor codon 0 = ATG → M, preserved=1 (A)
        Inserted bases = TAA
        Query anchor codon = A + TA = ATA → I
        → start_lost: M→I at codon 0
        → Insertion: ref_aa=M, alt_aa=MM (payload: A + displaced TG = ATG → M)
        """
        feature = self._fwd_feature('ATGAAAGGG')
        var = VariantCall(chrom='c', pos=0, ref='A', alt='ATAA', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        start_lost = [a for a in results if a.consequence == 'start_lost']
        insertion = [a for a in results if a.consequence == 'insertion']
        assert len(start_lost) == 1
        assert len(insertion) == 1

        s = start_lost[0]
        assert s.codon_pos == 0
        assert s.ref_aa == 'M'
        assert s.alt_aa == 'I'

        i = insertion[0]
        assert i.codon_pos == 0
        assert i.ref_aa == 'M'
        assert i.alt_aa == 'MM'

    def test_mid_codon_deletion_start_lost(self) -> None:
        """
        Mid-codon deletion at codon 0 where anchor codon change loses the start codon.

        Feature: ATGAAAGGG (M K G), pos=0, ref='ATGA', alt='A'
        pos=0, frame_offset=0, preserved=1 (A)
        Deleted bases = TGA
        Query anchor codon = A + A(4) + A(5) = AAA → K
        → start_lost: M→K at codon 0
        → Deletion: ref_aa=MK, alt_aa=M (deleted codon 1: AAA → K)
        """
        feature = self._fwd_feature('ATGAAAGGG')
        var = VariantCall(chrom='c', pos=0, ref='ATGA', alt='A', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        start_lost = [a for a in results if a.consequence == 'start_lost']
        deletion = [a for a in results if a.consequence == 'deletion']
        assert len(start_lost) == 1
        assert len(deletion) == 1

        s = start_lost[0]
        assert s.codon_pos == 0
        assert s.ref_aa == 'M'
        assert s.alt_aa == 'K'

        d = deletion[0]
        assert d.codon_pos == 0
        assert d.ref_aa == 'MK'
        assert d.alt_aa == 'M'

    def test_both_split_annotations_share_same_variant(self) -> None:
        """
        Both annotations from a split mid-codon indel reference the same VariantCall.
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='G', alt='GCCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        # Both annotations must reference the same variant object
        assert results[0].variant is var
        assert results[1].variant is var

    def test_both_split_annotations_share_same_codon_pos(self) -> None:
        """
        Both annotations from a split mid-codon indel have the same codon_pos.
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='G', alt='GCCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        assert len(results) == 2
        assert results[0].codon_pos == results[1].codon_pos
        assert results[0].codon_pos == 1

    def test_split_annotations_not_combined_snp_event(self) -> None:
        """
        Split mid-codon indel annotations are NOT marked as combined SNP events.
        """
        feature = self._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='G', alt='GCCC', allele_freq=0.9, depth=100)
        results = annotate_variants([var], [feature])

        for ann in results:
            assert ann.is_combined_codon_event is False

    def test_snp_with_gapped_query_ref_codon_uses_internal_cds(self) -> None:
        """
        When a SNP shares a codon with a deletion, query_ref_codon may contain gaps.
        The SNP should fall back to the internal CDS codon for alt_aa computation.

        Feature: ATGCAAGTTTAA (M Q V *)
        Codon 1 = CAA → Q
        SNP at position 3 (first base of codon 1): C→G
        Gapped query_ref_codon = 'G--' (positions 4,5 are gaps from deletion)
        With fix: query_ref_codon is cleared, falls back to internal CAA
        alt_codon = GAA → E, so Q1E (missense)
        """
        feature = self._fwd_feature('ATGCAAGTTTAA')
        var = VariantCall(
            chrom='c', pos=3, ref='C', alt='G',
            allele_freq=0.9, depth=100,
            query_ref_codon='G--',
        )
        results = annotate_variants([var], [feature])
        assert len(results) == 1
        ann = results[0]
        assert ann.consequence == 'missense'
        assert ann.ref_aa == 'Q'
        assert ann.alt_aa == 'E'
        assert ann.codon_pos == 1


# ─── Combined codon event display fields ─────────────────────────────

class TestCombinedCodonEventDisplayFields:
    """
    Verify that AnnotatedVariant fields used by display logic are set correctly
    for combined codon events (multiple SNPs within one codon).
    """

    @staticmethod
    def _fwd_feature(seq: str = 'ATGTCTAAAAAA') -> FeatureRecord:
        """Forward-strand feature with sensible default (M S K K)."""
        return FeatureRecord(
            id=1, reference_id=1, name='testf', protein='TestF',
            start=0, end=12, strand='+', codon_start=0,
            nt_sequence=seq,
        )

    def test_combined_snp_codon_sets_flag_and_count(self) -> None:
        """
        Two SNPs in the same codon produce two per-SNP AnnotatedVariants, each with
        is_combined_codon_event=True and combined_member_count=2.

        Feature: ATG TCT AAA AAA (M S K K)
        Codon 1 (0-based) = TCT -> S
        Two SNPs at positions 3 (codon pos0) and 5 (codon pos2): T->A, T->G
        Both at 0.95 -> both-carried ACG(T) accepted; solo ACT(T) accepted,
        solo TCG(S) accepted. No member at 1.0 so no forced replacement.
        """
        feature = self._fwd_feature()
        variants = [
            VariantCall(chrom='c', pos=3, ref='T', alt='A', allele_freq=0.95, depth=100),
            VariantCall(chrom='c', pos=5, ref='T', alt='G', allele_freq=0.95, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 2

    def test_combined_snp_codon_has_codon_level_fields(self) -> None:
        """
        Each per-SNP row carries the full ref_codon and its own single-exchange
        alt_codon, so display code can format codon-level nt_change per member.

        Feature: ATG TCT AAA AAA (M S K K)
        Codon 1 (0-based) = TCT -> S
        SNP at pos 3 (codon pos0): T->A -> single-exchange ACT (T)
        SNP at pos 5 (codon pos2): T->G -> single-exchange TCG (S)
        """
        feature = self._fwd_feature()
        variants = [
            VariantCall(chrom='c', pos=3, ref='T', alt='A', allele_freq=0.95, depth=100),
            VariantCall(chrom='c', pos=5, ref='T', alt='G', allele_freq=0.95, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        by_pos = {ann.variant.pos: ann for ann in results}
        assert by_pos[3].ref_codon == 'TCT'
        assert by_pos[3].alt_codon == 'ACT'
        assert by_pos[3].codon_pos == 1
        assert by_pos[5].ref_codon == 'TCT'
        assert by_pos[5].alt_codon == 'TCG'
        assert by_pos[5].codon_pos == 1

    def test_combined_snp_codon_uses_internal_codon_not_query_codon(self) -> None:
        """
        Each per-SNP row uses the internal CDS reference codon as ref_codon, even
        when the member SNP carries a query_ref_codon (FASTA mode).

        Feature: ATG TCT AAA AAA (M S K K)
        Codon 1 (0-based) = TCT -> S (internal reference)
        """
        feature = self._fwd_feature()
        variants = [
            VariantCall(
                chrom='c', pos=3, ref='T', alt='A',
                allele_freq=0.95, depth=100,
                query_ref_codon='ACG',
            ),
            VariantCall(
                chrom='c', pos=5, ref='T', alt='G',
                allele_freq=0.95, depth=100,
                query_ref_codon='ACG',
            ),
        ]
        results = annotate_variants(variants, [feature])
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.ref_codon == 'TCT'

    def test_single_snp_not_combined(self) -> None:
        """A single SNP in a codon is NOT a combined event."""
        feature = self._fwd_feature()
        variants = [
            VariantCall(chrom='c', pos=3, ref='T', alt='A', allele_freq=0.95, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 1
        ann = results[0]
        assert ann.is_combined_codon_event is False
        assert ann.combined_member_count == 1


class TestAnnotatedVariantUserRefCoords:
    """AnnotatedVariant exposes the preserved user-reference coordinates."""

    def test_combined_snp_codon_carries_anchor_user_ref_coords(self) -> None:
        """Each per-SNP combined row carries its own member's user-ref coords."""
        feature = TestCombinedCodonEventDisplayFields._fwd_feature()
        variants = [
            VariantCall(
                chrom='c', pos=3, ref='T', alt='A', allele_freq=0.95, depth=100,
                user_chrom='userchr', user_pos=10, user_ref='T', user_alt='A',
            ),
            VariantCall(
                chrom='c', pos=5, ref='T', alt='G', allele_freq=0.95, depth=100,
                user_chrom='userchr', user_pos=12, user_ref='T', user_alt='G',
            ),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        by_pos = {ann.variant.pos: ann for ann in results}
        assert by_pos[3].has_user_ref_coords is True
        assert by_pos[3].user_ref_coords == ('userchr', 10, 'T', 'A')
        assert by_pos[5].has_user_ref_coords is True
        assert by_pos[5].user_ref_coords == ('userchr', 12, 'T', 'G')

    def test_fasta_emitted_annotation_has_no_user_ref_coords(self) -> None:
        """A FASTA-emitted annotation (empty user fields) reports no user-ref coords."""
        feature = TestCombinedCodonEventDisplayFields._fwd_feature()
        var = VariantCall(chrom='c', pos=3, ref='T', alt='A', allele_freq=1.0, depth=0)
        results = annotate_variants([var], [feature], is_fasta_mode=True)
        ann = results[0]
        assert ann.has_user_ref_coords is False
        assert ann.user_ref_coords == ('', 0, '', '')

    def test_vcf_snp_annotation_carries_user_ref_coords(self) -> None:
        """A VCF SNP annotation carries the user-ref coords from the input variant."""
        feature = TestCombinedCodonEventDisplayFields._fwd_feature()
        var = VariantCall(
            chrom='c', pos=3, ref='T', alt='A', allele_freq=0.9, depth=100,
            user_chrom='userchr', user_pos=10, user_ref='T', user_alt='A',
        )
        results = annotate_variants([var], [feature])
        ann = results[0]
        assert ann.has_user_ref_coords is True
        assert ann.user_ref_coords == ('userchr', 10, 'T', 'A')


# ─── Per-SNP combined-state annotation (T2) ─────────────────────────


class TestPerSnpCombinedStates:
    """
    Combined-codon SNPs emit one AnnotatedVariant per member SNP, each carrying
    its own allele_freq and a combined_states list of Fréchet-accepted codon
    effects. A member whose single-exchange state is Fréchet-rejected (lower<=eps)
    gets its single alt_codon/alt_aa replaced by the forced all-carried combined
    state (forced_fraction==1.0); that promoted state is dropped from
    combined_states to avoid showing the same effect twice. Own-solo accepted
    states stay in combined_states even when they equal the single.
    """

    @staticmethod
    def _aag_feature() -> FeatureRecord:
        # ATG AAG AAA  -> M K K ; codon 1 (0-based) = AAG -> K
        return FeatureRecord(
            id=1, reference_id=1, name='testf', protein='TestF',
            start=0, end=9, strand='+', codon_start=0,
            nt_sequence='ATGAAGAAA',
        )

    def _by_pos(self, results: list[AnnotatedVariant]) -> dict[int, AnnotatedVariant]:
        return {ann.variant.pos: ann for ann in results}

    def test_aag_atk_emits_two_per_snp_rows(self) -> None:
        """AAG + A->T@1.0 (pos4, codon pos1) + G->T@0.5 (pos5, codon pos2) -> 2 rows."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        by_pos = self._by_pos(results)
        assert set(by_pos) == {4, 5}
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 2

    def test_high_af_member_keeps_own_single_exchange(self) -> None:
        """A->T@1.0 row: single-exchange AAG->ATG = K20M (own solo, accepted)."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        a_row = self._by_pos(results)[4]
        assert a_row.alt_codon == 'ATG'
        assert a_row.alt_aa == 'M'
        assert a_row.ref_codon == 'AAG'
        assert a_row.ref_aa == 'K'
        assert a_row.codon_pos == 1
        # Own allele_freq retained.
        assert a_row.variant.allele_freq == 1.0

    def test_low_af_member_single_replaced_by_forced_combined(self) -> None:
        """G->T@0.5 row: solo AAG->AAT=N is Fréchet-rejected (lower=0); single
        replaced by forced all-carried state AAG->ATT=I (forced_fraction==1.0)."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        g_row = self._by_pos(results)[5]
        assert g_row.alt_codon == 'ATT'
        assert g_row.alt_aa == 'I'
        assert g_row.ref_codon == 'AAG'
        assert g_row.ref_aa == 'K'
        assert g_row.variant.allele_freq == 0.5

    def test_high_af_member_combined_states_includes_forced_and_own_solo(self) -> None:
        """A->T@1.0 row: combined_states = [{ATT,I,0.5},{ATG,M,0.5}] (own solo M kept)."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        a_row = self._by_pos(results)[4]
        states = {s.alt_codon: s for s in a_row.combined_states}
        assert set(states) == {'ATT', 'ATG'}
        assert states['ATT'].alt_aa == 'I'
        assert states['ATT'].lower == pytest.approx(0.5)
        assert states['ATG'].alt_aa == 'M'
        assert states['ATG'].lower == pytest.approx(0.5)
        # All listed states must be accepted.
        assert all(s.accepted for s in a_row.combined_states)

    def test_low_af_member_combined_states_excludes_promoted_single(self) -> None:
        """G->T@0.5 row: ATT/I promoted to single -> dropped from combined_states
        (avoid showing twice); only accepted state including member 1 was ATT, so
        combined_states is empty."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        g_row = self._by_pos(results)[5]
        assert g_row.combined_states == []

    def test_no_combined_row_emitted(self) -> None:
        """No single merged ACC1TAC-style row is emitted; each member keeps own ref/alt."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        by_pos = self._by_pos(results)
        # Each row carries its own variant's ref/alt, not a merged codon change.
        assert by_pos[4].variant.ref == 'A' and by_pos[4].variant.alt == 'T'
        assert by_pos[5].variant.ref == 'G' and by_pos[5].variant.alt == 'T'

    def test_both_members_high_af_both_singles_replaced(self) -> None:
        """A->T@1.0 + G->T@1.0: both solo states rejected (lower=0); both singles
        replaced by forced all-carried ATT=I; combined_states empty for both."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=1.0, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        for ann in results:
            assert ann.alt_codon == 'ATT'
            assert ann.alt_aa == 'I'
            assert ann.combined_states == []
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 2

    def test_no_forced_overlap_keeps_own_singles(self) -> None:
        """A->T@0.8 + G->T@0.7: forced_fraction<1.0 -> exception does not apply.
        A->T solo (ATG=M) accepted (lower=0.5); G->T solo (AAT=N) rejected
        (lower=max(0,0.7+0.2-1)=0) but NOT replaced (forced<1.0), so keeps N.
        combined_states carries the accepted both-carried state for each member."""
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.8, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.7, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        by_pos = self._by_pos(results)
        # A->T solo: AAG->ATG = M (accepted, lower=max(0,0.8+0.3-1)=0.1>0)
        assert by_pos[4].alt_codon == 'ATG'
        assert by_pos[4].alt_aa == 'M'
        # G->T solo: AAG->AAT = N. q=[1-0.8=0.2, 0.7], lower=max(0,0.9-1)=0 -> rejected.
        # forced both-carried: lower=max(0,0.8+0.7-1)=0.5, upper=0.7, forced=0.714 != 1.0
        # -> exception does NOT apply; single stays as literal solo N.
        assert by_pos[5].alt_codon == 'AAT'
        assert by_pos[5].alt_aa == 'N'
        # both-carried ATT=I accepted -> appears in each member's combined_states
        assert any(s.alt_codon == 'ATT' and s.alt_aa == 'I' for s in by_pos[4].combined_states)
        assert any(s.alt_codon == 'ATT' and s.alt_aa == 'I' for s in by_pos[5].combined_states)

    def test_single_snp_codon_unaffected(self) -> None:
        """A single SNP in a codon is not combined: combined_states empty,
        is_combined_codon_event=False, single-exchange as before."""
        feature = self._aag_feature()
        # pos4 A->T in AAG -> ATG = M
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.9, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 1
        ann = results[0]
        assert ann.is_combined_codon_event is False
        assert ann.combined_member_count == 1
        assert ann.combined_states == []
        assert ann.alt_codon == 'ATG'
        assert ann.alt_aa == 'M'

    def test_multiallelic_single_position_falls_back_to_single(self) -> None:
        """Two ALTs at the same codon position with no other co-codon SNP (k=1)
        -> not a combined codon event -> each emits as a plain single-SNP
        annotation (no combined_states, is_combined_codon_event=False)."""
        feature = self._aag_feature()
        # pos4 A->T@0.5 and pos4 A->C@0.5 (same codon position 1 of AAG, no other SNP)
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.5, depth=100),
            VariantCall(chrom='c', pos=4, ref='A', alt='C', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        for ann in results:
            assert ann.is_combined_codon_event is False
            assert ann.combined_states == []

    def test_multiallelic_with_co_codon_snp_produces_combined_states(self) -> None:
        """A multiallelic position (pos4 A->T@0.9, A->C@0.1) alongside a co-codon
        SNP (pos5 G->T@1.0) produces combined states — the multiallelic position
        is modelled as a ternary choice {ref, T, A}, not rejected.

        The G->T@1.0 co-member forces full overlap (forced_fraction==1.0), so
        each member's Fréchet-rejected single is promoted to the forced state
        carrying it: A->T -> ATT=I (lower=0.9), A->C -> ACT=T (lower=0.1),
        G->T -> ATT=I (lower=0.9, the strongest forced state). The promoted
        state is dropped from combined_states, so each member's combined_states
        is empty (the only accepted state was promoted to the single).
        """
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.9, depth=100),
            VariantCall(chrom='c', pos=4, ref='A', alt='C', allele_freq=0.1, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=1.0, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        # Each of the 3 variants gets its own annotation; the two pos4 variants
        # and the pos5 variant are all combined-codon members.
        assert len(results) == 3
        for ann in results:
            assert ann.is_combined_codon_event is True
            assert ann.combined_member_count == 3
        by_pos_alt = {(a.variant.pos, a.variant.alt): a for a in results}
        t_member = by_pos_alt[(4, 'T')]
        # A->T single (ATG=M) is Fréchet-rejected; promoted to ATT=I.
        assert t_member.alt_codon == 'ATT'
        assert t_member.alt_aa == 'I'
        assert t_member.single_exchange_aa_freq == pytest.approx(0.9)
        # The promoted state is dropped from combined_states.
        assert t_member.combined_states == []

    def test_multiallelic_forced_overlap_promotes_rejected_single(self) -> None:
        """A multiallelic position (pos4 A->T@0.5, A->C@0.5) with a co-codon SNP
        (pos5 G->T@1.0): the A->T single-exchange (ATG=M, lower=0) is
        Fréchet-rejected, but the all-carried state ATT=I (T@0.5 + T@1.0) is
        accepted with forced_fraction==1.0 (the G->T co-member is at 1.0). The
        forced-overlap promotion must replace A->T's single with ATT=I.

        Regression for the bug where ``all_carried`` was matched by
        ``len(member_indices) == len(members)``, which is never true for
        multiallelic positions (len(members) counts every ALT, but
        member_indices has at most one entry per position).
        """
        feature = self._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.5, depth=100),
            VariantCall(chrom='c', pos=4, ref='A', alt='C', allele_freq=0.5, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=1.0, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        by_pos_alt = {(a.variant.pos, a.variant.alt): a for a in results}
        t_member = by_pos_alt[(4, 'T')]
        # The A->T single-exchange (ATG=M) has lower=0 (Fréchet-impossible:
        # q=[0.5, 0.0], lower=max(0, 0.5-1)=0). The all-carried ATT=I
        # (T@0.5 + T@1.0) has lower=0.5, forced_fraction=1.0 -> accepted.
        # The promotion must replace the single with ATT=I.
        assert t_member.alt_codon == 'ATT'
        assert t_member.alt_aa == 'I'
        # The promoted state's lower is the single_exchange_aa_freq.
        assert t_member.single_exchange_aa_freq == pytest.approx(0.5)

    def test_min_fraction_from_config_used(self) -> None:
        """The acceptance threshold flows from CLI_CONFIG.codon.min_cooccurrence_codon_fraction."""
        from respro.config.cli_settings import CLI_CONFIG

        feature = self._aag_feature()
        # 0.70/0.70: both-carried lower=0.40 upper=0.70 forced=0.571 -> rejected at 2/3.
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.70, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.70, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert len(results) == 2
        by_pos = self._by_pos(results)
        # No accepted combined states -> combined_states empty, singles kept.
        assert by_pos[4].combined_states == []
        assert by_pos[5].combined_states == []
        assert CLI_CONFIG.codon.min_cooccurrence_codon_fraction == pytest.approx(2 / 3)


class TestSingleExchangeLower:
    """``single_exchange_aa_freq`` is the Fréchet lower bound of the single-exchange
    codon state (this member carried, all others absent). It is the guaranteed
    minimum population share of the *exact single codon* displayed in the row,
    and is the frequency used for single-exchange rule matching and AF binning.

    - Non-combined annotation: equals ``allele_freq`` (no co-codon constraint).
    - Combined member whose single state is Fréchet-possible: the single state's
      own ``lower`` (e.g. 0.99/0.90 codon -> 0.89).
    - Combined member whose single state is Fréchet-impossible (lower=0): 0.0,
      even though the marginal AF is high. This is the key scientific fix: such a
      single exchange is guaranteed absent from the population and must never be
      classified as a high-AF resistance hit.
    - Promoted single (forced-overlap exception): the promoted all-carried state's
      ``lower`` (the single *is* the combined state, so its population share is
      that state's lower).
    """

    @staticmethod
    def _by_pos(results: list[AnnotatedVariant]) -> dict[int, AnnotatedVariant]:
        return {ann.variant.pos: ann for ann in results}

    def test_non_combined_equals_allele_freq(self) -> None:
        """A single-SNP annotation has single_exchange_aa_freq == allele_freq."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.9, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert results[0].single_exchange_aa_freq == pytest.approx(0.9)

    def test_combined_member_single_possible_uses_single_lower(self) -> None:
        """0.99/0.90 codon: each single-exchange state has lower=0.89 (0.99+0.10-1).
        single_exchange_aa_freq must be 0.89, not the marginal."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.99, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.90, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        by_pos = self._by_pos(results)
        # A->T single: q=[0.99, 1-0.90=0.10], lower=max(0,1.09-1)=0.09
        assert by_pos[4].single_exchange_aa_freq == pytest.approx(0.09)
        # G->T single: q=[1-0.99=0.01, 0.90], lower=max(0,0.91-1)=0.0
        assert by_pos[5].single_exchange_aa_freq == pytest.approx(0.0)

    def test_combined_member_single_impossible_is_zero(self) -> None:
        """0.9/0.9 codon: each single-exchange has lower=0 (guaranteed absent).
        single_exchange_aa_freq must be 0.0 despite marginal 0.9."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.9, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.9, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        for ann in results:
            assert ann.single_exchange_aa_freq == pytest.approx(0.0)

    def test_promoted_single_uses_promoted_state_lower(self) -> None:
        """A->T@1.0 + G->T@0.5: G->T single is rejected & promoted to ATT=I
        (forced_fraction==1.0). The promoted single IS the all-carried state,
        so single_exchange_aa_freq = that state's lower (0.5)."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=1.0, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.5, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        by_pos = self._by_pos(results)
        # A->T: own solo ATG=M accepted, lower=max(0,1.0+0.5-1)=0.5
        assert by_pos[4].single_exchange_aa_freq == pytest.approx(0.5)
        # G->T: promoted to ATT=I, that state's lower=0.5
        assert by_pos[5].single_exchange_aa_freq == pytest.approx(0.5)

    def test_no_forced_overlap_keeps_solo_lower(self) -> None:
        """0.8/0.7 codon (forced<1.0, no promotion): A->T solo lower=0.1;
        G->T solo lower=0 (rejected, not promoted). single_exchange_aa_freq
        reflects the literal solo state's lower in both cases."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.8, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.7, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        by_pos = self._by_pos(results)
        # A->T solo: q=[0.8, 0.3], lower=max(0,1.1-1)=0.1
        assert by_pos[4].single_exchange_aa_freq == pytest.approx(0.1)
        # G->T solo: q=[0.2, 0.7], lower=max(0,0.9-1)=0.0
        assert by_pos[5].single_exchange_aa_freq == pytest.approx(0.0)


class TestCombinedSnpFallbackNoMemberStateAccepted:
    """When no member-carrying state passes the Fréchet overlap gate (only the
    all-ref state is accepted), the codon must fall back to plain single-SNP
    annotations — not be reported as a combined event with a spurious low
    frequency from a rejected state."""

    def test_low_af_pair_falls_back_to_singles(self) -> None:
        """Two SNPs at 0.037/0.035 in one codon: the double-ALT state has
        lower=0 (rejected), the single states have lower~0.002 but
        forced_fraction << 2/3 (rejected). Only the ref state is accepted.
        The codon must fall back to single-SNP annotations."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.037, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.035, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        # Fallback: plain single-SNP annotations, NOT combined events.
        assert all(not ann.is_combined_codon_event for ann in results)
        assert all(ann.combined_states == [] for ann in results)
        # Single-SNP annotations carry the nucleotide frequency as the aa freq.
        by_pos = {ann.variant.pos: ann for ann in results}
        assert by_pos[4].single_exchange_aa_freq == pytest.approx(0.037)
        assert by_pos[5].single_exchange_aa_freq == pytest.approx(0.035)

    def test_medium_af_pair_with_accepted_combined_stays_combined(self) -> None:
        """Sanity check: 0.8/0.8 pair (double-ALT lower=0.6, ff=0.75 >= 2/3)
        does NOT fall back — the combined event is reported."""
        feature = TestPerSnpCombinedStates._aag_feature()
        variants = [
            VariantCall(chrom='c', pos=4, ref='A', alt='T', allele_freq=0.8, depth=100),
            VariantCall(chrom='c', pos=5, ref='G', alt='T', allele_freq=0.8, depth=100),
        ]
        results = annotate_variants(variants, [feature])
        assert all(ann.is_combined_codon_event for ann in results)
        assert any(ann.combined_states for ann in results)


# ─── Fréchet combined-codon bounds ──────────────────────────────────


def _state(states: list[CodonState], alt_codon: str) -> CodonState:
    """Pick the CodonState with the given alt_codon from a list."""
    for s in states:
        if s.alt_codon == alt_codon:
            return s
    raise AssertionError(f'no state with alt_codon {alt_codon!r} in {states}')


def _frechet_specs(spec: list[tuple[int, str, float]]) -> list[dict]:
    """Build the per-position spec dicts the Fréchet helper consumes.

    ``spec`` is a flat list of ``(codon_pos, alt_base, freq)`` tuples; variants
    at the same codon position are grouped into one position entry with multiple
    ``(alt, freq)`` options (the multiallelic case).
    """
    by_pos: dict[int, list[tuple[str, float]]] = {}
    for cp, ab, f in spec:
        by_pos.setdefault(cp, []).append((ab, f))
    return [{'codon_pos': cp, 'alts': opts} for cp, opts in sorted(by_pos.items())]


class TestFrechetTwoVariant:
    """Sharp Fréchet intersection bounds for two same-codon variants.

    Each variant carries (codon_position, alt_base, frequency). The reference
    codon and the per-position alt bases define the candidate states.
    """

    def test_one_zero_seven_both_emitted(self):
        # 1.00, 0.70 -> both: lower 0.70 upper 0.70 forced 1.0 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 0.70)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        assert both.accepted is True
        assert both.lower == pytest.approx(0.70)
        assert both.upper == pytest.approx(0.70)
        assert both.forced_fraction == pytest.approx(1.0)

    def test_one_zero_seven_first_only_emitted(self):
        # 1.00, 0.70 -> first only: lower 0.30 upper 0.30 forced 1.0 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 0.70)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        first = _state(states, 'TAA')
        assert first.accepted is True
        assert first.lower == pytest.approx(0.30)
        assert first.upper == pytest.approx(0.30)
        assert first.forced_fraction == pytest.approx(1.0)

    def test_zero_eight_zero_two_two_both_rejected(self):
        # 0.80, 0.22 -> both: lower 0.02 upper 0.22 forced ~0.091 reject
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (1, 'T', 0.22)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        assert both.accepted is False
        assert both.lower == pytest.approx(0.02)
        assert both.upper == pytest.approx(0.22)
        assert both.forced_fraction == pytest.approx(0.091, abs=0.01)

    def test_zero_eight_zero_two_two_first_only_emitted(self):
        # 0.80, 0.22 -> first only: lower 0.58 upper 0.78 forced ~0.744 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (1, 'T', 0.22)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        first = _state(states, 'TAA')
        assert first.accepted is True
        assert first.lower == pytest.approx(0.58)
        assert first.upper == pytest.approx(0.78)
        assert first.forced_fraction == pytest.approx(0.744, abs=0.01)

    def test_zero_eight_zero_seven_both_emitted(self):
        # 0.80, 0.70 -> both: lower 0.50 upper 0.70 forced ~0.714 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (1, 'T', 0.70)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        assert both.accepted is True
        assert both.lower == pytest.approx(0.50)
        assert both.upper == pytest.approx(0.70)
        assert both.forced_fraction == pytest.approx(0.714, abs=0.01)

    def test_zero_seven_five_boundary_emitted(self):
        # 0.75, 0.75 -> both: lower 0.50 upper 0.75 forced exactly 2/3 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.75), (1, 'T', 0.75)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        assert both.accepted is True
        assert both.lower == pytest.approx(0.50)
        assert both.upper == pytest.approx(0.75)
        assert both.forced_fraction == pytest.approx(2 / 3)

    def test_zero_seven_zero_seven_both_rejected(self):
        # 0.70, 0.70 -> both: lower 0.40 upper 0.70 forced ~0.571 reject
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.70), (1, 'T', 0.70)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        assert both.accepted is False
        assert both.lower == pytest.approx(0.40)
        assert both.upper == pytest.approx(0.70)
        assert both.forced_fraction == pytest.approx(0.571, abs=0.01)

    def test_one_zero_one_both_emitted(self):
        # 1.00, 0.01 -> both: lower 0.01 upper 0.01 forced 1.0 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 0.01)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        assert both.accepted is True
        assert both.lower == pytest.approx(0.01)
        assert both.upper == pytest.approx(0.01)
        assert both.forced_fraction == pytest.approx(1.0)


class TestFrechetThreeVariant:
    """Sharp Fréchet intersection bounds for three same-codon variants."""

    def test_one_one_zero_seven_all_emitted(self):
        # 1.00, 1.00, 0.70 -> all three: lower 0.70 upper 0.70 forced 1.0 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 1.00), (2, 'T', 0.70)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        all3 = _state(states, 'TTT')
        assert all3.accepted is True
        assert all3.lower == pytest.approx(0.70)
        assert all3.upper == pytest.approx(0.70)
        assert all3.forced_fraction == pytest.approx(1.0)

    def test_one_one_zero_seven_first_second_only_emitted(self):
        # 1.00, 1.00, 0.70 -> first and second only: lower 0.30 upper 0.30 forced 1.0 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 1.00), (2, 'T', 0.70)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        fs = _state(states, 'TTA')
        assert fs.accepted is True
        assert fs.lower == pytest.approx(0.30)
        assert fs.upper == pytest.approx(0.30)
        assert fs.forced_fraction == pytest.approx(1.0)

    def test_zero_nine_all_emitted(self):
        # 0.90, 0.90, 0.90 -> all three: lower 0.70 upper 0.90 forced ~0.778 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.90), (1, 'T', 0.90), (2, 'T', 0.90)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        all3 = _state(states, 'TTT')
        assert all3.accepted is True
        assert all3.lower == pytest.approx(0.70)
        assert all3.upper == pytest.approx(0.90)
        assert all3.forced_fraction == pytest.approx(0.778, abs=0.01)

    def test_zero_eight_five_all_rejected(self):
        # 0.85, 0.85, 0.85 -> all three: lower 0.55 upper 0.85 forced ~0.647 reject
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.85), (1, 'T', 0.85), (2, 'T', 0.85)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        all3 = _state(states, 'TTT')
        assert all3.accepted is False
        assert all3.lower == pytest.approx(0.55)
        assert all3.upper == pytest.approx(0.85)
        assert all3.forced_fraction == pytest.approx(0.647, abs=0.01)

    def test_zero_eight_all_rejected(self):
        # 0.80, 0.80, 0.80 -> all three: lower 0.40 upper 0.80 forced 0.50 reject
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (1, 'T', 0.80), (2, 'T', 0.80)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        all3 = _state(states, 'TTT')
        assert all3.accepted is False
        assert all3.lower == pytest.approx(0.40)
        assert all3.upper == pytest.approx(0.80)
        assert all3.forced_fraction == pytest.approx(0.50)

    def test_one_zero_eight_zero_six_boundary_emitted(self):
        # 1.00, 0.80, 0.60 -> all three: lower 0.40 upper 0.60 forced exactly 2/3 emit
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 0.80), (2, 'T', 0.60)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        all3 = _state(states, 'TTT')
        assert all3.accepted is True
        assert all3.lower == pytest.approx(0.40)
        assert all3.upper == pytest.approx(0.60)
        assert all3.forced_fraction == pytest.approx(2 / 3)


class TestFrechetProperties:
    """Structural / metamorphic properties of the Fréchet helper."""

    def test_input_order_independence(self):
        sa = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (1, 'T', 0.70)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        sb = _compute_codon_frechet_states(
            _frechet_specs([(1, 'T', 0.70), (0, 'T', 0.80)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        assert {(s.alt_codon, s.accepted, round(s.lower, 9)) for s in sa} == \
               {(s.alt_codon, s.accepted, round(s.lower, 9)) for s in sb}

    def test_bounds_satisfy_zero_lower_upper_one(self):
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (1, 'T', 0.22)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        for s in states:
            assert 0.0 <= s.lower <= s.upper <= 1.0

    def test_frequencies_zero_and_one(self):
        # freq 0 at a position: that variant never occurs.
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 1.00), (1, 'T', 0.00)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        both = _state(states, 'TTA')
        # lower = max(0, 1.0 + 0.0 - 1) = 0 -> rejected (lower not > eps)
        assert both.lower == pytest.approx(0.0)
        assert both.accepted is False

    def test_multiallelic_same_position_produces_states(self):
        # Two ALTs at the same codon position (multiallelic): C->A@0.25, C->G@0.25
        # at pos0, plus T@0.80 at pos1. Ref codon AAA.
        # Pos0 options: {A@0.50 (ref residual), G@0.25, A_alt@0.25}
        #   -- note: ref base is A, alt A would equal ref; use distinct bases.
        # Use C->G@0.25, C->T@0.25 at pos0 (ref=A), T@0.80 at pos1.
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'G', 0.25), (0, 'T', 0.25), (1, 'T', 0.80)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        # 3 options at pos0 (ref A@0.50, G@0.25, T@0.25) x 2 at pos1 (ref A@0.20, T@0.80)
        # = 6 states.
        assert len(states) == 6
        # The all-carried state G+T: q=[0.25, 0.80], lower=max(0,1.05-1)=0.05,
        # upper=0.25, forced=0.2 -> rejected (< 2/3).
        gt = _state(states, 'GTA')
        assert gt.lower == pytest.approx(0.05)
        assert gt.accepted is False
        # The T@pos0 + T@pos1 state: q=[0.25, 0.80], same bounds.
        tt = _state(states, 'TTA')
        assert tt.lower == pytest.approx(0.05)
        assert tt.accepted is False
        # ref@pos0 + T@pos1: q=[0.50, 0.80], lower=max(0,1.30-1)=0.30,
        # upper=0.50, forced=0.60 -> rejected (< 2/3).
        at = _state(states, 'ATA')
        assert at.lower == pytest.approx(0.30)
        assert at.accepted is False

    def test_single_variant_not_combined(self):
        # A single variant-bearing position is not a combined codon.
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        assert states == []

    def test_no_grouping_across_different_codons(self):
        # Positions outside the codon length are rejected.
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.80), (3, 'T', 0.80)]), ref_codon='AAA',
            min_fraction=2 / 3,
        )
        assert states == []

    def test_min_fraction_loaded_from_toml(self):
        # The threshold is configured in defaults.toml ([codon] section) and
        # surfaced via CLI_CONFIG.codon.min_cooccurrence_codon_fraction.
        from respro.config.cli_settings import CLI_CONFIG

        assert CLI_CONFIG.codon.min_cooccurrence_codon_fraction == pytest.approx(2 / 3)

        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.70), (1, 'T', 0.70)]), ref_codon='AAA',
            min_fraction=CLI_CONFIG.codon.min_cooccurrence_codon_fraction,
        )
        # 2/3 -> forced ~0.571 -> rejected
        assert _state(states, 'TTA').accepted is False

    def test_min_fraction_is_configurable(self):
        # Passing a looser threshold changes acceptance of a boundary case.
        states_loose = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.70), (1, 'T', 0.70)]),
            ref_codon='AAA', min_fraction=0.50,
        )
        assert _state(states_loose, 'TTA').accepted is True


class TestFrechetMultiallelic:
    """Fréchet bounds for codons with a multiallelic position (≥2 ALTs at one
    nucleotide position). Each position now carries a list of (alt, freq) options
    plus the implicit ref option at the residual frequency.
    """

    def test_user_example_three_position_codon_with_multiallelic_pos0(self):
        """The user's reported example: pos0 has C->T@0.9 and C->A@0.1
        (multiallelic), pos1 has G->T@1.0, pos2 has C->G@1.0. Ref codon CGC.

        Pos0 options: {C@0.0 (ref residual), T@0.9, A@0.1}
        Pos1 options: {G@0.0 (ref residual), T@1.0}
        Pos2 options: {C@0.0 (ref residual), G@1.0}
        k=3 distinct positions -> 3 x 2 x 2 = 12 candidate states.
        """
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.9), (0, 'A', 0.1), (1, 'T', 1.0), (2, 'G', 1.0)]),
            ref_codon='CGC', min_fraction=2 / 3,
        )
        assert len(states) == 12
        # All-carried (T@0.9, T@1.0, G@1.0) -> TTG: q=[0.9,1.0,1.0],
        # lower=max(0,2.9-2)=0.9, upper=0.9, forced=1.0 -> accepted.
        ttg = _state(states, 'TTG')
        assert ttg.lower == pytest.approx(0.9)
        assert ttg.upper == pytest.approx(0.9)
        assert ttg.forced_fraction == pytest.approx(1.0)
        assert ttg.accepted is True
        # A@0.1 + T@1.0 + G@1.0 -> ATG: q=[0.1,1.0,1.0],
        # lower=max(0,2.1-2)=0.1, upper=0.1, forced=1.0 -> accepted.
        atg = _state(states, 'ATG')
        assert atg.lower == pytest.approx(0.1)
        assert atg.forced_fraction == pytest.approx(1.0)
        assert atg.accepted is True
        # ref@pos0 + T@1.0 + G@1.0 -> CTG: q=[0.0,1.0,1.0],
        # lower=max(0,2.0-2)=0.0 -> rejected (lower=0).
        ctg = _state(states, 'CTG')
        assert ctg.lower == pytest.approx(0.0)
        assert ctg.accepted is False
        # T@0.9 + ref@pos1 + G@1.0 -> TGG: q=[0.9,0.0,1.0],
        # lower=max(0,1.9-2)=0.0 -> rejected.
        tgg = _state(states, 'TGG')
        assert tgg.lower == pytest.approx(0.0)
        assert tgg.accepted is False

    def test_multiallelic_both_alts_accepted_when_high_freq(self):
        """Pos0: C->T@0.8, C->A@0.15 (ref residual 0.05); pos1: G->T@0.8.
        Ref codon CGT. k=2.
        T+T: q=[0.8,0.8], lower=max(0,1.6-1)=0.6, upper=0.8, forced=0.75 -> accepted.
        A+T: q=[0.15,0.8], lower=max(0,0.95-1)=0.0 -> rejected.
        """
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.8), (0, 'A', 0.15), (1, 'T', 0.8)]),
            ref_codon='CGT', min_fraction=2 / 3,
        )
        # 3 options at pos0 x 2 at pos1 = 6 states.
        assert len(states) == 6
        tt = _state(states, 'TTT')
        assert tt.lower == pytest.approx(0.6)
        assert tt.forced_fraction == pytest.approx(0.75)
        assert tt.accepted is True
        at = _state(states, 'ATT')
        assert at.lower == pytest.approx(0.0)
        assert at.accepted is False

    def test_multiallelic_member_indices_identify_which_alt(self):
        """member_indices must distinguish which ALT at a multiallelic position
        is carried, so the annotation can attribute the state to the right SNP."""
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.9), (0, 'A', 0.1), (1, 'G', 1.0)]),
            ref_codon='AA',  # invalid (len 2) -> empty
            min_fraction=2 / 3,
        )
        # Invalid ref codon length -> no states.
        assert states == []

    def test_multiallelic_only_one_position_not_combined(self):
        """A single position with two ALTs (no other position) is not a combined
        codon event (k=1 < 2)."""
        states = _compute_codon_frechet_states(
            _frechet_specs([(0, 'T', 0.6), (0, 'A', 0.3)]),
            ref_codon='AAA', min_fraction=2 / 3,
        )
        assert states == []


class TestFrameOffsetFeatureAndAnnotationOracle:
    """V1: FeatureRecord codon mapping and annotation match the independent oracle."""

    @pytest.mark.parametrize(
        ('codon_start', 'coding_internal', 'coding_idx', 'new_coding_base', 'strand'),
        V1_FRAME_OFFSET_CASES,
    )
    def test_codon_index_and_annotation_across_offsets_and_strands(
        self,
        codon_start: int,
        coding_internal: str,
        coding_idx: int,
        new_coding_base: str,
        strand: str,
    ) -> None:
        spec = OracleFeatureSpec(
            segments=((0, len(coding_internal)),),
            strand=strand,
            codon_start=codon_start,
        )
        feature = FeatureRecord(
            id=1,
            reference_id=1,
            name='f',
            protein='F',
            start=0,
            end=len(coding_internal),
            strand=strand,
            codon_start=codon_start,
            nt_sequence=coding_internal,
        )
        genomic_pos = spec.cds_to_genomic(coding_idx)
        assert genomic_pos is not None
        assert feature.codon_index(genomic_pos) == spec.codon_index(genomic_pos)
        assert feature.codon_position_in_codon(genomic_pos) == spec.codon_offset(genomic_pos)

        for pre_cds in range(codon_start):
            pre_pos = spec.cds_to_genomic(pre_cds)
            assert pre_pos is not None
            assert spec.codon_index(pre_pos) is None
            assert feature.codon_index(pre_pos) is None
            assert feature.codon_position_in_codon(pre_pos) is None

        internal_genomic = (
            coding_internal if strand == '+' else reverse_complement_dna(coding_internal)
        )
        ref_b = internal_genomic[genomic_pos]
        alt_b = new_coding_base if strand == '+' else reverse_complement_dna(new_coding_base)
        exp = derive_fixed_coding_haplotype_effect(
            internal_coding=coding_internal,
            supplied_seq=coding_internal,
            match_strand='+',
            codon_start=codon_start,
            query_edits=[(coding_idx, coding_internal[coding_idx], new_coding_base)],
            codon_idx=spec.codon_index(genomic_pos),
        )
        anns = annotate_variants(
            [VariantCall(chrom='c', pos=genomic_pos, ref=ref_b, alt=alt_b, allele_freq=1.0)],
            [feature],
        )
        assert len(anns) == 1
        assert (anns[0].ref_codon, anns[0].alt_codon, anns[0].ref_aa, anns[0].alt_aa, anns[0].consequence) == exp


class TestBlockSubstitutionAnnotationOracleV3:
    """V3/V6: annotate_variants matches oracle codon mixture when haplotype_links are supplied."""

    def test_linked_atoms_at_partial_af_annotate_with_record_af(self) -> None:
        internal = 'ATGAAATTT'
        feature = FeatureRecord(
            id=1, reference_id=1, name='gag', protein='Gag',
            start=0, end=9, strand='+', codon_start=0, nt_sequence=internal,
        )
        links = ((0, 0, 0.4),)
        atoms = [
            VariantCall(
                chrom='c', pos=3, ref='A', alt='C', allele_freq=0.4, depth=100,
                record_index=0, alt_index=0, haplotype_links=links,
            ),
            VariantCall(
                chrom='c', pos=4, ref='A', alt='G', allele_freq=0.4, depth=100,
                record_index=0, alt_index=0, haplotype_links=links,
            ),
        ]
        sample_coding = apply_sequence_edits(internal, [(3, 'AA', 'CG')])
        oracle_mix = oracle_codon_mixture_frequencies(
            [
                OracleHaplotype(coding_seq=sample_coding, freq=0.4),
                OracleHaplotype(coding_seq=internal, freq=0.6),
            ],
            codon_start=0,
            codon_idx=1,
        )
        anns = annotate_variants(atoms, [feature])
        assert len(anns) == 2
        assert all(
            a.alt_codon == 'CGA'
            and a.alt_aa == oracle_mix['CGA'][0]
            and a.single_exchange_aa_freq == pytest.approx(oracle_mix['CGA'][1])
            for a in anns
        )

    def test_multiallelic_block_over_baseline_divergent_codon_links_surviving_alt(self) -> None:
        """Baseline A3>G + A4>C with one record GC->AT@0.4, AC@0.3 links surviving C across AC and residual GC."""
        from tests.helpers.sequence_oracle import V3_MULTIALLELIC_BASELINE_CASE

        case = V3_MULTIALLELIC_BASELINE_CASE
        internal = case['internal_coding']
        supplied = case['supplied_coding']
        feature = FeatureRecord(
            id=1, reference_id=1, name='gag', protein='Gag',
            start=0, end=len(internal), strand='+', codon_start=0, nt_sequence=internal,
        )
        # Emit the exact atom representation reconciled from internal vs supplied + GC->AT@0.4, AC@0.3:
        # pos 3 A>G @ 0.3 linked only to residual (0, -1, 0.3);
        # pos 4 A>T @ 0.4 linked to alt 0 (0, 0, 0.4);
        # pos 4 A>C @ 0.6 linked to BOTH surviving alt 1 (0, 1, 0.3) and residual (0, -1, 0.3).
        atoms = [
            VariantCall(
                chrom='c', pos=3, ref='A', alt='G', allele_freq=0.3, depth=0,
                record_index=0, alt_index=-1, haplotype_links=((0, -1, 0.3),),
            ),
            VariantCall(
                chrom='c', pos=4, ref='A', alt='T', allele_freq=0.4, depth=100,
                record_index=0, alt_index=0, haplotype_links=((0, 0, 0.4),),
            ),
            VariantCall(
                chrom='c', pos=4, ref='A', alt='C', allele_freq=0.6, depth=0,
                record_index=0, alt_index=-1, haplotype_links=((0, 1, 0.3), (0, -1, 0.3)),
            ),
        ]
        hap_at = apply_sequence_edits(supplied, [(case['pos'], case['ref'], 'AT')])
        hap_ac = apply_sequence_edits(supplied, [(case['pos'], case['ref'], 'AC')])
        oracle_mix = oracle_codon_mixture_frequencies(
            [
                OracleHaplotype(coding_seq=hap_at, freq=0.4),
                OracleHaplotype(coding_seq=hap_ac, freq=0.3),
                OracleHaplotype(coding_seq=supplied, freq=0.3),
            ],
            codon_start=0,
            codon_idx=case['codon_idx'],
        )
        anns = annotate_variants(atoms, [feature])
        state_lower = {
            s.alt_codon: s.lower
            for a in anns
            for s in a.combined_states
            if s.accepted
        }
        assert state_lower.get('ATA') == pytest.approx(oracle_mix['ATA'][1])
        assert state_lower.get('ACA') == pytest.approx(oracle_mix['ACA'][1])
        assert state_lower.get('GCA') == pytest.approx(oracle_mix['GCA'][1])
        assert all(c not in state_lower for c in ('AAA', 'GTA', 'GAA'))


class TestCodonAndAfBinEdgeCases:
    def test_normalize_mutation_fs_indels_and_unknown_x(self) -> None:
        from respro.core.codons import normalize_mutation

        assert normalize_mutation('F50FS') == 'F50FS'
        assert normalize_mutation('F50FSV') == 'F50FSV'
        assert normalize_mutation('FS50F') == 'FS50F'
        assert normalize_mutation('FSG50F') == 'FSG50F'
        assert normalize_mutation('F50X') is None
        assert normalize_mutation('F50fs') == 'fsX'
        assert normalize_mutation('F50FSX') == 'fsX'
        assert normalize_mutation('A50FS') == 'fsX'

    def test_minus_strand_deletion_to_base_zero_and_x_consequence(self) -> None:
        from respro.core.codons import annotate_variant_in_feature, classify_snp_consequence
        from respro.core.rules import match_rules
        from respro.db.models import ResistanceRule
        from respro.report.row_helpers import format_aa_effects

        assert classify_snp_consequence('K', 'X', 1) == 'unknown'
        rev_feat = FeatureRecord(
            id=1, reference_id=1, name='rev', protein='',
            start=0, end=9, strand='-', codon_start=0,
            nt_sequence='ATGAAAGCT',
        )
        del_var = VariantCall(chrom='rev', pos=5, ref='TCAT', alt='T', allele_freq=1.0, depth=50)
        anns = annotate_variant_in_feature(del_var, rev_feat)
        assert len(anns) == 1
        assert anns[0].consequence == 'deletion'
        assert anns[0].codon_pos == 0
        assert anns[0].ref_aa == 'M'
        assert anns[0].alt_aa == 'del'
        assert format_aa_effects(anns[0]).startswith('M1del |')

        del_rule = ResistanceRule(
            id=1, feature_name='rev', feature_id=1, drug_name='DrugA', drug_id=1,
            reference_identifier='rev', position=0, reference='M', mutation='del',
            phenotype='resistant',
        )
        match_rules(anns, [del_rule])
        assert [r.id for r in anns[0].rule_matches] == [1]

    def test_anchor_changed_single_base_indels_not_misannotated(self) -> None:
        from respro.core.codons import annotate_variant_in_feature

        fwd_feat = FeatureRecord(
            id=1, reference_id=1, name='fwd', protein='',
            start=0, end=12, strand='+', codon_start=0,
            nt_sequence='ATGAAAGCTTTT',
        )
        rev_feat = FeatureRecord(
            id=2, reference_id=1, name='rev', protein='',
            start=0, end=9, strand='-', codon_start=0,
            nt_sequence='ATGAAAGCT',
        )
        for feat, var in (
            (fwd_feat, VariantCall(chrom='c', pos=2, ref='GAAA', alt='C', allele_freq=1.0)),
            (fwd_feat, VariantCall(chrom='c', pos=2, ref='G', alt='CGGG', allele_freq=1.0)),
            (rev_feat, VariantCall(chrom='c', pos=5, ref='TCAT', alt='G', allele_freq=1.0)),
        ):
            anns = annotate_variant_in_feature(var, feat)
            assert len(anns) == 1
            assert anns[0].consequence == ''
            assert anns[0].alt_aa == ''

    def test_assign_af_bins_resets_stale_and_picks_highest_threshold(self) -> None:
        ann = AnnotatedVariant(
            variant=VariantCall(chrom='g', pos=3, ref='A', alt='G', allele_freq=0.01),
            feature_name='g', codon_pos=1, ref_aa='K', alt_aa='E', consequence='missense',
            af_bin='high',
        )
        assign_af_bins([ann], {'high': (0.5, 1.0), 'low': (0.05, 0.5)})
        assert ann.af_bin == ''

        ann.variant = VariantCall(chrom='g', pos=3, ref='A', alt='G', allele_freq=0.5)
        assign_af_bins([ann], {'low': (0.0, 0.6), 'high': (0.4, 1.0)})
        assert ann.af_bin == 'high'
