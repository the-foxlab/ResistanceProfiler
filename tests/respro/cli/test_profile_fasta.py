"""Tests for FASTA-based profiling: coordinate remapping, consensus profiling, mappy gap penalties, and CLI."""

from __future__ import annotations

import base64
import random
import re
from pathlib import Path

import pytest
from Bio.Seq import Seq
from typer.testing import CliRunner

from respro.cli.main import app
from respro.cli.profile_helpers import load_reference_data as _load_reference_data
from respro.core.alignment import match_query_to_features
from respro.core.annotation import annotate_variants
from respro.core.coordinates import build_query_to_cds_map as _build_query_to_cds_map
from respro.core.fasta_to_vcf import (
    _variants_from_alignment,
    fasta_to_vcf,
)
from respro.core.fasta_to_vcf import make_coding_variant as _make_variant_from_coding_nt
from respro.core.query import resolve_fasta_query
from respro.core.vcf_to_reference.main import map_vcf_to_matches as reconcile_variants_for_matches
from respro.db.cache import load_cached_mappings, sequence_checksum, store_mappings
from respro.db.models import FeatureMatch, FeatureRecord, FeatureSegment, VariantCall
from respro.db.schema import open_project_db
from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ
from tests.helpers.cli import strip_ansi
from tests.helpers.db_factory import build_project_db

runner = CliRunner()
_SIMPLE_CDS = 'ATGAAAGCTTAA'
_REF_A_SEQ = ('ATGAAAGCTTTTGGCCCCAAATTTGGGCCC' * 20)[:600]
_REF_B_SEQ = ('CCCCGGGAAATTTCCCGGGAAATTTCCCGG' * 20)[:600]


# ── Shared fixtures & helpers ─────────────────────────────────────────────────

@pytest.fixture()
def fasta_db(tmp_path: Path) -> Path:
    return build_project_db(
        tmp_path / 'fasta_project.db', name='FASTA Test',
        references=[{'name': TINY_REF_NAME, 'length': len(TINY_REF_SEQ), 'features': [{'name': 'gag', 'protein': 'Gag', 'start': 0, 'end': 87, 'nt_sequence': TINY_REF_SEQ}]}],
        rules=[{'feature': 'gag', 'drug': 'TestDrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'}],
        mark_has_rules=True,
    )


