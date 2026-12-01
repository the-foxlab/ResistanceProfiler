"""Tests for multi-chrom VCF + multi-record reference FASTA profiling, reporting, and regenerate."""

from __future__ import annotations

import base64
import dataclasses
import json
import random
import re
from pathlib import Path

import click
import matplotlib.pyplot as plt
import pysam
import pytest
from Bio.Seq import Seq
from typer.testing import CliRunner

from respro.cli.main import app
from respro.cli.profile_helpers import assemble_multi_reference_result
from respro.core.query import QueryRecord, resolve_fasta_query_multi
from respro.core.vcf_coverage import (
    compute_coverage_gaps_from_bam,
    compute_coverage_gaps_from_bam_multi,
)
from respro.core.vcf_to_reference.main import map_vcf_to_references as reconcile_variants
from respro.db.models import ProfilingResult, ReferenceGroup, VariantCall
from respro.db.results import load_run, save_run
from respro.db.schema import init_results_db, open_project_db
from respro.report.plots import _build_lollipop_figure
from tests.helpers.db_factory import build_project_db

runner = CliRunner()

_REF_A_SEQ = ('ATGAAAGCTTTTGGCCCCAAATTTGGGCCC' * 20)[:600]  # codon 1 = K (AAA)
_REF_B_SEQ = ('ATGCCCCGGGAAATTTCCCGGGAAATTTGG' * 20)[:600]  # codon 1 = P (CCC)
_COLLIDE_B_SEQ = ('ATGAAACCCGGGAAATTTCCCGGGAAATTT' * 20)[:600]  # codon 1 = K (AAA), distinct elsewhere
_EXTRA_SEQ = ('ATGTGTGTGTGTGTGTGTGTGTGTGTGTGT' * 20)[:600]

_VCF_HDR = (
    '##fileformat=VCFv4.2\n'
    '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">\n'
    '##INFO=<ID=DP,Number=1,Type=Integer,Description="Read Depth">\n'
    '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
)
_MULTI_CHROM_VCF = _VCF_HDR + 'chrom_a\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\nchrom_b\t4\t.\tC\tG\t100\tPASS\tAF=0.95;DP=500\n'
_SINGLE_CHROM_VCF = _VCF_HDR + 'chrom_a\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n'
_COLLIDE_VCF = _VCF_HDR + 'chrom_a\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\nchrom_b\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n'


# ── Shared DB builders & helpers ──────────────────────────────────────────────

