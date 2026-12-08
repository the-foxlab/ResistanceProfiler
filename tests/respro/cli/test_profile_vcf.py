"""
Canonical VCF remap/annotation orientation tests (E1-E7).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from Bio import SeqIO

from respro.core.annotation import annotate_variants, reverse_complement
from respro.core.vcf_to_reference.main import map_vcf_to_matches as reconcile_variants_for_matches
from respro.db.models import FeatureMatch, FeatureRecord, FeatureSegment, VariantCall
from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ
from tests.helpers.cli import strip_ansi
from tests.helpers.sequence_oracle import (
    OracleHaplotype,
    OracleRead,
    apply_sequence_edits,
    oracle_bam_codon_frequencies,
    oracle_codon_mixture_frequencies,
    reverse_complement_dna,
)


def _make_feature(*, strand: str) -> FeatureRecord:
    """Build the shared 18-nt test feature (MQVGN* coding sequence)."""
    return FeatureRecord(
        id=1,
        reference_id=1,
        name='feature',
        protein='P',
        start=0,
        end=18,
        strand=strand,
        codon_start=0,
        nt_sequence='ATGCAAGTCGGAAACTAA',
    )


def _make_split_feature(*, strand: str = '+') -> FeatureRecord:
    """Build a split CDS with a non-coding envelope gap between segments."""
    return FeatureRecord(
        id=2,
        reference_id=1,
        name='split_feature',
        protein='P',
        start=0,
        end=18,
        strand=strand,
        codon_start=0,
        nt_sequence='ATGAAAGGGTCC',
        segments=(
            FeatureSegment(segment_index=0, start=0, end=6),
            FeatureSegment(segment_index=1, start=12, end=18),
        ),
    )


def _make_match(feature: FeatureRecord, *, match_strand: str, query: str, cigar: str) -> FeatureMatch:
    """Build a controlled FeatureMatch for remap tests."""
    return FeatureMatch(
        feature=feature,
        identity=1.0,
        cds_coverage=1.0,
        query_coverage=1.0,
        query_start=0,
        query_end=len(query),
        strand=match_strand,
        cigar=cigar,
    )


def _variant_from_token(token: str) -> VariantCall:
    """Parse compact mutation token like A4G, AGTC5A, C11CAAA."""
    m = re.match(r'^([ACGT]+)(\d+)([ACGT]+)$', token)
    if m is None:
        raise ValueError(f'Invalid token: {token!r}')
    ref, pos_str, alt = m.groups()
    return VariantCall(chrom='c', pos=int(pos_str), ref=ref, alt=alt, allele_freq=0.9, depth=100)


def _token_from_variant(var: VariantCall) -> str:
    """Convert a VariantCall back to compact token form used in examples."""
    return f'{var.ref}{var.pos}{var.alt}'


def _assert_aa_token(ann, expected: str) -> None:
    """Assert expected AA token such as Q1R, Q1fsX, Q1?, QV2Q."""
    if expected.endswith('fsX'):
        assert ann.ref_aa == expected[0]
        assert ann.codon_pos == int(expected[1:-3])
        assert ann.alt_aa == f'{ann.ref_aa}fsX'
        assert ann.consequence == 'frameshift'
        return
    m = re.match(r'^([A-Z*]+)(\d+)([A-Z*]+)$', expected)
    if m is None:
        raise ValueError(f'Invalid AA expectation: {expected!r}')
    ref_aa, pos_str, alt_aa = m.groups()
    assert ann.ref_aa == ref_aa
    if ann.consequence == 'deletion' and len(ref_aa) > len(alt_aa):
        assert ann.codon_pos + 1 == int(pos_str)
    else:
        assert ann.codon_pos == int(pos_str)
    assert ann.alt_aa == alt_aa


class TestStrandComplementViaReconciler:
    """Allele strand transformation is exercised end-to-end through the
    reconciler's minus-strand cases (the former ``_transform_allele`` unit
    helper was removed with the event-level remap pipeline)."""

    def test_snp_complement_on_minus_match(self) -> None:
        """A minus-strand match complements the called base into coding orientation."""
        feature = _make_feature(strand='+')
        query_seq = 'TTAGTTTCCGACTTGCAT'
        match = _make_match(feature, match_strand='-', query=query_seq, cigar='18M')
        var = _variant_from_token('T13C')

        remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

        assert not warnings
        assert len(remapped) == 1
        assert _token_from_variant(remapped[0]) == 'A4G'

    def test_indel_payload_reverse_complemented_on_minus_match(self) -> None:
        """A minus-strand insertion payload is reverse-complemented into coding orientation."""
        feature = _make_feature(strand='+')
        query_seq = 'TTAGTTTCCGACTTGCAT'
        match = _make_match(feature, match_strand='-', query=query_seq, cigar='18M')
        var = _variant_from_token('C11CAAA')

        remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

        assert not warnings
        assert len(remapped) == 1
        assert _token_from_variant(remapped[0]) == 'A5ATTT'


@pytest.mark.parametrize(
    ('feature_strand', 'match_strand', 'query_seq', 'query_token', 'expected_token', 'expected_aa'),
    [
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'A4G', 'A4G', 'Q1R'),
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'A5ATT', 'A5ATT', 'Q1fsX'),
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'CA3C', 'CA3C', 'Q1fsX'),
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'C3CTTT', 'C3CTTT', ('Q1L', 'Q1Q*')),
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'CAAG3C', 'CAAG3C', ('Q1L', 'QV2Q')),
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'A5ATTT', 'A5ATTT', 'Q1QF'),
        ('+', '+', 'ATGCAAGTCGGAAACTAA', 'AGTC5A', 'AGTC5A', 'QV2Q'),
        ('+', '-', 'TTAGTTTCCGACTTGCAT', 'T13C', 'A4G', 'Q1R'),
        ('+', '-', 'TTAGTTTCCGACTTGCAT', 'C11CAAA', 'A5ATTT', 'Q1QF'),
        ('+', '-', 'TTAGTTTCCGACTTGCAT', 'CGAC8C', 'AGTC5A', 'QV2Q'),
        ('-', '-', 'TTAGTTTCCGACTTGCAT', 'T13C', 'T13C', 'Q1R'),
        ('-', '-', 'TTAGTTTCCGACTTGCAT', 'C11CAAA', 'C11CAAA', 'Q1QF'),
        ('-', '-', 'TTAGTTTCCGACTTGCAT', 'CGAC8C', 'CGAC8C', 'QV2Q'),
        ('-', '+', 'ATGCAAGTCGGAAACTAA', 'A4G', 'T13C', 'Q1R'),
        ('-', '+', 'ATGCAAGTCGGAAACTAA', 'A5ATTT', 'C11CAAA', 'Q1QF'),
        ('-', '+', 'ATGCAAGTCGGAAACTAA', 'AGTC5A', 'CGAC8C', 'QV2Q'),
    ],
)
def test_examples_e1_to_e4(
    feature_strand: str,
    match_strand: str,
    query_seq: str,
    query_token: str,
    expected_token: str,
    expected_aa: str,
) -> None:
    """Validate the canonical strand/orientation examples E1-E4."""
    feature = _make_feature(strand=feature_strand)
    match = _make_match(feature, match_strand=match_strand, query=query_seq, cigar='18M')
    var = _variant_from_token(query_token)

    remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

    assert not warnings
    assert len(remapped) == 1
    assert _token_from_variant(remapped[0]) == expected_token, (
        f'feature={feature_strand} match={match_strand} query={query_seq} '
        f'in={query_token} out={_token_from_variant(remapped[0])} expected={expected_token}'
    )

    anns = annotate_variants(remapped, [feature])
    if isinstance(expected_aa, tuple):
        assert len(anns) == len(expected_aa)
        for ann, exp in zip(anns, expected_aa):
            _assert_aa_token(ann, exp)
    else:
        assert len(anns) == 1
        _assert_aa_token(anns[0], expected_aa)


def test_example_e5_query_deletion_rc_orientation() -> None:
    """E5: query has deletion vs reference and query aligns as reverse-complement.

    The reconciler additionally emits the baseline deletion (the sample lacks
    three internal bases); the SNP still projects onto the internal reference
    with the same amino-acid consequence as before reconciliation existed."""
    feature = _make_feature(strand='+')
    query_seq = 'TTAGTTTCCTTGCAT'
    match = _make_match(feature, match_strand='-', query=query_seq, cigar='6M3D9M')
    var = _variant_from_token('C8T')

    remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

    assert not warnings
    tokens = {_token_from_variant(v) for v in remapped}
    assert 'G9A' in tokens
    assert 'AGTC5A' in tokens  # baseline: sample deletion of internal GTC

    anns = annotate_variants(remapped, [feature])
    missense = [a for a in anns if a.consequence == 'missense']
    assert len(missense) == 1
    _assert_aa_token(missense[0], 'G3R')
    assert any(a.consequence == 'deletion' for a in anns)


def test_example_e6_query_insertion_projection_and_no_projection() -> None:
    """E6: one SNP projects through an insertion, one SNP inside the insertion
    modifies the insertion haplotype.

    Under reconciliation a call inside a supplied-only insertion has no CDS
    projection but is not lost: it changes the insertion allele carried by the
    call's sample state (at the call AF), while the plain supplied insertion
    remains at the residual frequency mass."""
    feature = _make_feature(strand='+')
    query_seq = 'ATGCAATTTGTCGGAAACTAA'
    match = _make_match(feature, match_strand='+', query=query_seq, cigar='6M3I12M')
    projected = _variant_from_token('G9A')
    non_projected = _variant_from_token('T7C')

    remapped, warnings = reconcile_variants_for_matches([projected], [match], query_seq)

    assert not warnings
    tokens = {_token_from_variant(v) for v in remapped}
    assert 'G6A' in tokens
    assert 'A5ATTT' in tokens  # baseline: sample insertion of TTT

    anns = annotate_variants(remapped, [feature])
    missense = [a for a in anns if a.consequence == 'missense']
    assert len(missense) == 1
    _assert_aa_token(missense[0], 'V2I')

    remapped_in, warnings_in = reconcile_variants_for_matches(
        [non_projected], [match], query_seq,
    )

    assert not warnings_in
    states = {(v.ref, v.pos, v.alt, round(v.allele_freq, 2)) for v in remapped_in}
    # The call's base sits inside the inserted TTT: the call state carries the
    # substituted insertion at the call AF, the plain insertion at the residual.
    assert ('A', 5, 'ATCT', 0.9) in states
    assert ('A', 5, 'ATTT', 0.1) in states


def test_example_e7_mismatch_column_projection() -> None:
    """E7: SNP at a mismatch column still projects and annotates correctly.

    Reconciled alleles are relative to the internal reference (A5T, not the
    supplied G5T); the second supplied-vs-internal difference is emitted as a
    reference-derived baseline event."""
    feature = _make_feature(strand='+')
    query_seq = 'ATGCAGGTCGGAAGCTAA'
    match = _make_match(feature, match_strand='+', query=query_seq, cigar='18M')
    var = _variant_from_token('G5T')

    remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

    assert not warnings
    tokens = {_token_from_variant(v) for v in remapped}
    assert tokens == {'A5T', 'A5G', 'A13G'}
    sources = {v.source for v in remapped}
    assert 'reference_derived' in sources

    anns = annotate_variants(remapped, [feature])
    q_anns = [a for a in anns if a.alt_aa == 'H']
    assert len(q_anns) == 1
    _assert_aa_token(q_anns[0], 'Q1H')


def test_overlapping_cds_matches_emit_one_remap_per_match() -> None:
    """A single query variant should remap once for each matching CDS map."""
    query_seq = 'ATGAAATTT'
    var = VariantCall(chrom='c', pos=4, ref='A', alt='G', allele_freq=0.9, depth=100)

    feature_a = FeatureRecord(
        id=10,
        reference_id=1,
        name='orf_a',
        protein='A',
        start=0,
        end=9,
        strand='+',
        codon_start=0,
        nt_sequence='ATGAAATTT',
    )
    feature_b = FeatureRecord(
        id=11,
        reference_id=1,
        name='orf_b',
        protein='B',
        start=3,
        end=12,
        strand='+',
        codon_start=0,
        nt_sequence='ATGAAATTT',
    )

    matches = [
        _make_match(feature_a, match_strand='+', query=query_seq, cigar='9M'),
        _make_match(feature_b, match_strand='+', query=query_seq, cigar='9M'),
    ]

    remapped, warnings = reconcile_variants_for_matches([var], matches, query_seq)

    assert not warnings
    assert len(remapped) == 2
    assert {v.pos for v in remapped} == {4, 7}


def test_anchor_ref_mismatch_produces_warning() -> None:
    """VCF REF block mismatching the supplied reference emits a warning and
    excludes the variant (baseline retained)."""
    feature = _make_feature(strand='+')
    query = 'ATGCAAGTCGGAAACTAA'
    match = _make_match(feature, match_strand='+', query=query, cigar='18M')
    var = VariantCall(chrom='c', pos=3, ref='T', alt='G', allele_freq=0.9, depth=100)

    remapped, warnings = reconcile_variants_for_matches([var], [match], query)

    assert len(remapped) == 0
    assert len(warnings) == 1
    assert 'does not match the supplied reference' in warnings[0]


def test_split_feature_remap_projects_second_segment_coordinates() -> None:
    """Split CDS remap must land in the second coding segment, not the envelope gap."""
    feature = _make_split_feature(strand='+')
    query = feature.nt_sequence
    match = _make_match(feature, match_strand='+', query=query, cigar='12M')
    var = VariantCall(chrom='c', pos=6, ref='G', alt='A', allele_freq=0.9, depth=50)

    remapped, warnings = reconcile_variants_for_matches([var], [match], query)

    assert not warnings
    assert len(remapped) == 1
    assert remapped[0].pos == 12


def test_split_feature_envelope_gap_is_treated_as_non_coding() -> None:
    """A position inside the split-feature envelope gap must not annotate against the CDS."""
    feature = _make_split_feature(strand='+')
    gap_variant = VariantCall(chrom='c', pos=6, ref='A', alt='G', allele_freq=0.9, depth=50)

    annotations = annotate_variants([gap_variant], [feature])

    assert len(annotations) == 1
    assert annotations[0].feature_name == ''


def test_split_feature_envelope_gap_call_modifies_insertion_haplotype() -> None:
    """A call anchored on an inserted base (split-feature envelope gap) has no
    CDS projection but modifies the insertion haplotype: the call state carries
    the substituted insertion at the call AF, the plain supplied insertion at
    the residual frequency mass."""
    feature = _make_split_feature(strand='+')
    query = 'ATGAAATTTTTTGGGTCC'
    match = _make_match(feature, match_strand='+', query=query, cigar='6M6I6M')
    var = VariantCall(chrom='c', pos=6, ref='T', alt='G', allele_freq=0.9, depth=50)

    remapped, warnings = reconcile_variants_for_matches([var], [match], query)

    assert not warnings
    states = {(v.ref, v.pos, v.alt, round(v.allele_freq, 2)) for v in remapped}
    assert ('A', 5, 'AGTTTTT', 0.9) in states
    assert ('A', 5, 'ATTTTTT', 0.1) in states


def test_minus_feature_reference_sequence_is_reverse_complement_of_coding_sequence() -> None:
    """Guardrail: minus-feature genomic-forward reference sequence used in examples."""
    assert reverse_complement('ATGCAAGTCGGAAACTAA') == 'TTAGTTTCCGACTTGCAT'


def test_anchor_changed_indel_is_split_forward_orientation() -> None:
    """Non-canonical indel with changed anchor preserves both SNP and indel signal."""
    feature = _make_feature(strand='+')
    query_seq = 'ATGCAAGTCGGAAACTAA'
    match = _make_match(feature, match_strand='+', query=query_seq, cigar='18M')
    # Encodes A->G at anchor plus 3-nt deletion payload in one record.
    var = _variant_from_token('AAGT4G')

    remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

    assert not warnings
    assert len(remapped) == 2
    tokens = {_token_from_variant(v) for v in remapped}
    assert 'A4G' in tokens
    assert 'AAGT4A' in tokens

    anns = annotate_variants(remapped, [feature])
    consequences = {a.consequence for a in anns}
    assert 'missense' in consequences
    assert any(c in consequences for c in ('deletion', 'frameshift'))


def test_anchor_changed_indel_is_split_reverse_orientation() -> None:
    """Reverse-orientation reconciliation preserves both SNP and indel from a
    changed-anchor record."""
    feature = _make_feature(strand='+')
    query_seq = 'TTAGTTTCCGACTTGCAT'
    match = _make_match(feature, match_strand='-', query=query_seq, cigar='18M')
    # REF block matches the supplied reference at pos 8 (query[8:12] = CGAC);
    # the anchor base is changed (C -> G) alongside a 3-nt deletion payload.
    var = _variant_from_token('CGAC8G')

    remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

    assert not warnings
    assert len(remapped) == 2
    snp_count = sum(1 for v in remapped if len(v.ref) == 1 and len(v.alt) == 1)
    indel_count = sum(1 for v in remapped if len(v.ref) != len(v.alt))
    assert snp_count == 1
    assert indel_count == 1

    anns = annotate_variants(remapped, [feature])
    consequences = {a.consequence for a in anns}
    assert 'missense' in consequences
    assert any(c in consequences for c in ('deletion', 'frameshift'))


class TestUserRefCoordsPreserved:
    """remap_variants must carry the original user-reference coordinates through remap."""

    def test_snp_user_ref_coords_survive_forward_remap(self) -> None:
        """A forward-orientation SNP preserves user chrom/pos/ref/alt on the remapped variant."""
        feature = _make_feature(strand='+')
        query_seq = 'ATGCAAGTCGGAAACTAA'
        match = _make_match(feature, match_strand='+', query=query_seq, cigar='18M')
        var = VariantCall(
            chrom='userchr', pos=4, ref='A', alt='G', allele_freq=0.9, depth=100,
        )

        remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

        assert not warnings
        assert len(remapped) == 1
        out = remapped[0]
        assert out.user_chrom == 'userchr'
        assert out.user_pos == 4
        assert out.user_ref == 'A'
        assert out.user_alt == 'G'

    def test_snp_user_ref_coords_survive_reverse_remap(self) -> None:
        """A reverse-orientation SNP preserves the original user coords (not the transformed ones)."""
        feature = _make_feature(strand='+')
        query_seq = 'TTAGTTTCCGACTTGCAT'
        match = _make_match(feature, match_strand='-', query=query_seq, cigar='18M')
        var = VariantCall(
            chrom='userchr', pos=13, ref='T', alt='C', allele_freq=0.9, depth=100,
        )

        remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

        assert not warnings
        assert len(remapped) == 1
        out = remapped[0]
        # Internal coords are transformed (A4G), but user coords stay as supplied.
        assert _token_from_variant(out) == 'A4G'
        assert out.user_chrom == 'userchr'
        assert out.user_pos == 13
        assert out.user_ref == 'T'
        assert out.user_alt == 'C'

    def test_indel_user_ref_coords_survive_reverse_remap(self) -> None:
        """A reverse-orientation indel preserves the original user coords through anchor switching."""
        feature = _make_feature(strand='+')
        query_seq = 'TTAGTTTCCGACTTGCAT'
        match = _make_match(feature, match_strand='-', query=query_seq, cigar='18M')
        var = VariantCall(
            chrom='userchr', pos=11, ref='C', alt='CAAA', allele_freq=0.9, depth=100,
        )

        remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

        assert not warnings
        assert len(remapped) == 1
        out = remapped[0]
        assert out.user_chrom == 'userchr'
        assert out.user_pos == 11
        assert out.user_ref == 'C'
        assert out.user_alt == 'CAAA'

    def test_split_anchor_changed_indel_preserves_user_coords_on_both_events(self) -> None:
        """Both split events of a changed-anchor indel carry the original user coords."""
        feature = _make_feature(strand='+')
        query_seq = 'ATGCAAGTCGGAAACTAA'
        match = _make_match(feature, match_strand='+', query=query_seq, cigar='18M')
        var = VariantCall(
            chrom='userchr', pos=4, ref='AAGT', alt='G', allele_freq=0.9, depth=100,
        )

        remapped, warnings = reconcile_variants_for_matches([var], [match], query_seq)

        assert not warnings
        assert len(remapped) == 2
        for out in remapped:
            assert out.user_chrom == 'userchr'
            assert out.user_pos == 4
            assert out.user_ref == 'AAGT'
            assert out.user_alt == 'G'


def test_fasta_emitted_variant_has_empty_user_ref_coords() -> None:
    """FASTA-emitted variants leave user-ref coords empty (no supplied user reference)."""
    from respro.core.fasta_to_vcf import make_coding_variant as _make_variant_from_coding_nt

    feature = _make_feature(strand='+')
    var = _make_variant_from_coding_nt(feature, coding_nt_idx=3, ref='A', alt='G')

    assert var.user_chrom == ''
    assert var.user_pos == 0
    assert var.user_ref == ''
    assert var.user_alt == ''


class TestVcfConfigFlag:
    """Tests for the --config override flag on `respro vcf` (U3)."""

    def test_help_lists_config_flag(self) -> None:
        """`respro vcf --help` should list the --config flag."""
        from typer.testing import CliRunner

        from respro.cli.main import app

        result = CliRunner().invoke(app, ['vcf', '--help'])
        assert result.exit_code == 0
        assert '--config' in strip_ansi(result.output)

    def test_invalid_override_toml_exits_with_error_naming_bad_key(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        """An override TOML with an unknown key should exit 1 naming the bad key."""
        from typer.testing import CliRunner

        from respro.cli.main import app

        override = tmp_path / 'override.toml'
        override.write_text('[codon]\nbogus = 1\n', encoding='utf-8')
        vcf_path = tmp_path / 'in.vcf'
        vcf_path.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n', encoding='utf-8')
        ref_fasta = tmp_path / 'ref.fasta'
        ref_fasta.write_text('>tiny_ref\nACGTACGTAC\n', encoding='utf-8')
        result = CliRunner().invoke(app, [
            'vcf',
            '--project', str(project_db),
            '--vcf', str(vcf_path),
            '--ref-fasta', str(ref_fasta),
            '--output', str(tmp_path / 'out'),
            '--config', str(override),
        ])
        assert result.exit_code == 1
        assert 'bogus' in result.output
        assert 'Traceback' not in result.output


class TestFormulaEpsilonOverride:
    """A TOML override of [matching] frechet_epsilon must change formula-rule
    gating in a real profile-vcf run (proper config loading, not the
    import-time module constant)."""

    @staticmethod
    def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
        """Formula project: two member rules on gag + one AND formula rule."""
        import textwrap

        from Bio.Seq import Seq
        from Bio.SeqFeature import FeatureLocation, SeqFeature
        from Bio.SeqRecord import SeqRecord

        from respro.cli.init import init_project

        gb_path = tmp_path / 'tiny.gb'
        record = SeqRecord(
            Seq(TINY_REF_SEQ), id='tiny_ref', name='tiny_ref', description='',
        )
        record.annotations['molecule_type'] = 'DNA'
        record.annotations['accessions'] = ['tiny_ref']
        record.features = [
            SeqFeature(
                FeatureLocation(0, 87, strand=1),
                type='CDS',
                qualifiers={'gene': ['gag'], 'product': ['DNA polymerase'],
                            'codon_start': ['1']},
            )
        ]
        with open(gb_path, 'w') as handle:
            SeqIO.write([record], handle, 'genbank')

        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text(
            textwrap.dedent("""\
                feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id
                gag\ttiny_ref\t1\tK\tE\t\tunknown\tmut_a
                gag\ttiny_ref\t2\tA\tT\t\tunknown\tmut_b
                """),
            encoding='utf-8',
        )
        formula_tsv = tmp_path / 'formula.tsv'
        formula_tsv.write_text(
            textwrap.dedent("""\
                group_id\tantiviral\texpression\tphenotype
                formula_1\tComboDrug\tmut_a AND mut_b\tresistant
                """),
            encoding='utf-8',
        )
        project_db = tmp_path / 'proj.db'
        init_project(
            db_path=project_db,
            name='eps-override',
            genbank_paths=[gb_path],
            rules_tsv=rules_tsv,
            formula_rules_tsv=formula_tsv,
            additional_info=False,
        )
        vcf_path = tmp_path / 'sample.vcf'
        vcf_path.write_text(textwrap.dedent("""\
            ##fileformat=VCFv4.2
            ##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">
            ##INFO=<ID=DP,Number=1,Type=Integer,Description="Read Depth">
            #CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
            tiny_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500
            tiny_ref\t7\t.\tG\tA\t80\tPASS\tAF=0.30;DP=200
            """), encoding='utf-8')
        ref_fasta = tmp_path / 'ref.fasta'
        ref_fasta.write_text(f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n', encoding='utf-8')
        return project_db, vcf_path, ref_fasta

    def test_loosened_epsilon_lets_boundary_formula_fire(self, tmp_path: Path) -> None:
        """With default eps the AND (0.95, 0.30) fires at ff=0.833 >= 2/3;
        raising min_fraction to a value just above ff makes the formula
        rejected, and the rejection is lifted only by a loosened
        [matching] frechet_epsilon — proving the override reaches the matcher."""

        from typer.testing import CliRunner

        from respro.cli.main import app

        project_db, vcf_path, ref_fasta = self._setup(tmp_path)

        def _run(config: Path | None, out_name: str) -> str:
            out_dir = tmp_path / out_name
            args = [
                'vcf',
                '--project', str(project_db),
                '--vcf', str(vcf_path),
                '--ref-fasta', str(ref_fasta),
                '--output', str(out_dir),
                '--min-af', '0.01',
                '--min-depth', '0',
            ]
            if config is not None:
                args += ['--config', str(config)]
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 0, result.output
            return list(out_dir.glob('*.html'))[0].read_text()

        # ff = 0.25/0.30 = 0.8333...; min_fraction 0.9 rejects under any eps
        # small enough (0.8333 < 0.9 - eps for eps <= 0.066), so first prove
        # the boundary: min_fraction 0.834 with default eps rejects, with
        # eps=0.002 accepts (0.8333 >= 0.834 - 0.002 = 0.832).
        boundary = tmp_path / 'boundary.toml'
        boundary.write_text(
            '[matching]\nmin_cooccurrence_combination_fraction = 0.834\n',
            encoding='utf-8',
        )
        html_strict = _run(boundary, 'out_strict')
        assert 'No database hits found for this sample.' in html_strict

        loosened = tmp_path / 'loosened.toml'
        loosened.write_text(
            '[matching]\n'
            'min_cooccurrence_combination_fraction = 0.834\n'
            'frechet_epsilon = 0.002\n',
            encoding='utf-8',
        )
        html_loose = _run(loosened, 'out_loose')
        assert 'No database hits found for this sample.' not in html_loose
        assert 'combodrug' in html_loose.lower()

    def test_default_run_matches_no_config_run(self, tmp_path: Path) -> None:
        """A run without --config and a run with an empty override must both
        fire the formula (sanity: the wiring did not change default behaviour)."""
        from typer.testing import CliRunner

        from respro.cli.main import app

        project_db, vcf_path, ref_fasta = self._setup(tmp_path)

        def _run(config, out_name: str) -> str:
            out_dir = tmp_path / out_name
            args = [
                'vcf',
                '--project', str(project_db),
                '--vcf', str(vcf_path),
                '--ref-fasta', str(ref_fasta),
                '--output', str(out_dir),
                '--min-af', '0.01',
                '--min-depth', '0',
            ]
            if config is not None:
                args += ['--config', str(config)]
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 0, result.output
            return list(out_dir.glob('*.html'))[0].read_text()

        empty = tmp_path / 'empty.toml'
        empty.write_text('', encoding='utf-8')
        html_plain = _run(None, 'out_plain')
        html_empty = _run(empty, 'out_empty')
        assert 'combodrug' in html_plain.lower()
        assert 'combodrug' in html_empty.lower()


class TestVcfCliBamCooccurrenceOrientation:
    """V5/V6: `_build_bam_cooccurrence_by_chrom` populates match_strand_by_feature."""

    def test_build_bam_cooccurrence_populates_match_strand_and_annotates_rc_query(
        self, tmp_path: Path,
    ) -> None:
        import pysam

        from respro.core.vcf_coverage import (
            build_bam_cooccurrence_by_chrom as _build_bam_cooccurrence_by_chrom,
        )
        from respro.core.vcf_coverage import (
            close_bam_cooccurrence_handles as _close_bam_cooccurrence_handles,
        )
        from respro.core.vcf_to_reference.main import (
            map_vcf_to_matches as reconcile_variants_for_matches,
        )

        internal_coding = 'ATGAAATTTGGGCCC'
        query_seq = reverse_complement_dna(internal_coding)  # codon 1 (AAA) at forward 9..11 (TTT)
        feature = FeatureRecord(
            id=1, reference_id=1, name='gag', protein='Gag',
            start=0, end=len(internal_coding), strand='+', codon_start=0,
            nt_sequence=internal_coding, aa_sequence='MKFGP',
        )
        match = FeatureMatch(
            feature=feature, identity=1.0, cds_coverage=1.0, query_coverage=1.0,
            query_start=0, query_end=len(query_seq), strand='-',
            cigar=f'{len(internal_coding)}M', cds_start=0,
        )

        # In query_seq = GGGCCCAAATTTCAT:
        # CDS pos 3 (codon 1 pos 0) = query pos 11 ('T') -> T>A
        # CDS pos 4 (codon 1 pos 1) = query pos 10 ('T') -> T>A
        # Spanning reads carry 'AA' at query pos 10..11 (i.e. 'TAA' at 9..11 -> coding 'TTA'/L).
        read_seq = query_seq[:9] + 'TAA' + query_seq[12:]
        bam_path = tmp_path / 'rc_query.bam'
        header = {'HD': {'VN': '1.0'}, 'SQ': [{'SN': 'q', 'LN': len(query_seq)}]}
        with pysam.AlignmentFile(str(bam_path), 'wb', header=header) as bam:
            for i in range(10):
                seg = pysam.AlignedSegment()
                seg.query_name = f'r{i}'
                seg.query_sequence = read_seq
                seg.flag = 0
                seg.reference_id = 0
                seg.reference_start = 0
                seg.mapping_quality = 60
                seg.cigar = ((0, len(read_seq)),)
                seg.query_qualities = pysam.qualitystring_to_array('I' * len(read_seq))
                seg.next_reference_id = -1
                seg.template_length = 0
                bam.write(seg)
        pysam.index(str(bam_path))

        calls = [
            VariantCall(chrom='q', pos=11, ref='T', alt='A', allele_freq=1.0, depth=10),
            VariantCall(chrom='q', pos=10, ref='T', alt='A', allele_freq=1.0, depth=10),
        ]
        reconciled, warnings = reconcile_variants_for_matches(calls, [match], query_seq)
        assert warnings == []

        by_chrom = _build_bam_cooccurrence_by_chrom(
            bam_path=bam_path,
            per_chrom={'q': ('q', query_seq, [match])},
            min_mapq=20,
            min_depth=5,
        )
        try:
            ctx = by_chrom['q']
            assert ctx.match_strand_by_feature == {'gag': '-'}
            anns = annotate_variants(reconciled, [feature], bam_cooccurrence=ctx)
        finally:
            _close_bam_cooccurrence_handles(by_chrom)

        oracle_freqs = oracle_bam_codon_frequencies(
            reads=[OracleRead(qname=f'r{i}', seq=read_seq, start=0) for i in range(10)],
            ref_codon='AAA',
            codon_query_positions=[(0, 11), (1, 10)],
            complement_bases=True,
            min_mapq=20,
            min_depth=5,
        )
        assert oracle_freqs == {'TTA': pytest.approx(1.0)}
        assert len(anns) == 2
        assert all(a.alt_codon == 'TTA' and a.alt_aa == 'L' for a in anns)
        assert all(a.single_exchange_aa_freq == pytest.approx(1.0) for a in anns)


class TestVcfBlockSubstitutionEndToEndV3:
    """V3/V6: parse_vcf -> reconcile_variants_for_matches -> annotate_variants -> JSON/DB round-trip."""

    def test_multiallelic_block_sub_vcf_pipeline_and_persistence(self, tmp_path: Path) -> None:
        import uuid

        from respro.db.results import (
            load_run,
            load_run_from_json,
            reconstruct_annotations,
            save_run,
        )
        from respro.db.schema import create_schema, init_results_db
        from respro.io.vcf import parse_vcf
        from respro.report.non_html_exports import write_json
        from tests.conftest import make_profiling_result

        internal = 'ATGAAATTT'
        feature = FeatureRecord(
            id=1, reference_id=1, name='gag', protein='Gag',
            start=0, end=9, strand='+', codon_start=0, nt_sequence=internal,
        )
        match = _make_match(feature, match_strand='+', query=internal, cigar='9M')

        vcf_path = tmp_path / 'block.vcf'
        vcf_path.write_text(
            '##fileformat=VCFv4.2\n'
            '##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n'
            '##INFO=<ID=DP,Number=1,Type=Integer,Description="DP">\n'
            '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
            'c\t4\t.\tAA\tCG,CT\t100\tPASS\tAF=0.5,0.3;DP=100\n',
            encoding='utf-8',
        )
        parsed = parse_vcf(vcf_path)
        assert [(v.record_index, v.alt_index) for v in parsed] == [(0, 0), (0, 1)]

        reconciled, warnings = reconcile_variants_for_matches(parsed, [match], internal)
        assert warnings == []
        anns = annotate_variants(reconciled, [feature])

        oracle_mix = oracle_codon_mixture_frequencies(
            [
                OracleHaplotype(apply_sequence_edits(internal, [(3, 'AA', 'CG')]), 0.5),
                OracleHaplotype(apply_sequence_edits(internal, [(3, 'AA', 'CT')]), 0.3),
                OracleHaplotype(internal, 0.2),
            ],
            codon_start=0,
            codon_idx=1,
        )
        by_pos_alt = {(a.variant.pos, a.variant.alt): a for a in anns}
        assert by_pos_alt[(3, 'C')].alt_codon == 'CGA'
        assert by_pos_alt[(3, 'C')].single_exchange_aa_freq == pytest.approx(oracle_mix['CGA'][1])
        assert by_pos_alt[(4, 'T')].alt_codon == 'CTA'
        assert by_pos_alt[(4, 'T')].single_exchange_aa_freq == pytest.approx(oracle_mix['CTA'][1])

        # Persist and reload from SQLite and JSON
        project_db = tmp_path / 'proj.db'
        proj_conn = create_schema(project_db)
        proj_conn.execute(
            'INSERT INTO project (name, schema_version, uuid) VALUES (?, ?, ?)',
            ('T', 6, str(uuid.uuid4())),
        )
        proj_conn.commit()
        result = make_profiling_result(
            project_name='T', reference_name='c', reference_length_nt=9,
            sample_name='S', vcf_name='block.vcf', is_fasta_mode=False,
            total_variants=len(reconciled), variants_in_cds=len(reconciled), resistance_hits=0,
            annotations=anns, query_sequence=internal, feature_matches=[match],
        )
        results_db = tmp_path / 'res.db'
        rconn = init_results_db(results_db)
        run_id = save_run(rconn, project_db, proj_conn, result)
        _rr, db_rows = load_run(rconn, run_id)
        db_anns = reconstruct_annotations(db_rows)
        assert db_anns[0].variant.haplotype_links == anns[0].variant.haplotype_links
        rconn.close()

        json_path = tmp_path / 'res.results.json'
        write_json(result, json_path, project_conn=proj_conn, project_db_path=project_db)
        _jr, jrows, _jg, _jf, _jc = load_run_from_json(json_path)
        json_anns = reconstruct_annotations(jrows)
        assert json_anns[0].variant.haplotype_links == anns[0].variant.haplotype_links
        proj_conn.close()


class TestVcfCliProvenanceAndMultiContigPersistence:
    """VCF CLI provenance (with/without BAM) and two-contig single-reference persistence."""

    def test_vcf_cli_records_bam_provenance_and_preserves_two_contigs_for_one_reference(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        import json

        import pysam
        from typer.testing import CliRunner

        from respro.cli.main import app
        from respro.db.results import (
            compute_file_sha256,
            load_run,
            load_run_from_json,
            load_run_reference_groups,
        )
        from respro.db.schema import open_results_db

        half = len(TINY_REF_SEQ) // 2
        seq_1, seq_2 = TINY_REF_SEQ[:half], TINY_REF_SEQ[half:]
        ref_fa = tmp_path / 'two_contigs.fasta'
        ref_fa.write_text(f'>contig_1\n{seq_1}\n>contig_2\n{seq_2}\n', encoding='utf-8')
        vcf = tmp_path / 'two_contigs.vcf'
        vcf.write_text(
            '##fileformat=VCFv4.2\n'
            '##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n'
            '##INFO=<ID=DP,Number=1,Type=Integer,Description="DP">\n'
            '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
            f'contig_1\t4\t.\t{seq_1[3]}\tG\t100\tPASS\tAF=0.95;DP=500\n'
            f'contig_2\t4\t.\t{seq_2[3]}\tG\t100\tPASS\tAF=0.90;DP=500\n',
            encoding='utf-8',
        )

        # Build a minimal coordinate-sorted BAM covering both contigs.
        bam_path = tmp_path / 'reads.bam'
        header = {
            'HD': {'VN': '1.0', 'SO': 'coordinate'},
            'SQ': [{'SN': 'contig_1', 'LN': len(seq_1)}, {'SN': 'contig_2', 'LN': len(seq_2)}],
        }
        with pysam.AlignmentFile(str(bam_path), 'wb', header=header) as bam:
            for ref_idx, seq in enumerate((seq_1, seq_2)):
                for i in range(15):
                    seg = pysam.AlignedSegment()
                    seg.query_name = f'r_{ref_idx}_{i}'
                    seg.query_sequence = seq
                    seg.flag = 0
                    seg.reference_id = ref_idx
                    seg.reference_start = 0
                    seg.mapping_quality = 60
                    seg.cigar = ((0, len(seq)),)
                    seg.query_qualities = pysam.qualitystring_to_array('I' * len(seq))
                    seg.next_reference_id = -1
                    seg.template_length = 0
                    bam.write(seg)
        pysam.index(str(bam_path))

        rdb = tmp_path / 'results.db'
        out_dir = tmp_path / 'vcf_bam_out'
        res = CliRunner().invoke(app, [
            'vcf', '--project', str(project_db), '--vcf', str(vcf), '--ref-fasta', str(ref_fa),
            '--bam', str(bam_path), '--results-db', str(rdb), '--output', str(out_dir),
            '--export', 'json', '--min-af', '0.01', '--min-depth', '10',
        ])
        assert res.exit_code == 0, res.output

        json_path = list(out_dir.glob('*.results.json'))[0]
        raw_json = json_path.read_text(encoding='utf-8')
        assert str(tmp_path) not in raw_json
        payload = json.loads(raw_json)
        assert set(payload['provenance']['inputs']) == {'vcf', 'ref_fasta', 'bam'}
        assert payload['provenance']['inputs']['bam'] == {
            'filename': bam_path.name,
            'sha256': compute_file_sha256(bam_path),
        }
        assert [(r['reference_name'], r['query_name']) for r in payload['references']] == [
            ('tiny_ref', 'contig_1'),
            ('tiny_ref', 'contig_2'),
        ]

        rconn = open_results_db(rdb)
        db_run, _ = load_run(rconn, 1)
        db_groups = load_run_reference_groups(rconn, 1)
        rconn.close()
        assert json.loads(db_run['provenance_json']) == payload['provenance']
        assert [(g['reference_name'], g['query_name']) for g in db_groups] == [
            ('tiny_ref', 'contig_1'),
            ('tiny_ref', 'contig_2'),
        ]

        # Regenerating from DB and JSON both preserve both query_names cleanly.
        for args, sub in (
            (['--results-db', str(rdb), '--run-id', '1'], 'regen_db'),
            (['--json', str(json_path)], 'regen_json'),
        ):
            rdir = tmp_path / sub
            rr = CliRunner().invoke(app, [
                'regenerate', *args, '--project', str(project_db), '--output', str(rdir), '--export', 'json',
            ])
            assert rr.exit_code == 0, rr.output
            regen_json = list(rdir.glob('*.results.json'))[0]
            regen_run, _, _, _, _ = load_run_from_json(regen_json)
            assert [(r['reference_name'], r['query_name']) for r in regen_run['references']] == [
                ('tiny_ref', 'contig_1'),
                ('tiny_ref', 'contig_2'),
            ]