@pytest.fixture()
def fasta_db_multi_reference(tmp_path: Path) -> Path:
    return build_project_db(
        tmp_path / 'fasta_project_multi.db', name='FASTA Test Multi',
        references=[
            {'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': 'Organism A', 'features': [{'name': 'gagA', 'protein': 'GagA', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]},
            {'name': 'refB', 'length': len(_REF_B_SEQ), 'organism': 'Organism B', 'features': [{'name': 'gagB', 'protein': 'GagB', 'start': 0, 'end': len(_REF_B_SEQ), 'nt_sequence': _REF_B_SEQ}]},
        ],
        rules=[
            {'feature': 'gagA', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'},
            {'feature': 'gagB', 'drug': 'testdrug', 'position': 1, 'reference': 'P', 'mutation': 'A', 'phenotype': 'resistant'},
        ],
        mark_has_rules=True,
    )


@pytest.fixture()
def mat_peptide_db(tmp_path: Path) -> Path:
    return build_project_db(
        tmp_path / 'mat_peptide_project.db', name='MatPeptide Test',
        references=[{
            'name': TINY_REF_NAME, 'length': len(TINY_REF_SEQ),
            'features': [
                {'name': 'gag-pol', 'protein': 'GagPol', 'start': 0, 'end': 87, 'nt_sequence': TINY_REF_SEQ, 'feature_type': 'CDS'},
                {'name': 'prot', 'protein': 'Prot', 'start': 0, 'end': 87, 'nt_sequence': TINY_REF_SEQ, 'feature_type': 'mat_peptide', 'parent_feature_name': 'gag-pol'},
            ],
        }],
        rules=[{'feature': 'prot', 'drug': 'TestDrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'}],
        mark_has_rules=True,
    )


@pytest.fixture()
def feature_fwd() -> FeatureRecord:
    return FeatureRecord(1, 1, 'gag', 'Gag', 0, 87, '+', 0, nt_sequence=TINY_REF_SEQ)


@pytest.fixture()
def simple_feature() -> FeatureRecord:
    return FeatureRecord(1, 1, 'gag', 'Gag', 0, 12, '+', 0, nt_sequence=_SIMPLE_CDS, aa_sequence='MKA*')


def _split_feature(*, strand: str) -> FeatureRecord:
    segs = (FeatureSegment(0, 0, 6), FeatureSegment(1, 12, 18)) if strand == '+' else (FeatureSegment(0, 12, 18), FeatureSegment(1, 0, 6))
    return FeatureRecord(99, 1, f'split_{strand}', 'Split', 0, 18, strand, 0, nt_sequence='ATGAAAGGGTCC', segments=segs)


def _long_coding_reference() -> str:
    rng = random.Random(42)
    codons = ('GCT', 'GAT', 'GAA', 'TCC', 'CAG', 'AAC', 'CTG', 'TAC', 'GGA', 'ATC', 'CAA', 'TTG', 'GTC', 'AGC', 'AAG', 'TTC', 'GCG', 'ACC', 'GGT', 'CAT')
    return ''.join(rng.choice(codons) for _ in range(700))


# ── Coordinate mapping & variant remapping ───────────────────────────────────

class TestCoordinateMappingAndRemap:
    @pytest.mark.parametrize(
        'cigar,qstart,qend,strand,qlen,expected_pairs,absent_keys',
        [
            ('30M', 10, 40, '+', 100, [(10, 0), (39, 29)], [9, 40]),
            ('5M3I5M', 0, 13, '+', 20, [(0, 0), (4, 4), (8, 5)], [5, 6, 7]),
            ('5M2D5M', 0, 10, '+', 20, [(0, 0), (4, 4), (5, 7), (9, 11)], []),
            ('10M', 80, 90, '-', 100, [(89, 0), (80, 9)], []),
        ],
    )
    def test_build_query_to_cds_map(
        self, cigar: str, qstart: int, qend: int, strand: str, qlen: int,
        expected_pairs: list[tuple[int, int]], absent_keys: list[int],
    ) -> None:
        q2c = _build_query_to_cds_map(cigar, qstart, qend, strand, qlen)
        for k, v in expected_pairs:
            assert q2c[k] == v
        for k in absent_keys:
            assert k not in q2c

    @pytest.mark.parametrize('strand,c0,c29', [('+', 10, 39), ('-', 39, 10)])
    def test_cds_to_genomic_roundtrip(self, strand: str, c0: int, c29: int) -> None:
        feat = FeatureRecord(1, 1, 'g', '', 10, 40, strand, 0)
        assert (feat.cds_to_genomic_position(0), feat.cds_to_genomic_position(29)) == (c0, c29)
        assert all(feat.genomic_to_cds_position(feat.cds_to_genomic_position(c)) == c for c in range(30))

    @pytest.mark.parametrize(
        'strand,pairs',
        [
            ('+', [(0, 0), (5, 5), (12, 6), (17, 11)]),
            ('-', [(17, 0), (12, 5), (5, 6), (0, 11)]),
        ],
    )
    def test_split_feature_roundtrip_and_projection(self, strand: str, pairs: list[tuple[int, int]]) -> None:
        feat = _split_feature(strand=strand)
        assert feat.contains(0) and not feat.contains(6) and feat.genomic_to_cds_position(6) is None
        for g, c in pairs:
            assert feat.genomic_to_cds_position(g) == c and feat.cds_to_genomic_position(c) == g
        if strand == '+':
            assert _make_variant_from_coding_nt(feat, 7, 'G', 'A').pos == 13

    def test_remap_variants_positions_metadata_warnings_and_reverse_codon(self, feature_fwd: FeatureRecord) -> None:
        flanked = 'NNNNN' + TINY_REF_SEQ + 'NNNNN'
        matches = match_query_to_features(flanked, [feature_fwd])

        # Exact remap + outside CDS exclusion + warning
        remapped, warns = reconcile_variants_for_matches(
            [VariantCall('c', 2, 'N', 'A', 0.5, 50), VariantCall('c', 8, 'A', 'G', 0.42, 999)],
            matches, flanked,
        )
        assert len(remapped) == 1 and len(warns) == 1
        assert (remapped[0].pos, remapped[0].ref, remapped[0].alt, remapped[0].depth) == (3, 'A', 'G', 999)
        assert remapped[0].allele_freq == pytest.approx(0.42)
        assert remapped[0].query_ref_codon == 'AAA'

        # REF base mismatch produces warning
        m_exact = match_query_to_features(TINY_REF_SEQ, [feature_fwd])
        rem_bad, w_bad = reconcile_variants_for_matches([VariantCall('u', 0, 'T', 'G', 0.5, 50)], m_exact, TINY_REF_SEQ)
        assert rem_bad == [] and len(w_bad) == 1 and 'VCF REF' in w_bad[0]

        # Reverse-strand query_ref_codon in CDS orientation
        f_rev = FeatureRecord(1, 1, 'rev', 'Rev', 0, 6, '-', 0, nt_sequence='ATGAAA')
        rem_rev, _ = reconcile_variants_for_matches(
            [VariantCall('c', 5, 'T', 'C', 0.8, 20)],
            [FeatureMatch(f_rev, 1.0, 1.0, 1.0, 0, 6, '-', '6M')],
            'TTTCAT',
        )
        assert len(rem_rev) == 1 and rem_rev[0].query_ref_codon == 'ATG'


# ── Query resolution, cache regression & report_features ─────────────────────

class TestResolveFastaAndCaching:
    def test_resolve_caches_trims_trailing_ns_and_validates_fasta(self, fasta_db: Path, tmp_path: Path) -> None:
        conn = open_project_db(fasta_db)
        try:
            fa = tmp_path / 'query.fasta'
            fa.write_text(f'>user_ref\n{TINY_REF_SEQ}NNNNNN\n')
            name, seq, m1 = resolve_fasta_query(conn, fa)
            assert name == 'user_ref' and seq == TINY_REF_SEQ and m1[0].feature.name == 'gag'
            _, _, m2 = resolve_fasta_query(conn, fa)  # cache hit
            assert len(m2) == len(m1)

            for fname, text, err in (
                ('empty.fasta', '', 'No sequences'),
                ('multi.fasta', f'>r1\n{TINY_REF_SEQ}\n>r2\n{TINY_REF_SEQ}\n', 'single-record'),
            ):
                p = tmp_path / fname
                p.write_text(text)
                with pytest.raises(ValueError, match=err):
                    resolve_fasta_query(conn, p)
        finally:
            conn.close()

    def test_cached_minus_strand_partial_coverage_matches_uncached(self, tmp_path: Path) -> None:
        feature_nt = 'ATGCAAGTCGGAAACTAA'
        db = build_project_db(
            tmp_path / 'minus_cache.db', name='Minus Cache',
            references=[{'name': 'ref1', 'length': 18, 'features': [{'name': 'minus_feature', 'protein': 'Minus', 'start': 0, 'end': 18, 'strand': '-', 'codon_start': 1, 'nt_sequence': feature_nt, 'has_rules': 1}]}],
        )
        feat = FeatureRecord(1, 1, 'minus_feature', 'Minus', 0, 18, '-', 1, nt_sequence=feature_nt)
        query_seq = str(Seq('NNNNN' + feature_nt[6:]).reverse_complement())
        match = FeatureMatch(feat, 1.0, 12 / 18, 1.0, 0, len(query_seq), '-', '5I12M', cds_start=6)
        uncached_v, uncached_g = fasta_to_vcf(query_seq, [match])
        assert not any(len(v.alt) > len(v.ref) for v in uncached_v)

        conn = open_project_db(db)
        try:
            csum = sequence_checksum(query_seq)
            store_mappings(conn, csum, [match])
            loaded = load_cached_mappings(conn, csum)
        finally:
            conn.close()
        assert loaded is not None and loaded[0].cds_start == 6
        cached_v, cached_g = fasta_to_vcf(query_seq, loaded)
        assert sorted((v.pos, v.ref, v.alt) for v in cached_v) == sorted((v.pos, v.ref, v.alt) for v in uncached_v)
        assert [(g.feature_name, g.codon_start, g.codon_end) for g in cached_g] == [(g.feature_name, g.codon_start, g.codon_end) for g in uncached_g]

    def test_load_reference_data_returns_report_features(self, mat_peptide_db: Path, fasta_db: Path) -> None:
        c1 = open_project_db(mat_peptide_db)
        feats1, *_, rfeats1 = _load_reference_data(c1, 1)
        c1.close()
        assert [f.name for f in feats1] == ['prot'] and [f.name for f in rfeats1] == ['gag-pol', 'prot']

        c2 = open_project_db(fasta_db)
        _, *_, rfeats2 = _load_reference_data(c2, 1)
        c2.close()
        assert [f.name for f in rfeats2] == ['gag']


# ── FASTA-to-VCF alignment extraction & mappy gap penalty ────────────────────

class TestFastaToVcfAndMappyIndels:
    def test_indels_iupac_ambiguity_and_n_codon_gaps(self, simple_feature: FeatureRecord) -> None:
        # 3-nt deletion compaction
        v, g = _variants_from_alignment('ATGAAAGCTTAA', 'ATG---GCTTAA', simple_feature, 0, 12)
        dels = [x for x in v if len(x.ref) > len(x.alt)]
        assert g == [] and len(dels) == 1 and (dels[0].ref, dels[0].alt) == ('GAAA', 'G')

        # 2-way IUPAC splits AF over all options including ref
        v, g = _variants_from_alignment('ATGAAAGCTTAA', 'ATGRAAGCTTAA', simple_feature, 0, 12)
        assert g == [] and len(v) == 1 and (v[0].ref, v[0].alt, v[0].query_ref_codon) == ('A', 'G', 'RAA')
        assert v[0].allele_freq == pytest.approx(0.5)

        # Full NNN codon -> coverage gap
        v, g = _variants_from_alignment('ATGAAAGCTTAA', 'ATGNNNGCTTAA', simple_feature, 0, 12)
        assert v == [] and len(g) == 1 and (g[0].feature_name, g[0].codon_start, g[0].codon_end) == ('gag', 1, 1)

        # Partial AAN codon -> 3 IUPAC SNPs at 1/4 each
        v, g = _variants_from_alignment('ATGAAAGCTTAA', 'ATGAANGCTTAA', simple_feature, 0, 12)
        assert g == [] and {x.alt for x in v} == {'C', 'G', 'T'} and all(x.allele_freq == pytest.approx(0.25) and x.query_ref_codon == 'AAN' for x in v)

        # Reference-anchored insertion & deletion even with anchor SNP
        v_ins, _ = _variants_from_alignment('ATGA-AAGCTTAA', 'ATGGTAAGCTTAA', simple_feature, 0, 12)
        ins = [x for x in v_ins if len(x.alt) > len(x.ref)]
        assert len(ins) == 1 and (ins[0].pos, ins[0].ref, ins[0].alt) == (3, 'A', 'AT')

        v_del, _ = _variants_from_alignment('ATGAAAGCTTAA', 'ATGG--GCTTAA', simple_feature, 0, 12)
        dels2 = [x for x in v_del if len(x.ref) > len(x.alt)]
        assert len(dels2) == 1 and (dels2[0].pos, dels2[0].ref, dels2[0].alt) == (3, 'AAA', 'A')

    def test_minus_strand_indels_and_internal_frame_snps(self) -> None:
        f_ins = FeatureRecord(1, 1, 'rev', 'Rev', 0, 6, '-', 0, nt_sequence='CTCATC')
        v1, g1 = _variants_from_alignment('CTC------ATC', 'CTCCCCAAAATC', f_ins, 0, 6)
        assert g1 == [] and len(v1) == 1 and (v1[0].pos, v1[0].ref, v1[0].alt) == (2, 'T', 'TTTTGGG')

        f_del = FeatureRecord(1, 1, 'rev', 'Rev', 0, 8, '-', 0, nt_sequence='CTCAAATC')
        v2, g2 = _variants_from_alignment('CTCAAATC', 'CTC---TC', f_del, 0, 8)
        assert g2 == [] and len(v2) == 1 and (v2[0].pos, v2[0].ref, v2[0].alt) == (1, 'ATTT', 'A')

        # Minus-strand SNP assessed in internal coding direction
        f_snp = FeatureRecord(1, 1, 'minus', 'Test', 0, 18, '-', 0, nt_sequence='ATGCAAGTCGGAAACTAA')
        v3, _ = _variants_from_alignment('ATGCAAGTCGGAAACTAA', 'ATGAAGGTCGGAAACTAA', f_snp, 0, 18)
        anns = annotate_variants(v3, [f_snp], is_fasta_mode=True)
        assert any((a.codon_pos, a.ref_aa, a.alt_aa) == (1, 'Q', 'K') for a in anns)

    @pytest.mark.parametrize('strand', ['+', '-'])
    @pytest.mark.parametrize(
        'edit_fn,expected_consequence',
        [
            (lambda s: s[:901] + s[902:], 'frameshift'),
            (lambda s: s[:900] + s[903:], 'deletion'),
            (lambda s: s[:900] + 'GCC' + s[900:], 'insertion'),
        ],
    )
    def test_mappy_preserves_real_indels_both_strands(self, strand: str, edit_fn, expected_consequence: str) -> None:
        ref = _long_coding_reference()
        coding_query = edit_fn(ref)
        query = coding_query if strand == '+' else str(Seq(coding_query).reverse_complement())
        feat = FeatureRecord(1, 1, 'f', 'F', 0, len(ref), strand, 0, nt_sequence=ref)
        matches = match_query_to_features(query, [feat])
        assert len(matches) == 1 and matches[0].strand == strand
        variants, gaps = fasta_to_vcf(query, [matches[0]])
        assert gaps == []
        anns = annotate_variants(variants, [feat], is_fasta_mode=True)
        assert len(anns) == 1 and anns[0].consequence == expected_consequence

    def test_mappy_gap_penalty_on_divergent_sequences(self) -> None:
        ref = _long_coding_reference()
        feat = FeatureRecord(1, 1, 'fwd', 'Fwd', 0, len(ref), '+', 0, nt_sequence=ref)

        def _mutated_chars() -> list[str]:
            rng = random.Random(99)
            chars = list(ref)
            for i in range(len(chars)):
                if rng.random() < 0.15:
                    chars[i] = rng.choice([b for b in 'ACGT' if b != chars[i]])
            return chars

        # SNP-only ~85% identity -> 0 spurious frameshifts
        q_snp = ''.join(_mutated_chars())
        m0 = match_query_to_features(q_snp, [feat])
        assert len(m0) == 1 and m0[0].identity > 0.80
        v0, _ = fasta_to_vcf(q_snp, m0)
        assert not [a for a in annotate_variants(v0, [feat], is_fasta_mode=True) if a.consequence == 'frameshift']

        # Real 1-nt frameshift and real 3-nt codon deletion still detected
        ep = 3 * len(ref) // 4
        cp = ep - (ep % 3)
        for query, want in (
            (''.join(_mutated_chars()[:ep] + _mutated_chars()[ep + 1:]), 'frameshift'),
            (''.join(_mutated_chars()[:cp] + _mutated_chars()[cp + 3:]), 'deletion'),
        ):
            ms = match_query_to_features(query, [feat])
            assert len(ms) == 1
            vs, _ = fasta_to_vcf(query, ms)
            assert any(a.consequence == want for a in annotate_variants(vs, [feat], is_fasta_mode=True))


# ── End-to-end CLI tests (`vcf --ref-fasta`, `fasta`, `--example`, `--config`) ──

class TestFastaAndRefFastaCli:
    def test_vcf_ref_fasta_required_hit_exclusion_html_and_multi_ref_metadata(
        self, fasta_db: Path, fasta_db_multi_reference: Path, tmp_path: Path,
    ) -> None:
        # Missing --ref-fasta fails
        vcf = tmp_path / 's.vcf'
        vcf.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nuser_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n')
        r_miss = runner.invoke(app, ['vcf', '--project', str(fasta_db), '--vcf', str(vcf), '--output', str(tmp_path / 'o0')])
        assert r_miss.exit_code != 0 and 'Missing option' in strip_ansi(r_miss.output) and '--ref-fasta' in strip_ansi(r_miss.output)

        # Flanked FASTA remap detects K2E hit and excludes non-CDS variant
        fa_flanked = tmp_path / 'flanked.fasta'
        fa_flanked.write_text(f'>user_ref\nNNNNN{TINY_REF_SEQ}NNNNN\n')
        vcf_hit = tmp_path / 'hit.vcf'
        vcf_hit.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nuser_ref\t9\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n')
        out_hit = tmp_path / 'out_hit'
        r_hit = runner.invoke(app, ['vcf', '--project', str(fasta_db), '--vcf', str(vcf_hit), '--ref-fasta', str(fa_flanked), '--output', str(out_hit), '--min-af', '0.01', '--min-depth', '0'])
        assert r_hit.exit_code == 0 and '1 total database hits' in r_hit.output
        html_hit = (out_hit / 'hit.report.html').read_text()
        assert TINY_REF_NAME in html_hit and 'gag' in html_hit

        vcf_out = tmp_path / 'out.vcf'
        vcf_out.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nuser_ref\t2\t.\tN\tA\t50\tPASS\tAF=0.5;DP=100\n')
        r_out = runner.invoke(app, ['vcf', '--project', str(fasta_db), '--vcf', str(vcf_out), '--ref-fasta', str(fa_flanked), '--output', str(tmp_path / 'out_noncds'), '--min-af', '0.01', '--min-depth', '0'])
        assert r_out.exit_code == 0 and '0 total database hits' in r_out.output

        # Multi-ref DB uses matched reference metadata
        fa_b = tmp_path / 'ref_b.fasta'
        fa_b.write_text(f'>user_ref_b\n{_REF_B_SEQ}\n')
        vcf_b = tmp_path / 'b.vcf'
        vcf_b.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nuser_ref_b\t4\t.\tC\tG\t100\tPASS\tAF=0.95;DP=500\n')
        out_b = tmp_path / 'out_b'
        r_b = runner.invoke(app, ['vcf', '--project', str(fasta_db_multi_reference), '--vcf', str(vcf_b), '--ref-fasta', str(fa_b), '--output', str(out_b), '--min-af', '0.01', '--min-depth', '0'])
        assert r_b.exit_code == 0
        html_b = (out_b / 'b.report.html').read_text()
        assert 'refB' in html_b and 'Organism B' in html_b

    def test_fasta_consensus_hits_exports_mat_peptide_example_and_config(
        self, fasta_db: Path, mat_peptide_db: Path, tmp_path: Path,
    ) -> None:
        mutant = 'ATG' + 'GAA' + TINY_REF_SEQ[6:]
        fa_mut = tmp_path / 'mut.fasta'
        fa_mut.write_text(f'>mut\n{mutant}\n')
        fa_wt = tmp_path / 'wt.fasta'
        fa_wt.write_text(f'>wt\n{TINY_REF_SEQ}\n')

        # Mutant hit + WT no hit + multi-export (html/json/pdf)
        r_mut = runner.invoke(app, ['fasta', '--project', str(fasta_db), '--fasta', str(fa_mut), '--output', str(tmp_path / 'o_mut')])
        assert r_mut.exit_code == 0 and '1 total database hits' in r_mut.output

        out_wt = tmp_path / 'o_wt'
        r_wt = runner.invoke(app, ['fasta', '--project', str(fasta_db), '--fasta', str(fa_wt), '--output', str(out_wt), '--export', 'json', '--export', 'pdf'])
        assert r_wt.exit_code == 0 and '0 total database hits' in r_wt.output
        assert (out_wt / 'wt.report.html').exists() and (out_wt / 'wt.results.json').exists() and (out_wt / 'wt.report.pdf').exists()

        # Mat_peptide parent CDS rendered in genome overview SVG
        out_mp = tmp_path / 'o_mp'
        r_mp = runner.invoke(app, ['fasta', '--project', str(mat_peptide_db), '--fasta', str(fa_mut), '--output', str(out_mp)])
        assert r_mp.exit_code == 0
        m = re.search(r'data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)', (out_mp / 'mut.report.html').read_text())
        assert m is not None and 'gag-pol' in base64.b64decode(m.group(1)).decode('utf-8')

        # --example errors when absent, then works and rejects conflicting/missing flags when present
        r_no_ex = runner.invoke(app, ['fasta', '--project', str(fasta_db), '--example', '--output', str(tmp_path / 'o_noex')])
        assert r_no_ex.exit_code != 0 and 'example' in strip_ansi(r_no_ex.output).lower()

        conn = open_project_db(fasta_db)
        conn.execute('UPDATE project SET example_fasta = ? WHERE id = 1', (f'>stored_example\n{mutant}\n',))
        conn.commit()
        conn.close()
        r_ex = runner.invoke(app, ['fasta', '--project', str(fasta_db), '--example', '--output', str(tmp_path / 'o_ex')])
        assert r_ex.exit_code == 0 and '1 total database hits' in r_ex.output
        assert runner.invoke(app, ['fasta', '--project', str(fasta_db), '--fasta', str(fa_wt), '--example', '--output', str(tmp_path / 'o_both')]).exit_code != 0
        assert runner.invoke(app, ['fasta', '--project', str(fasta_db), '--output', str(tmp_path / 'o_none')]).exit_code != 0

        # --config help, invalid key, valid key, and visible report AF-bin change
        assert '--config' in strip_ansi(runner.invoke(app, ['fasta', '--help']).output)
        bad_cfg = tmp_path / 'bad.toml'
        bad_cfg.write_text('[codon]\nbar = 1\n', encoding='utf-8')
        r_bad = runner.invoke(app, ['fasta', '--project', str(fasta_db), '--fasta', str(fa_wt), '--output', str(tmp_path / 'o_bad'), '--config', str(bad_cfg)])
        assert r_bad.exit_code == 1 and 'bar' in r_bad.output and 'Traceback' not in r_bad.output

        good_cfg = tmp_path / 'good.toml'
        good_cfg.write_text('[codon]\nmin_read_mapping_quality = 30\n[af_bins_fasta]\nhigh = [0.8, 1.0]\nintermediate = [0.35, 0.8]\nlow = [0.01, 0.34]\n', encoding='utf-8')
        out_cfg = tmp_path / 'o_cfg'
        r_cfg = runner.invoke(app, ['fasta', '--project', str(fasta_db), '--fasta', str(fa_mut), '--output', str(out_cfg), '--config', str(good_cfg)])
        assert r_cfg.exit_code == 0
        html_cfg = next(out_cfg.glob('*.html')).read_text()
        assert '&ge;80&nbsp;%' in html_cfg and '&ge;75&nbsp;%' not in html_cfg