def _make_multi_ref_db(db_path: Path, *, ref_b_has_rules: bool = True) -> Path:
    rules = [{'feature': 'gagA', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'}]
    if ref_b_has_rules:
        rules.append({'feature': 'gagB', 'drug': 'testdrug', 'position': 1, 'reference': 'P', 'mutation': 'A', 'phenotype': 'resistant'})
    return build_project_db(
        db_path, name='Multi Test', schema_version=1,
        references=[
            {'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': 'Organism A', 'features': [{'name': 'gagA', 'protein': 'GagA', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]},
            {'name': 'refB', 'length': len(_REF_B_SEQ), 'organism': 'Organism B', 'features': [{'name': 'gagB', 'protein': 'GagB', 'start': 0, 'end': len(_REF_B_SEQ), 'nt_sequence': _REF_B_SEQ}]},
        ],
        rules=rules, mark_has_rules=True,
    )


def _make_colliding_db(
    db_path: Path, *, organism_a: str, organism_b: str, shared_feature_name: str = 'pol',
    ref_b_has_rules: bool = True, drug_a: str = 'testdrug', drug_b: str = 'testdrug', mut_b: str = 'E',
) -> Path:
    rules = [{'feature': ('refA', shared_feature_name), 'drug': drug_a, 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'}]
    if ref_b_has_rules:
        rules.append({'feature': ('refB', shared_feature_name), 'drug': drug_b, 'position': 1, 'reference': 'K', 'mutation': mut_b, 'phenotype': 'resistant'})
    return build_project_db(
        db_path, name='Collide', schema_version=1,
        references=[
            {'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': organism_a, 'features': [{'name': shared_feature_name, 'protein': 'Pol', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]},
            {'name': 'refB', 'length': len(_COLLIDE_B_SEQ), 'organism': organism_b, 'features': [{'name': shared_feature_name, 'protein': 'Pol', 'start': 0, 'end': len(_COLLIDE_B_SEQ), 'nt_sequence': _COLLIDE_B_SEQ}]},
        ],
        rules=rules, mark_has_rules=True,
    )


@pytest.fixture()
def multi_ref_db(tmp_path: Path) -> Path:
    return _make_multi_ref_db(tmp_path / 'multi_ref.db')


@pytest.fixture()
def multi_ref_db_orphan_b(tmp_path: Path) -> Path:
    return _make_multi_ref_db(tmp_path / 'multi_ref_orphan.db', ref_b_has_rules=False)


@pytest.fixture()
def single_ref_db(tmp_path: Path) -> Path:
    return build_project_db(
        tmp_path / 'single_ref.db', name='Single Test', schema_version=1,
        references=[{'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': 'Organism A', 'features': [{'name': 'gagA', 'protein': 'GagA', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]}],
        rules=[{'feature': 'gagA', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'}],
        mark_has_rules=True,
    )


@pytest.fixture()
def mat_peptide_multi_ref_db(tmp_path: Path) -> Path:
    return build_project_db(
        tmp_path / 'mat_peptide_multi.db', name='MatPeptide Multi Test', schema_version=1,
        references=[
            {
                'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': 'Organism A',
                'features': [
                    {'name': 'gagA-pol', 'protein': 'GagPolA', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ, 'feature_type': 'CDS'},
                    {'name': 'protA', 'protein': 'ProtA', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ, 'feature_type': 'mat_peptide', 'parent_feature_name': 'gagA-pol'},
                ],
            },
            {
                'name': 'refB', 'length': len(_REF_B_SEQ), 'organism': 'Organism B',
                'features': [
                    {'name': 'gagB-pol', 'protein': 'GagPolB', 'start': 0, 'end': len(_REF_B_SEQ), 'nt_sequence': _REF_B_SEQ, 'feature_type': 'CDS'},
                    {'name': 'protB', 'protein': 'ProtB', 'start': 0, 'end': len(_REF_B_SEQ), 'nt_sequence': _REF_B_SEQ, 'feature_type': 'mat_peptide', 'parent_feature_name': 'gagB-pol'},
                ],
            },
        ],
        rules=[
            {'feature': 'protA', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'},
            {'feature': 'protB', 'drug': 'testdrug', 'position': 1, 'reference': 'P', 'mutation': 'A', 'phenotype': 'resistant'},
        ],
        mark_has_rules=True,
    )


def _query_records(db_path: Path, fasta_text: str, tmp_path: Path, *, use_cache: bool = False) -> list[QueryRecord]:
    fa = tmp_path / 'q.fasta'
    fa.write_text(fasta_text)
    conn = open_project_db(db_path)
    try:
        return resolve_fasta_query_multi(conn, fa, use_cache=use_cache)
    finally:
        conn.close()


def _assemble(db_path: Path, fasta_text: str, tmp_path: Path, variants: list[VariantCall] | None = None) -> ProfilingResult:
    fa = tmp_path / 'refs.fasta'
    fa.write_text(fasta_text)
    conn = open_project_db(db_path)
    try:
        records = resolve_fasta_query_multi(conn, fa)
        v_in = variants if variants is not None else [
            VariantCall(chrom=rec.query_name, pos=3, ref=rec.query_sequence[3], alt='G', allele_freq=0.95, depth=500)
            for rec in records
        ]
        remapped, _, _ = reconcile_variants(v_in, records)
        return assemble_multi_reference_result(
            project_conn=conn, query_records=records, remapped_variants=remapped, coverage_gaps=[],
            project_name='Multi Test', sample='samp', vcf_name='in.vcf', total_variants=len(remapped),
        )
    finally:
        conn.close()


def _invoke_multi_vcf(db_path: Path, fasta_text: str, vcf_text: str, tmp_path: Path, *extra: str, out_name: str = 'out'):
    fa = tmp_path / f'{out_name}.fasta'
    fa.write_text(fasta_text)
    vcf = tmp_path / f'{out_name}.vcf'
    vcf.write_text(vcf_text)
    out_dir = tmp_path / out_name
    res = runner.invoke(app, [
        'vcf', '--project', str(db_path), '--vcf', str(vcf), '--ref-fasta', str(fa),
        '--output', str(out_dir), '--min-af', '0.01', '--min-depth', '0', '--no-cache', *extra,
    ])
    return res, out_dir


def _overview_count(result: ProfilingResult) -> int:
    all_features = [f for rg in result.references for f in rg.features]
    fig = _build_lollipop_figure(result, all_features)
    assert fig is not None
    try:
        return sum(1 for ax in fig.axes if ax.get_xlabel() == 'Genomic position')
    finally:
        plt.close(fig)


# ── Query resolution, reconciliation, dedupe & data structures ───────────────

class TestMultiQueryAndReconciliation:
    def test_resolve_single_targeted_two_ref_orphan_and_errors(
        self, single_ref_db: Path, multi_ref_db: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Single record
        r1 = _query_records(single_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n', tmp_path)
        assert len(r1) == 1 and r1[0].query_name == 'chrom_a' and r1[0].feature_matches[0].feature.name == 'gagA'

        # Targeted: two halves -> same internal reference
        half = len(_REF_A_SEQ) // 2
        r_targ = _query_records(single_ref_db, f'>a1\n{_REF_A_SEQ[:half]}\n>a2\n{_REF_A_SEQ[half:]}\n', tmp_path)
        assert len(r_targ) == 2 and {m.feature.reference_id for r in r_targ for m in r.feature_matches} == {1}

        # Segmented: two different references + per-record cache round-trip
        fa = tmp_path / 'cache.fasta'
        fa.write_text(f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n')
        conn = open_project_db(multi_ref_db)
        try:
            rec_a = resolve_fasta_query_multi(conn, fa, use_cache=True)
            assert conn.execute('SELECT COUNT(*) FROM query_reference').fetchone()[0] == 2
            rec_b = resolve_fasta_query_multi(conn, fa, use_cache=True)
        finally:
            conn.close()
        assert {frozenset(m.feature.reference_id for m in r.feature_matches) for r in rec_a} == {frozenset({1}), frozenset({2})}
        assert sorted(m.feature.name for r in rec_a for m in r.feature_matches) == sorted(m.feature.name for r in rec_b for m in r.feature_matches)

        # Unaligned record dropped with warning; all-unaligned & empty raise
        unrelated = 'GATTACA' * 100
        with caplog.at_level('WARNING', logger='respro'):
            r_drop = _query_records(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_orphan\n{unrelated}\n', tmp_path)
        assert [r.query_name for r in r_drop] == ['chrom_a'] and any('chrom_orphan' in rec.message for rec in caplog.records)

        for bad_fa, match in ((f'>x\n{unrelated}\n>y\n{unrelated}\n', 'No FASTA record aligned'), ('', 'No sequences')):
            with pytest.raises(ValueError, match=match):
                _query_records(multi_ref_db, bad_fa, tmp_path)

    def test_reconcile_two_chroms_unmatched_baseline_ref_mismatch_and_narrowing(
        self, multi_ref_db: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        recs_both = _query_records(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', tmp_path)
        rem, warns, dropped = reconcile_variants([
            VariantCall('chrom_a', 3, 'A', 'G', 0.95, 500),
            VariantCall('chrom_b', 3, 'C', 'A', 0.95, 500),
        ], recs_both)
        assert {v.chrom for v in rem} == {'chrom_a', 'chrom_b'} and warns == [] and dropped == []

        # Partial unmatched CHROM warned+dropped; all unmatched raises; REF mismatch warns
        recs_a = _query_records(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n', tmp_path)
        with caplog.at_level('WARNING', logger='respro'):
            rem1, _, dropped1 = reconcile_variants([
                VariantCall('chrom_a', 3, 'A', 'G', 0.95, 500),
                VariantCall('chrom_orphan', 3, 'A', 'G', 0.95, 500),
            ], recs_a)
        assert len(rem1) == 1 and dropped1 == ['chrom_orphan'] and any('chrom_orphan' in r.message for r in caplog.records)
        with pytest.raises(ValueError, match='No VCF CHROM matches'):
            reconcile_variants([VariantCall('x', 3, 'A', 'G', 0.95, 500)], recs_a)
        rem_bad, w_bad, d_bad = reconcile_variants([VariantCall('chrom_a', 3, 'T', 'G', 0.95, 500)], recs_a)
        assert rem_bad == [] and d_bad == [] and len(w_bad) >= 1

        # Zero retained calls still emits reference-derived baseline
        supplied = _REF_A_SEQ[:10] + ('A' if _REF_A_SEQ[10] != 'A' else 'C') + _REF_A_SEQ[11:]
        rem_base, w_base, d_base = reconcile_variants([], _query_records(multi_ref_db, f'>chrom_a\n{supplied}\n', tmp_path))
        assert d_base == [] and w_base == [] and rem_base and all(v.source == 'reference_derived' for v in rem_base)

        # Query matching identical CDS on two references narrows to best reference
        shared_db = build_project_db(
            tmp_path / 'shared.db', name='Shared', schema_version=1,
            references=[
                {'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': 'OrgA', 'features': [{'name': 'polA', 'protein': 'PolA', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]},
                {'name': 'refB', 'length': len(_REF_A_SEQ), 'organism': 'OrgB', 'features': [{'name': 'polB', 'protein': 'PolB', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]},
            ],
            rules=[
                {'feature': 'polA', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'},
                {'feature': 'polB', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'},
            ],
            mark_has_rules=True,
        )
        s_recs = _query_records(shared_db, f'>chrom_a\n{_REF_A_SEQ}\n', tmp_path)
        assert {m.feature.reference_id for m in s_recs[0].feature_matches} == {1, 2}
        rem_narrow, _, _ = reconcile_variants([VariantCall('chrom_a', 3, 'A', 'G', 0.95, 500)], s_recs)
        assert len(rem_narrow) == 1

    def test_overlapping_same_reference_matches_dedupe_to_best_match_codon(self, tmp_path: Path) -> None:
        rng = random.Random(20260901)
        genomic = ''.join(rng.choices('ACGT', k=1000))
        db = build_project_db(
            tmp_path / 'two_match.db', name='TwoMatch', schema_version=1,
            references=[{
                'name': 'refX', 'length': 1000, 'organism': 'OrgX',
                'features': [
                    {'name': 'revFeat', 'protein': 'RevF', 'start': 0, 'end': 600, 'strand': '-', 'nt_sequence': str(Seq(genomic[0:600]).reverse_complement())},
                    {'name': 'fwdFeat', 'protein': 'FwdF', 'start': 400, 'end': 1000, 'strand': '+', 'nt_sequence': genomic[400:1000]},
                ],
            }],
            rules=[
                {'feature': 'revFeat', 'drug': 'testdrug', 'position': 0, 'reference': 'M', 'mutation': 'T', 'phenotype': 'resistant'},
                {'feature': 'fwdFeat', 'drug': 'testdrug', 'position': 0, 'reference': 'M', 'mutation': 'T', 'phenotype': 'resistant'},
            ],
            mark_has_rules=True,
        )
        query = str(Seq(genomic).reverse_complement())
        recs = _query_records(db, f'>chrom_x\n{query}\n', tmp_path)
        assert {m.feature.name for m in recs[0].feature_matches} == {'revFeat', 'fwdFeat'}
        best = min(recs[0].feature_matches, key=lambda m: (-m.identity, -m.cds_coverage, -m.query_coverage, m.feature.name))

        remapped, warns, dropped = reconcile_variants([VariantCall('chrom_x', 499, query[499], 'A', 0.95, 500)], recs)
        assert dropped == [] and len(remapped) == 1
        assert any('duplicate' in w.lower() for w in warns)
        assert remapped[0].query_ref_codon and remapped[0].query_codon_feature_id == best.feature.id

    def test_reference_group_and_profiling_result_structure(self) -> None:
        rg_a = ReferenceGroup('refA', 1, 'Org', 600, 'chrom_a', _REF_A_SEQ, [object()], [], [], [], set())
        rg_b = ReferenceGroup('refB', 2, 'Org', 600, 'chrom_b', 'CCCC', [object()], [], [], [], set())
        with pytest.raises(Exception):
            rg_a.reference_name = 'mutated'  # type: ignore[misc]

        fields = {f.name for f in dataclasses.fields(ProfilingResult)}
        assert 'references' in fields and {'reference_name', 'reference_length_nt', 'query_sequence', 'feature_matches'}.isdisjoint(fields)

        empty = ProfilingResult()
        assert (empty.reference_name, empty.reference_length_nt, empty.query_sequence, empty.feature_matches) == ('', 0, '', [])

        res = ProfilingResult(references=[rg_a, rg_b])
        assert [rg.reference_name for rg in res.references] == ['refA', 'refB']
        assert res.reference_name == 'refA' and res.reference_length_nt == 600 and res.query_sequence == _REF_A_SEQ
        assert res.references[0].feature_matches != res.references[1].feature_matches


# ── Assembly, cross-species collision gate & lollipop overview counts ────────

class TestAssemblyAndCollisionGate:
    def test_assembly_two_ref_orphan_no_rules_targeted_and_same_species_colliding(
        self, multi_ref_db: Path, multi_ref_db_orphan_b: Path, single_ref_db: Path, tmp_path: Path, caplog,
    ) -> None:
        # Two-ref assembly + 2 genome overviews
        res2 = _assemble(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', tmp_path)
        assert [rg.reference_name for rg in res2.references] == ['refA', 'refB']
        assert len([a for a in res2.annotations if a.feature_name == 'gagA' and a.is_resistance_hit]) == 1
        assert len([a for a in res2.annotations if a.feature_name == 'gagB' and a.is_resistance_hit]) == 1
        assert _overview_count(res2) == 2

        # Orphan refB dropped with warning
        with caplog.at_level('WARNING', logger='respro'):
            res_orph = _assemble(multi_ref_db_orphan_b, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', tmp_path)
        assert [rg.reference_name for rg in res_orph.references] == ['refA']
        assert any('chrom_b' in r.message and 'dropping' in r.message.lower() for r in caplog.records)

        # No matched reference has rules -> ClickException
        no_rules = _make_multi_ref_db(tmp_path / 'no_rules.db', ref_b_has_rules=False)
        conn = open_project_db(no_rules)
        conn.execute('DELETE FROM resistance_rule')
        conn.commit()
        conn.close()
        with pytest.raises(click.ClickException, match='no matched reference has resistance rules'):
            _assemble(no_rules, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', tmp_path)

        # Targeted 2 records -> 1 reference_id -> no duplicate rule matches, 1 genome overview
        res_targ = _assemble(single_ref_db, f'>chrom_a1\n{_REF_A_SEQ}\n>chrom_a2\n{_REF_A_SEQ}\n', tmp_path)
        assert len(res_targ.references) == 2 and {rg.reference_id for rg in res_targ.references} == {1}
        hits = [a for a in res_targ.annotations if a.feature_name == 'gagA' and a.is_resistance_hit]
        assert len(hits) == 2 and all(len(a.rule_matches) == 1 for a in hits) and res_targ.resistance_hits == 2
        assert _overview_count(res_targ) == 1

        # Single-ref -> 1 genome overview
        res1 = _assemble(single_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n', tmp_path)
        assert len(res1.references) == 1 and _overview_count(res1) == 1

        # Same-species colliding feature name ('pol') does not cross-contaminate rules
        col_db = _make_colliding_db(tmp_path / 'same_sp_col.db', organism_a='OrgA', organism_b='OrgA', shared_feature_name='pol', drug_a='drugA', drug_b='drugB', mut_b='Q')
        res_col = _assemble(col_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', tmp_path, variants=[
            VariantCall('chrom_a', 3, 'A', 'G', 0.95, 500),
            VariantCall('chrom_b', 3, 'A', 'C', 0.95, 500),
        ])
        assert res_col.resistance_hits == 2
        for ann in [a for a in res_col.annotations if a.feature_name == 'pol' and a.is_resistance_hit]:
            assert {rm.drug_name for rm in ann.rule_matches} == ({'drugA'} if ann.variant.chrom == 'chrom_a' else {'drugB'})

    def test_cross_species_collision_gate_rejects_and_allows_same_species(self, tmp_path: Path) -> None:
        cross_db = _make_colliding_db(tmp_path / 'cross.db', organism_a='Human alphaherpesvirus 1', organism_b='Human alphaherpesvirus 2', shared_feature_name='UL23')
        k2e = [VariantCall('chrom_a', 3, 'A', 'G', 0.95, 500), VariantCall('chrom_b', 3, 'A', 'G', 0.95, 500)]
        with pytest.raises(click.ClickException) as exc_info:
            _assemble(cross_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', tmp_path, variants=k2e)
        msg = str(exc_info.value)
        assert all(s in msg for s in ('UL23', 'Human alphaherpesvirus 1', 'Human alphaherpesvirus 2', 'Cannot create an HTML report'))

        # CLI also exits 1 with colliding gene name
        r_cli, _ = _invoke_multi_vcf(cross_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', _COLLIDE_VCF, tmp_path, out_name='cross_cli')
        assert r_cli.exit_code == 1 and 'UL23' in (r_cli.output + str(r_cli.exception or ''))

        # Same species with shared gene name passes with no Reference column
        same_db = _make_colliding_db(tmp_path / 'same.db', organism_a='Human alphaherpesvirus 1', organism_b='Human alphaherpesvirus 1', shared_feature_name='UL23')
        r_same, out_same = _invoke_multi_vcf(same_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', _COLLIDE_VCF, tmp_path, out_name='same_cli')
        assert r_same.exit_code == 0, r_same.output
        html_same = list(out_same.glob('*.report.html'))[0].read_text()
        assert 'Reference</th>' not in html_same and 'multiple references' not in html_same.lower()


# ── BAM multi-chrom coverage, VCF eligibility & mat_peptide plot ─────────────

class TestBamMultiAndVcfEligibility:
    @staticmethod
    def _write_two_contig_bam(bam_path: Path) -> None:
        header = {'HD': {'VN': '1.0'}, 'SQ': [{'SN': 'chrom_a', 'LN': len(_REF_A_SEQ)}, {'SN': 'chrom_b', 'LN': len(_REF_B_SEQ)}]}
        with pysam.AlignmentFile(str(bam_path), 'wb', header=header) as bam:
            for cid, seq in enumerate((_REF_A_SEQ, _REF_B_SEQ)):
                rseq = seq[:30]
                quals = pysam.qualitystring_to_array('I' * 30)
                for i in range(20):
                    r = pysam.AlignedSegment()
                    r.query_name, r.query_sequence, r.flag, r.reference_id = f'{cid}_{i}', rseq, 0, cid
                    r.reference_start, r.mapping_quality, r.cigar = 0, 60, ((0, 30),)
                    r.next_reference_id, r.next_reference_start, r.template_length, r.query_qualities = -1, -1, 0, quals
                    bam.write(r)
        pysam.index(str(bam_path))

    def test_bam_multi_chrom_unmatched_contig_and_single_ref_parity(self, multi_ref_db: Path, tmp_path: Path) -> None:
        bam = tmp_path / 'sample.bam'
        self._write_two_contig_bam(bam)
        recs = _query_records(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', tmp_path)
        per_chrom = {r.query_name: (r.query_name, r.query_sequence, r.feature_matches) for r in recs}

        gaps_both = compute_coverage_gaps_from_bam_multi(bam_path=bam, per_chrom=per_chrom, min_depth=10)
        assert {'gagA', 'gagB'} <= {g.feature_name for g in gaps_both}

        only_a = {'chrom_a': per_chrom['chrom_a']}
        gaps_a = compute_coverage_gaps_from_bam_multi(bam_path=bam, per_chrom=only_a, min_depth=10)
        assert 'gagA' in {g.feature_name for g in gaps_a} and 'gagB' not in {g.feature_name for g in gaps_a}
        rec_a = recs[0]
        assert gaps_a == compute_coverage_gaps_from_bam(bam_path=bam, query_name=rec_a.query_name, query_sequence=rec_a.query_sequence, matches=rec_a.feature_matches, min_depth=10)

    def test_vcf_reference_eligibility_unmatched_extra_feature_and_mat_peptide_plot(
        self, single_ref_db: Path, multi_ref_db: Path, mat_peptide_multi_ref_db: Path, tmp_path: Path,
    ) -> None:
        # 1. Extra unused FASTA record excluded
        r1, out1 = _invoke_multi_vcf(single_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', _SINGLE_CHROM_VCF, tmp_path, out_name='o1')
        assert r1.exit_code == 0 and 'gagA' in list(out1.glob('*.report.html'))[0].read_text()

        # 2. Unmatched extra feature on refB (RL1) does not trigger false collision
        extra_db = build_project_db(
            tmp_path / 'extra.db', name='TwoSpeciesExtra', schema_version=1,
            references=[
                {'name': 'refA', 'length': len(_REF_A_SEQ), 'organism': 'HSV-1', 'features': [{'name': 'UL23', 'protein': 'A', 'start': 0, 'end': len(_REF_A_SEQ), 'nt_sequence': _REF_A_SEQ}]},
                {'name': 'refB', 'length': len(_COLLIDE_B_SEQ) + len(_EXTRA_SEQ), 'organism': 'HSV-2', 'features': [
                    {'name': 'UL30', 'protein': 'B', 'start': 0, 'end': len(_COLLIDE_B_SEQ), 'nt_sequence': _COLLIDE_B_SEQ},
                    {'name': 'RL1', 'protein': 'E', 'start': len(_COLLIDE_B_SEQ), 'end': len(_COLLIDE_B_SEQ) + len(_EXTRA_SEQ), 'nt_sequence': _EXTRA_SEQ},
                ]},
            ],
            rules=[
                {'feature': 'UL23', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'},
                {'feature': 'UL30', 'drug': 'testdrug', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'},
            ],
            mark_has_rules=True,
        )
        r2, out2 = _invoke_multi_vcf(extra_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', _MULTI_CHROM_VCF, tmp_path, out_name='o2')
        assert r2.exit_code == 0, r2.output
        h2 = list(out2.glob('*.report.html'))[0].read_text()
        assert 'UL23' in h2 and 'UL30' in h2 and 'RL1' not in h2

        # 3. Missing FASTA header fails; 1 valid + 1 unmapped succeeds; all unmapped fails
        r3, _ = _invoke_multi_vcf(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n', _MULTI_CHROM_VCF, tmp_path, out_name='o3')
        assert r3.exit_code != 0 and 'no matching reference FASTA record' in (r3.output + str(r3.exception or ''))

        unrelated = 'GATTACA' * 100
        r4, out4 = _invoke_multi_vcf(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{unrelated}\n', _MULTI_CHROM_VCF, tmp_path, out_name='o4')
        assert r4.exit_code == 0
        h4 = list(out4.glob('*.report.html'))[0].read_text()
        assert 'gagA' in h4 and 'gagB' not in h4

        r5, _ = _invoke_multi_vcf(multi_ref_db, f'>chrom_a\n{unrelated}\n>chrom_b\n{unrelated}\n', _MULTI_CHROM_VCF, tmp_path, out_name='o5')
        assert r5.exit_code != 0

        # 4. Multi-ref mat_peptide plots both ruleless parent CDS
        r6, out6 = _invoke_multi_vcf(mat_peptide_multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', _MULTI_CHROM_VCF, tmp_path, out_name='o6')
        assert r6.exit_code == 0
        m = re.search(r'data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)', list(out6.glob('*.report.html'))[0].read_text())
        assert m is not None
        svg = base64.b64decode(m.group(1)).decode('utf-8')
        assert 'gagA-pol' in svg and 'gagB-pol' in svg


# ── Results DB persistence, regenerate & multi-species reporting E2E ─────────

class TestMultiReferencePersistenceAndReporting:
    @staticmethod
    def _ref_cells(html: str) -> list[str]:
        return [c.strip() for c in re.findall(r'class="db-hit-reference-cell">(.*?)</td>', html, re.S)]

    @staticmethod
    def _has_plot(html: str) -> bool:
        return bool(re.search(r'data:image/svg\+xml;base64,[A-Za-z0-9+/=]{100,}', html))

    def test_results_db_per_row_reference_name_including_colliding_feature_names(
        self, multi_ref_db: Path, single_ref_db: Path, tmp_path: Path,
    ) -> None:
        rdb = tmp_path / 'results.db'
        rconn = init_results_db(rdb)
        try:
            assert rconn.execute("SELECT value FROM results_meta WHERE key = 'results_schema_version'").fetchone()['value'] == '1'

            # Two-ref run
            res2 = _assemble(multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', tmp_path)
            pconn = open_project_db(multi_ref_db)
            rid2 = save_run(rconn, rdb, pconn, res2)
            pconn.close()
            _, vrows2 = load_run(rconn, rid2)
            assert {r['feature_name']: r['reference_name'] for r in vrows2} == {'gagA': 'refA', 'gagB': 'refB'}

            # Single-ref run
            res1 = _assemble(single_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n', tmp_path)
            pconn1 = open_project_db(single_ref_db)
            rid1 = save_run(rconn, rdb, pconn1, res1)
            pconn1.close()
            _, vrows1 = load_run(rconn, rid1)
            assert len(vrows1) == 1 and vrows1[0]['reference_name'] == 'refA'

            # Colliding feature name ('pol') resolved by chrom, not feature_name
            col_db = _make_colliding_db(tmp_path / 'col_persist.db', organism_a='OrgA', organism_b='OrgA', shared_feature_name='pol')
            res_c = _assemble(col_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_COLLIDE_B_SEQ}\n', tmp_path, variants=[
                VariantCall('chrom_a', 3, 'A', 'G', 0.95, 500),
                VariantCall('chrom_b', 3, 'A', 'G', 0.95, 500),
            ])
            pconnc = open_project_db(col_db)
            ridc = save_run(rconn, rdb, pconnc, res_c)
            pconnc.close()
            _, vrowsc = load_run(rconn, ridc)
            assert {r['chrom']: r['reference_name'] for r in vrowsc} == {'chrom_a': 'refA', 'chrom_b': 'refB'}
        finally:
            rconn.close()

    def test_multi_species_report_and_regenerate_from_db_and_json(
        self, multi_ref_db: Path, single_ref_db: Path, tmp_path: Path,
    ) -> None:
        # 1. Multi-species live run -> results.db + JSON export
        rdb = tmp_path / 'multi_results.db'
        r_live, out_live = _invoke_multi_vcf(
            multi_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n>chrom_b\n{_REF_B_SEQ}\n', _MULTI_CHROM_VCF,
            tmp_path, '--results-db', str(rdb), '--export', 'json', out_name='live_multi',
        )
        assert r_live.exit_code == 0, r_live.output
        live_html = list(out_live.glob('*.report.html'))[0].read_text()
        assert all(s in live_html for s in ('Organism A', 'Organism B', 'Reference</th>', 'refA', 'refB', 'gagA', 'gagB'))
        assert 'multiple references' in live_html.lower()
        assert 'multiple species' not in live_html.lower() and 'Profiled references' not in live_html and 'references-summary' not in live_html
        assert self._ref_cells(live_html) == ['refA', 'refB']

        # JSON payload carries references + per-variant reference_name
        json_path = list(out_live.glob('*.results.json'))[0]
        payload = json.loads(json_path.read_text())
        assert {r['reference_name'] for r in payload['references']} == {'refA', 'refB'}
        assert {r['reference_name'] for r in payload['variant_result']} == {'refA', 'refB'}

        # Regenerate from results DB & JSON both restore Reference column and lollipop plot
        for mode_args, out_sub in (
            (['--results-db', str(rdb), '--run-id', '1'], 'regen_db'),
            (['--json', str(json_path)], 'regen_json'),
        ):
            rdir = tmp_path / out_sub
            res = runner.invoke(app, ['regenerate', *mode_args, '--project', str(multi_ref_db), '--output', str(rdir)])
            assert res.exit_code == 0, res.output
            rhtml = list(rdir.glob('*.html'))[0].read_text()
            assert 'refA' in rhtml and 'refB' in rhtml
            assert self._ref_cells(rhtml) == ['refA', 'refB']
            assert self._has_plot(rhtml)

        # 2. Single-ref + targeted 2-chrom single-ref -> no Reference column, no multi-ref UI, regenerates cleanly
        half = len(_REF_A_SEQ) // 2
        s1, s2 = _REF_A_SEQ[:half], _REF_A_SEQ[half:]
        targ_vcf = _VCF_HDR + f'chrom_a1\t4\t.\t{s1[3]}\tG\t100\tPASS\tAF=0.95;DP=500\nchrom_a2\t4\t.\t{s2[3]}\tG\t100\tPASS\tAF=0.95;DP=500\n'
        r_targ, out_targ = _invoke_multi_vcf(single_ref_db, f'>chrom_a1\n{s1}\n>chrom_a2\n{s2}\n', targ_vcf, tmp_path, out_name='targ')
        assert r_targ.exit_code == 0
        htarg = list(out_targ.glob('*.report.html'))[0].read_text()
        assert 'gagA' in htarg and 'Reference</th>' not in htarg and 'multiple references' not in htarg.lower()

        rdb_s = tmp_path / 'single_res.db'
        r_s, out_s = _invoke_multi_vcf(single_ref_db, f'>chrom_a\n{_REF_A_SEQ}\n', _SINGLE_CHROM_VCF, tmp_path, '--results-db', str(rdb_s), out_name='single')
        assert r_s.exit_code == 0
        hs = list(out_s.glob('*.report.html'))[0].read_text()
        assert 'refA' in hs and 'gagA' in hs and 'Reference</th>' not in hs and 'Profiled references' not in hs

        rdir_s = tmp_path / 'regen_single'
        assert runner.invoke(app, ['regenerate', '--results-db', str(rdb_s), '--run-id', '1', '--project', str(single_ref_db), '--output', str(rdir_s)]).exit_code == 0
        hrs = list(rdir_s.glob('*.html'))[0].read_text()
        assert 'refA' in hrs and 'multiple species' not in hrs.lower() and 'Profiled references' not in hrs
