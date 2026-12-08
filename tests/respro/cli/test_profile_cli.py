"""End-to-end tests for CLI `vcf`, `init`, `add`, and removed `export` commands."""

from __future__ import annotations

import json
import sqlite3
from io import StringIO
from pathlib import Path

import pysam
from rich.console import Console
from typer.testing import CliRunner

from respro.cli.main import app
from respro.cli.profile_helpers import print_completion_panel as _print_completion_panel
from respro.db.models import (
    AnnotatedVariant,
    FormulaRuleHit,
    ResistanceRule,
    ResistanceRuleSet,
    VariantCall,
)
from respro.db.schema import create_schema, init_results_db
from respro.report.html.main import build_report_context
from tests.conftest import TINY_REF_SEQ, make_profiling_result, write_genbank

runner = CliRunner()
_SHORT_SEQ = 'ATGAAAGCTTTTGGCCCCAAATTTGGGCCC'


def _invoke_vcf(
    project_db: Path, vcf: Path, ref_fasta: Path, out_dir: Path, *extra: str,
):
    return runner.invoke(app, [
        'vcf', '--project', str(project_db), '--vcf', str(vcf),
        '--ref-fasta', str(ref_fasta), '--output', str(out_dir),
        '--min-af', '0.01', '--min-depth', '0', *extra,
    ])


def _write_partial_coverage_bam(bam_path: Path) -> None:
    """Write a BAM with high depth only over the first 30 nt of tiny_ref."""
    header = {'HD': {'VN': '1.0'}, 'SQ': [{'SN': 'tiny_ref', 'LN': len(TINY_REF_SEQ)}]}
    with pysam.AlignmentFile(str(bam_path), 'wb', header=header) as bam:
        read_seq = TINY_REF_SEQ[:30]
        qualities = pysam.qualitystring_to_array('I' * len(read_seq))
        for idx in range(20):
            read = pysam.AlignedSegment()
            read.query_name = f'read_{idx}'
            read.query_sequence = read_seq
            read.flag = 0
            read.reference_id = 0
            read.reference_start = 0
            read.mapping_quality = 60
            read.cigar = ((0, len(read_seq)),)
            read.next_reference_id = -1
            read.next_reference_start = -1
            read.template_length = 0
            read.query_qualities = qualities
            bam.write(read)
    pysam.index(str(bam_path))


def _simple_gb(tmp_path: Path, name: str = 'ref.gb', *, rec_id: str = 'ref1', acc: str = 'REF1',
               feat: str = 'gag', extra: dict | None = None) -> Path:
    spec = {
        'id': rec_id, 'accession': acc, 'sequence': _SHORT_SEQ,
        'features': [{'feature': feat, 'protein': feat.title(), 'start': 1, 'end': 30, 'strand': '+'}],
        **(extra or {}),
    }
    return write_genbank(tmp_path / name, [spec])


# ── `respro vcf` CLI integration ──────────────────────────────────────────────

class TestProfileCli:
    def test_vcf_html_json_pdf_and_results_db_outputs(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        out1 = tmp_path / 'out_json'
        r1 = _invoke_vcf(project_db, sample_vcf, sample_ref_fasta, out1, '--results-db', str(results_db), '--export', 'json')
        assert r1.exit_code == 0, r1.output

        html = (out1 / f'{sample_vcf.stem}.report.html').read_text()
        assert 'resistance profile' in html and 'Test Project' in html and 'tiny_ref' in html

        payload = json.loads((out1 / f'{sample_vcf.stem}.results.json').read_text(encoding='utf-8'))
        assert set(payload.keys()) == {
            'format_version', 'provenance', 'run', 'variant_result', 'coverage_gap',
            'formula_rule_hit', 'sample_classification', 'references',
        }
        assert payload['format_version'] == 2
        assert payload['run']['project_db_path'] == project_db.name
        assert set(payload['provenance']['inputs']) == {'vcf', 'ref_fasta'}
        assert 'id' not in payload['run'] and all('run_id' not in r for r in payload['variant_result'])

        conn = sqlite3.connect(results_db)
        conn.row_factory = sqlite3.Row
        try:
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='results_meta'").fetchone() is not None
            run_row = conn.execute('SELECT * FROM run WHERE id = 1').fetchone()
            assert run_row['project_name'] == 'Test Project' and run_row['reference_name'] == 'tiny_ref' and run_row['project_fingerprint'] != ''
            assert conn.execute('SELECT COUNT(*) FROM variant_result WHERE run_id = 1').fetchone()[0] > 0
        finally:
            conn.close()

        # Reusing existing results DB + PDF export
        out2 = tmp_path / 'out_pdf'
        r2 = _invoke_vcf(project_db, sample_vcf, sample_ref_fasta, out2, '--results-db', str(results_db), '--export', 'pdf')
        assert r2.exit_code == 0, r2.output
        assert (out2 / f'{sample_vcf.stem}.report.pdf').read_bytes().startswith(b'%PDF')

    def test_vcf_detects_resistance_hit_and_bam_coverage_gaps(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        hit_vcf = tmp_path / 'hit.vcf'
        hit_vcf.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\ntiny_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n')
        r_hit = _invoke_vcf(project_db, hit_vcf, sample_ref_fasta, tmp_path / 'hit_out')
        assert r_hit.exit_code == 0, r_hit.output
        assert '1 total database hits' in r_hit.output

        bam_path = tmp_path / 'query.bam'
        _write_partial_coverage_bam(bam_path)
        rdb = tmp_path / 'bam_res.db'
        r_bam = runner.invoke(app, [
            'vcf', '--project', str(project_db), '--vcf', str(sample_vcf), '--ref-fasta', str(sample_ref_fasta),
            '--bam', str(bam_path), '--results-db', str(rdb), '--output', str(tmp_path / 'bam_out'),
            '--min-af', '0.01', '--min-depth', '10',
        ])
        assert r_bam.exit_code == 0, r_bam.output
        conn = sqlite3.connect(rdb)
        assert conn.execute('SELECT COUNT(*) FROM coverage_gap').fetchone()[0] > 0
        conn.close()

    def test_vcf_error_cases(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        # 1. Non-matching CHROM
        wrong_vcf = tmp_path / 'wrong.vcf'
        wrong_vcf.write_text('##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nother_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500\n')
        r1 = _invoke_vcf(project_db, wrong_vcf, sample_ref_fasta, tmp_path / 'e1')
        assert r1.exit_code != 0 and 'no matching reference FASTA record' in (r1.output + str(r1.exception or ''))

        # 2. Incompatible existing results DB
        bad_rdb = tmp_path / 'invalid_results.db'
        conn = sqlite3.connect(bad_rdb)
        conn.execute('CREATE TABLE run (id INTEGER PRIMARY KEY AUTOINCREMENT)')
        conn.commit()
        conn.close()
        r2 = _invoke_vcf(project_db, sample_vcf, sample_ref_fasta, tmp_path / 'e2', '--results-db', str(bad_rdb))
        assert r2.exit_code != 0 and 'schema mismatch' in (r2.output + str(r2.exception or '')).lower()

        # 3. Unrelated ref FASTA matches no rule feature
        bad_fa = tmp_path / 'bad_ref.fasta'
        bad_fa.write_text('>tiny_ref\nGATTACAGATTACAGATTACAGATTACA\n')
        r3 = _invoke_vcf(project_db, sample_vcf, bad_fa, tmp_path / 'e3')
        assert r3.exit_code != 0 and 'no cds matches found' in (r3.output + str(r3.exception or '')).lower()

        # 4. Existing valid results DB accepted
        valid_rdb = tmp_path / 'valid_results.db'
        init_results_db(valid_rdb).close()
        r4 = _invoke_vcf(project_db, sample_vcf, sample_ref_fasta, tmp_path / 'e4', '--results-db', str(valid_rdb))
        assert r4.exit_code == 0, r4.output

    def test_completion_panel_counts_formula_only_and_complex_multi_hits(self) -> None:
        # Formula-only hit
        internal = ResistanceRule(
            id=1, feature_name='gag', feature_id=1, drug_name='__formula_component__', drug_id=1,
            reference_identifier='tiny_ref', position=1, reference='K', mutation='E',
            phenotype='unknown', external_id='mut_a', is_internal_formula_component=True,
        )
        ann = AnnotatedVariant(
            variant=VariantCall(chrom='tiny_ref', pos=3, ref='A', alt='G', allele_freq=0.95, depth=500),
            feature_name='gag', codon_pos=1, ref_codon='AAA', alt_codon='GAA', ref_aa='K', alt_aa='E',
            consequence='missense', rule_matches=[internal],
        )
        rs = ResistanceRuleSet(id=1, drug_name='DrugA', drug_id=1, phenotype='resistant', group_name='formula_1')
        res1 = make_profiling_result(
            project_name='Test Project', reference_name='tiny_ref', sample_name='sample01', vcf_name='sample.vcf',
            reference_length_nt=12, total_variants=1, variants_in_cds=1, resistance_hits=0,
            annotations=[ann], formula_hits=[FormulaRuleHit(rule_set=rs, matched_variants=[ann])],
        )
        c1 = Console(file=StringIO(), force_terminal=False, color_system=None, width=120)
        _print_completion_panel(c1, 'profile', res1, {'html': Path('/tmp/report.html')})
        out1 = c1.file.getvalue()
        assert '0 rule hit' in out1 and '1 formula rule hit' in out1 and '1 total database hits' in out1

        # Complex multi-hit parity with report feature cards: 4 direct + 3 formula = 7 global; gag=5, pol=3
        def _r(rid: int, feat: str, fid: int, drug: str, did: int, pos: int, ref: str, mut: str, **kw) -> ResistanceRule:
            return ResistanceRule(id=rid, feature_name=feat, feature_id=fid, drug_name=drug, drug_id=did, reference_identifier='ref', position=pos, reference=ref, mutation=mut, **kw)

        ann_a = AnnotatedVariant(VariantCall('ref', 3, 'A', 'G', 0.95, 500), 'gag', 1, 'AAA', 'GAA', 'K', 'E', 'missense', rule_matches=[
            _r(1, 'gag', 1, 'DrugA', 1, 1, 'K', 'E', phenotype='resistant'),
            _r(2, 'gag', 1, 'DrugB', 2, 1, 'K', 'E', phenotype='resistant'),
        ])
        ann_b = AnnotatedVariant(VariantCall('ref', 6, 'C', 'T', 0.90, 450), 'gag', 2, 'GCT', 'GTT', 'A', 'V', 'missense', rule_matches=[
            _r(3, 'gag', 1, 'DrugA', 1, 2, 'A', 'V', phenotype='resistant'),
        ])
        ann_c = AnnotatedVariant(VariantCall('ref', 9, 'G', 'A', 0.85, 420), 'pol', 3, 'GAT', 'AAT', 'D', 'N', 'missense', rule_matches=[
            _r(4, 'pol', 2, 'DrugC', 3, 3, 'D', 'N', phenotype='resistant'),
        ])
        ann_d = AnnotatedVariant(VariantCall('ref', 12, 'T', 'C', 0.80, 400), 'pol', 4, 'CCT', 'TCT', 'P', 'S', 'missense', rule_matches=[
            _r(5, 'gag', 1, '__formula_component__', 999, 4, 'P', 'S', phenotype='unknown', external_id='mut_formula', is_internal_formula_component=True),
        ])
        f_hits = [
            FormulaRuleHit(ResistanceRuleSet(101, 'FormulaDrugX', 11, 'resistant', group_name='fx'), [ann_a, ann_b]),
            FormulaRuleHit(ResistanceRuleSet(102, 'FormulaDrugY', 12, 'resistant', group_name='fy'), [ann_b, ann_c]),
            FormulaRuleHit(ResistanceRuleSet(103, 'FormulaDrugZ', 13, 'resistant', group_name='fz'), [ann_d]),
        ]
        res2 = make_profiling_result(
            project_name='Test Project', reference_name='ref', sample_name='sample01', vcf_name='sample.vcf',
            reference_length_nt=100, total_variants=4, variants_in_cds=3, resistance_hits=3,
            annotations=[ann_a, ann_b, ann_c, ann_d], formula_hits=f_hits,
        )
        c2 = Console(file=StringIO(), force_terminal=False, color_system=None, width=120)
        _print_completion_panel(c2, 'profile', res2, {'html': Path('/tmp/report.html')})
        out2 = c2.file.getvalue()
        assert '4 rule hit' in out2 and '3 formula rule hit' in out2 and '7 total database hits' in out2
        cards = {c['name']: c for c in build_report_context(res2, similarity_high=1, similarity_moderate=0)['sequence_features']['cards']}
        assert cards['gag']['database_hits'] == 5 and cards['pol']['database_hits'] == 3


# ── `respro init`, `respro add`, and removed `export` ────────────────────────

class TestInitAddAndExportCli:
    def test_init_extended_columns_multiple_genbanks_and_mutation_normalization(self, tmp_path: Path) -> None:
        gb1 = _simple_gb(tmp_path, 'ref_a.gb', rec_id='NC_000001.1', acc='NC_000001', feat='gag', extra={
            'organism': 'Human alphaherpesvirus 1', 'taxonomy': ['Viruses', 'Herpesvirales', 'Herpesviridae'],
        })
        gb2 = _simple_gb(tmp_path, 'ref_b.gb', rec_id='refB.1', acc='refB', feat='pol')
        rules = tmp_path / 'rules.tsv'
        rules.write_text(
            'reference_identifier\tfeature\tposition\treference\tmutation\tantiviral\tphenotype\tic50\tpublication\tsource\n'
            'NC_000001\tgag\t2\tK\tE\tDrugY\tresistant\t>10x\tPMID:12345\therpesdrg-db\n'
            'NC_000001\tgag\t2\tK\tK2STOP\tDrugStop\tresistant\t\t\t\n'
            'NC_000001\tgag\t2\tK\tK2frameshift\tDrugFs\tresistant\t\t\t\n'
            'NC_000001\tgag\t2\tK\tK2delQ\tDrugDel\tresistant\t\t\t\n'
            'refB\tpol\t2\tK\tE\tDrugB\tresistant\t\t\t\n'
        )
        db = tmp_path / 'project.db'
        res = runner.invoke(app, [
            'init', '--name', 'CLI Test', '--genbank', str(gb1), '--genbank', str(gb2),
            '--rules', str(rules), '--output', str(db), '--no-additional-info',
        ])
        assert res.exit_code == 0, res.output

        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            assert conn.execute('SELECT COUNT(*) FROM reference').fetchone()[0] == 2
            assert {r['name'] for r in conn.execute('SELECT name FROM feature')} == {'gag', 'pol'}
            r_y = conn.execute(
                "SELECT rr.reference_identifier, rr.ic50, r.organism, r.taxonomy FROM resistance_rule rr "
                "JOIN drug d ON d.id = rr.drug_id JOIN feature g ON g.id = rr.feature_id "
                "JOIN reference r ON r.id = g.reference_id WHERE d.name = 'drugy'"
            ).fetchone()
            assert (r_y['reference_identifier'], r_y['ic50'], r_y['organism'], r_y['taxonomy']) == (
                'NC_000001', '10', 'Human alphaherpesvirus 1', 'Viruses; Herpesvirales; Herpesviridae',
            )
            pub = conn.execute('SELECT p.pubmed_id, p.raw_input FROM publication p JOIN rule_publication rp ON rp.publication_id = p.id').fetchone()
            assert (pub['pubmed_id'], pub['raw_input']) == ('12345', 'PMID:12345')
            muts = {r['d']: r['mutation'] for r in conn.execute('SELECT d.name AS d, rr.mutation FROM resistance_rule rr JOIN drug d ON d.id = rr.drug_id')}
            assert {k: muts[k] for k in ('drugdel', 'drugfs', 'drugstop')} == {'drugdel': 'K', 'drugfs': 'KfsX', 'drugstop': '*'}
        finally:
            conn.close()

    def test_init_missing_feature_warns_and_ambiguous_multirecord_fails(self, tmp_path: Path) -> None:
        gb_single = _simple_gb(tmp_path, 's.gb')
        r_miss = tmp_path / 'miss.tsv'
        r_miss.write_text('reference_identifier\tfeature\tposition\treference\tmutation\tantiviral\nREF1\tpol\t2\tK\tE\tDrugX\n')
        res = runner.invoke(app, ['init', '--name', 'M', '--genbank', str(gb_single), '--rules', str(r_miss), '--output', str(tmp_path / 'm.db')])
        assert res.exit_code == 0 and (tmp_path / 'm.db').exists()

        gb_amb = write_genbank(tmp_path / 'amb.gb', [
            {'id': 'refA.1', 'accession': 'refA', 'sequence': _SHORT_SEQ, 'features': [{'feature': 'gag', 'protein': 'GagA', 'start': 1, 'end': 30, 'strand': '+'}]},
            {'id': 'refB.1', 'accession': 'refB', 'sequence': _SHORT_SEQ, 'features': [{'feature': 'gag', 'protein': 'GagB', 'start': 1, 'end': 30, 'strand': '+'}]},
        ])
        r_amb = tmp_path / 'amb.tsv'
        r_amb.write_text('feature\tposition\treference\tmutation\tantiviral\ngag\t2\tK\tE\tDrugX\n')
        res2 = runner.invoke(app, ['init', '--name', 'A', '--genbank', str(gb_amb), '--rules', str(r_amb), '--output', str(tmp_path / 'a.db'), '--no-additional-info'])
        assert res2.exit_code != 0 and 'missing required field reference_identifier' in (res2.output + str(res2.exception or ''))

    def test_add_uses_existing_annotations_skips_duplicates_and_validates_db(self, tmp_path: Path) -> None:
        gb = _simple_gb(tmp_path, 'append.gb')
        r0 = tmp_path / 'r0.tsv'
        r0.write_text('reference_identifier\tfeature\tposition\treference\tmutation\tantiviral\tphenotype\tic50\nref1\tgag\t2\tK\tE\tDrugX\tresistant\t2x\n')
        db = tmp_path / 'append.db'
        assert runner.invoke(app, ['init', '--name', 'App', '--genbank', str(gb), '--rules', str(r0), '--output', str(db), '--no-additional-info']).exit_code == 0

        r_add = tmp_path / 'r_add.tsv'
        r_add.write_text(
            'reference_identifier\tfeature\tposition\treference\tmutation\tantiviral\tphenotype\tic50\n'
            'ref1\tgag\t2\tK\tE\tdRuGx\tresistant\t999x\n'
            'ref1\tgag\t3\tA\tV\tDRUGX\tresistant\t5x\n'
        )
        res = runner.invoke(app, ['add', '--project', str(db), '--rules', str(r_add), '--no-additional-info'])
        assert res.exit_code == 0 and 'duplicate rule(s) skipped' in ' '.join(res.output.split())

        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute('SELECT rr.position, rr.mutation, rr.ic50, d.name AS d FROM resistance_rule rr JOIN drug d ON d.id = rr.drug_id ORDER BY rr.position').fetchall()
        conn.close()
        assert [(r['position'], r['mutation'], r['ic50'], r['d']) for r in rows] == [(1, 'E', '2', 'drugx'), (2, 'V', '5', 'drugx')]

        # Error cases: missing DB, incompatible schema, empty annotations
        r_missing = runner.invoke(app, ['add', '--project', str(tmp_path / 'missing.db'), '--genbank', str(gb), '--rules', str(r0), '--no-additional-info'])
        assert r_missing.exit_code != 0 and 'does not exist' in r_missing.output

        broken = tmp_path / 'broken.db'
        bconn = sqlite3.connect(str(broken))
        bconn.execute('CREATE TABLE project (id INTEGER PRIMARY KEY, name TEXT)')
        bconn.commit()
        bconn.close()
        r_broken = runner.invoke(app, ['add', '--project', str(broken), '--rules', str(r0), '--no-additional-info'])
        assert r_broken.exit_code != 0 and 'schema mismatch' in (r_broken.output + str(r_broken.exception or '')).lower()

        empty = tmp_path / 'empty.db'
        econn = create_schema(empty)
        econn.execute('INSERT INTO project (name, schema_version) VALUES (?, ?)', ('Empty', 9))
        econn.commit()
        econn.close()
        r_empty = runner.invoke(app, ['add', '--project', str(empty), '--rules', str(r0), '--no-additional-info'])
        assert r_empty.exit_code != 0 and 'no stored references/features' in (r_empty.output + str(r_empty.exception or '')).lower()

    def test_removed_export_command_fails(self, project_db: Path, tmp_path: Path) -> None:
        assert runner.invoke(app, ['export', '--project', str(project_db), '--output', str(tmp_path / 'b.zip')]).exit_code != 0
