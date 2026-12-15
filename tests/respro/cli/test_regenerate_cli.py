"""Tests for CLI `regenerate`, `classify`, and `manage` (`results`/`database`) commands."""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
import textwrap
from pathlib import Path

import pytest
from Bio import SeqIO
from Bio.Seq import Seq
from Bio.SeqFeature import CompoundLocation, FeatureLocation, SeqFeature
from Bio.SeqRecord import SeqRecord
from typer.testing import CliRunner

from respro.cli.init import init_project
from respro.cli.main import app
from respro.db.features import load_features_for_reference
from respro.db.models import (
    AnnotatedVariant,
    FormulaRuleHit,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
    VariantCall,
)
from respro.db.results import (
    load_classifications,
    load_coverage_gaps,
    load_formula_rule_hits,
    load_run,
    project_content_hash,
    project_fingerprint,
    reconstruct_annotations,
    reconstruct_formula_rule_hits,
    save_run,
)
from respro.db.rules_queries import load_rules
from respro.db.schema import init_results_db, open_project_db, open_results_db
from respro.report.non_html_exports import export_results
from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ, make_profiling_result, write_genbank
from tests.helpers.cli import strip_ansi
from tests.helpers.db_factory import build_project_db

runner = CliRunner()


# ── Shared helpers ────────────────────────────────────────────────────────────

def _run_profile(
    project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, results_db: Path, tmp_path: Path,
    *extra: str, out_name: str = 'profile_out',
) -> Path:
    out_dir = tmp_path / out_name
    res = runner.invoke(app, [
        'vcf', '--project', str(project_db), '--vcf', str(sample_vcf), '--ref-fasta', str(sample_ref_fasta),
        '--results-db', str(results_db), '--output', str(out_dir), '--min-af', '0.01', '--min-depth', '0', *extra,
    ])
    assert res.exit_code == 0, res.output
    return out_dir


def _regenerate_both(
    results_db: Path,
    json_path: Path,
    project_db: Path,
    tmp_path: Path,
    *extra: str,
    prefix: str = 'regen',
) -> tuple[Path, Path]:
    out_db, out_json = tmp_path / f'{prefix}_db', tmp_path / f'{prefix}_json'
    for source_args, out_dir in (
        (['--results-db', str(results_db), '--run-id', '1'], out_db),
        (['--json', str(json_path)], out_json),
    ):
        res = runner.invoke(app, [
            'regenerate', *source_args, '--project', str(project_db), '--output', str(out_dir), *extra,
        ])
        assert res.exit_code == 0, res.output
    return out_db, out_json


def _run_fasta_then_regenerate(
    project_db: Path, tmp_path: Path, override: Path | None = None,
) -> tuple[int, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    query_seq = list(TINY_REF_SEQ)
    query_seq[4] = 'G' if query_seq[4] != 'G' else 'C'
    qfa = tmp_path / 'query.fasta'
    qfa.write_text(f'>tiny_ref\n{"".join(query_seq)}\n')
    rdb = tmp_path / 'results.db'
    r = runner.invoke(app, ['fasta', '--project', str(project_db), '--fasta', str(qfa), '--results-db', str(rdb), '--output', str(tmp_path / 'fasta_out')])
    assert r.exit_code == 0, r.output
    out_dir = tmp_path / 'regenerated'
    cmd = ['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(project_db), '--output', str(out_dir)]
    if override is not None:
        cmd += ['--config', str(override)]
    res = runner.invoke(app, cmd)
    html = list(out_dir.glob('*.html'))[0].read_text() if res.exit_code == 0 else ''
    return res.exit_code, html


def _init_split_project(
    tmp_path: Path, *, feature_name: str, strand: str, segments: list[tuple[int, int]], reference_aa: str, mutation_aa: str,
) -> Path:
    gb = tmp_path / f'{feature_name}.gb'
    rec = SeqRecord(Seq('GCT' * 120), id='tiny_ref', name='tiny_ref', description='')
    rec.annotations['molecule_type'] = 'DNA'
    rec.annotations['accessions'] = ['tiny_ref']
    rec.features = [SeqFeature(
        CompoundLocation([FeatureLocation(s, e, strand=1 if strand == '+' else -1) for s, e in segments]),
        type='CDS', qualifiers={'gene': [feature_name], 'product': ['DNA polymerase'], 'codon_start': ['1']},
    )]
    with gb.open('w') as fh:
        SeqIO.write([rec], fh, 'genbank')
    tsv = tmp_path / f'{feature_name}.tsv'
    tsv.write_text(f'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\n{feature_name}\ttiny_ref\t2\t{reference_aa}\t{mutation_aa}\tDrugA\tresistant\n')
    db = tmp_path / f'{feature_name}.db'
    init_project(db_path=db, name='split-test', genbank_paths=[gb], rules_tsv=tsv, additional_info=False)
    return db


# ── `manage results` & `manage database` ──────────────────────────────────────

class TestManageCommands:
    def test_manage_results_list_delete_sync_and_errors(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        # Missing / no-flag / empty DB errors
        assert runner.invoke(app, ['manage']).exit_code != 0
        assert runner.invoke(app, ['manage', 'results', str(tmp_path / 'missing.db'), '--list']).exit_code != 0
        empty_db = tmp_path / 'empty.db'
        init_results_db(empty_db).close()
        r_empty = runner.invoke(app, ['manage', 'results', str(empty_db), '--list'])
        assert r_empty.exit_code == 0 and 'No stored results found' in r_empty.output

        # List, sync, fingerprint mismatch sync, and delete
        rdb = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, rdb, tmp_path)
        r_list = runner.invoke(app, ['manage', 'results', str(rdb), '--list'])
        assert r_list.exit_code == 0 and 'tiny_ref' in r_list.output and 'Status' not in r_list.output

        r_sync = runner.invoke(app, ['manage', 'results', str(rdb), '--sync', str(project_db)])
        assert r_sync.exit_code == 0 and 'synced' in r_sync.output.lower()

        conn = sqlite3.connect(rdb)
        conn.execute("UPDATE run SET project_fingerprint = 'deadbeef' WHERE id = 1")
        conn.commit()
        conn.close()
        r_mismatch = runner.invoke(app, ['manage', 'results', str(rdb), '--sync', str(project_db)])
        assert r_mismatch.exit_code == 0 and 'fingerprint' in r_mismatch.output.lower()

        r_del = runner.invoke(app, ['manage', 'results', str(rdb), '--delete', '1', '--force'])
        assert r_del.exit_code == 0 and 'Deleted run 1' in r_del.output
        assert 'No stored results found' in runner.invoke(app, ['manage', 'results', str(rdb), '--list']).output

    def test_manage_database_info_and_rules_filters(self, project_db: Path, tmp_path: Path) -> None:
        conn = open_project_db(project_db)
        conn.execute(
            "UPDATE project SET name=?, uuid=?, metadata_maintainers=?, metadata_contact=?, metadata_license=?, metadata_website='' WHERE id=1",
            ('Metadata Test DB', '123e4567-e89b-12d3-a456-426614174000', 'Alice; Bob', 'team@example.org', 'MIT'),
        )
        conn.execute("UPDATE resistance_rule SET publication=?, comment=? WHERE id=1", ('10.1000/example-doi', 'example-comment'))
        conn.commit()
        conn.close()

        r_info = runner.invoke(app, ['manage', 'database', str(project_db), '--info'])
        assert r_info.exit_code == 0
        for s in ('Metadata Test DB', '123e4567-e89b-12d3-a456-426614174000', 'Alice; Bob', 'team@example.org', 'MIT'):
            assert s in r_info.output
        assert 'Website' not in r_info.output

        r_rules = runner.invoke(app, ['manage', 'database', str(project_db), '--rules'])
        assert r_rules.exit_code == 0
        for s in ('Reference', 'Feature', 'Drug', 'TestDrug', 'DOI', 'Comment', '10.1000/example-doi', 'example-comment'):
            assert s in r_rules.output
        assert runner.invoke(app, ['manage', 'database', str(project_db), '--rules', '--reference', 'tiny_ref']).exit_code == 0
        r_bad = runner.invoke(app, ['manage', 'database', str(project_db), '--rules', '--reference', 'nonexistent'])
        assert r_bad.exit_code != 0 and 'No reference matching' in (r_bad.output + str(r_bad.exception or ''))

        # Single + combination rules listing flags
        gb = write_genbank(tmp_path / 'ref.gb', [{'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ, 'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}]}])
        rt = tmp_path / 'r.tsv'
        rt.write_text('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\ngag\ttiny_ref\t2\tK\tE\tDrugA\tunknown\tmut_k2e\ngag\ttiny_ref\t6\tP\tV\tDrugA\tunknown\tmut_p6v\n')
        ft = tmp_path / 'f.tsv'
        ft.write_text('group_id\tantiviral\texpression\tphenotype\ngroup_1\tDrugA\tmut_k2e AND mut_p6v\tresistant\n')
        cdb = tmp_path / 'combo.db'
        init_project(db_path=cdb, name='Combo', genbank_paths=[gb], rules_tsv=rt, formula_rules_tsv=ft, additional_info=False)

        both = runner.invoke(app, ['manage', 'database', str(cdb), '--rules'])
        assert both.exit_code == 0 and all(s in both.output for s in ('Single rules', 'Combination rules', 'gag:K2E', 'gag:P6V', 'AND'))
        combi = runner.invoke(app, ['manage', 'database', str(cdb), '--rules', '--list-combi'])
        assert 'Combination rules' in combi.output and 'Single rules' not in combi.output
        single = runner.invoke(app, ['manage', 'database', str(cdb), '--rules', '--list-single'])
        assert 'Single rules' in single.output and 'Combination rules' not in single.output


# ── `respro regenerate` ───────────────────────────────────────────────────────

class TestRegenerate:
    def test_regenerate_vcf_db_and_json_html_pdf_and_user_ref_column(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        rdb = tmp_path / 'results.db'
        pout = _run_profile(project_db, sample_vcf, sample_ref_fasta, rdb, tmp_path, '--export', 'json')

        # From results DB
        out_db = tmp_path / 'regen_db'
        r_db = runner.invoke(app, ['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(project_db), '--output', str(out_db)])
        assert r_db.exit_code == 0 and 'Regenerated run #1' in r_db.output
        html = list(out_db.glob('*.html'))[0].read_text()
        assert 'resistance profile' in html and 'NT change stored reference' in html and '<th>NT change user reference</th>' in html

        # From JSON with PDF export
        json_file = list(pout.glob('*.results.json'))[0]
        out_json = tmp_path / 'regen_json'
        r_json = runner.invoke(app, ['regenerate', '--json', str(json_file), '--project', str(project_db), '--output', str(out_json), '--export', 'pdf'])
        assert r_json.exit_code == 0 and len(list(out_json.glob('*.html'))) == 1 and len(list(out_json.glob('*.report.pdf'))) == 1

        # Tampered JSON UUID mismatch
        payload = json.loads(json_file.read_text(encoding='utf-8'))
        payload['run']['project_fingerprint'] = 'not-the-active-uuid'
        tampered = tmp_path / 'tampered.results.json'
        tampered.write_text(json.dumps(payload), encoding='utf-8')
        r_tamp = runner.invoke(app, ['regenerate', '--json', str(tampered), '--project', str(project_db), '--output', str(tmp_path / 'out_t')])
        assert r_tamp.exit_code != 0
        msg = (r_tamp.output + str(r_tamp.exception or '')).lower()
        assert 'uuid mismatch' in msg and 'database updates currently do not allow' in msg

        # Tampered DB fingerprint mismatch
        conn = sqlite3.connect(rdb)
        conn.execute("UPDATE run SET project_fingerprint = 'deadbeef' WHERE id = 1")
        conn.commit()
        conn.close()
        r_fp = runner.invoke(app, ['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(project_db), '--output', str(tmp_path / 'out_fp')])
        assert r_fp.exit_code != 0 and 'uuid mismatch' in (r_fp.output + str(r_fp.exception or '')).lower()

    def test_regenerate_fasta_hides_user_ref_column_and_honours_config_overrides(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        # Help & invalid config TOML
        assert '--config' in strip_ansi(runner.invoke(app, ['regenerate', '--help']).output)
        empty_rdb = tmp_path / 'empty.db'
        init_results_db(empty_rdb).close()
        bad_cfg = tmp_path / 'bad.toml'
        bad_cfg.write_text('[af_bins]\nbogus = 1\n', encoding='utf-8')
        r_bad = runner.invoke(app, ['regenerate', '--results-db', str(empty_rdb), '--run-id', '1', '--project', str(project_db), '--output', str(tmp_path / 'o'), '--config', str(bad_cfg)])
        assert r_bad.exit_code == 1 and 'bogus' in r_bad.output and 'Traceback' not in r_bad.output

        # Default FASTA regenerate: hides user-ref column, shows 75% label
        code0, html0 = _run_fasta_then_regenerate(project_db, tmp_path / 'c0')
        assert code0 == 0
        assert 'class="mutation-table"' in html0 and 'NT change stored reference' in html0 and '<th>NT change user reference</th>' not in html0
        assert '&ge;75&nbsp;%' in html0

        # Alignment-only override leaves AF legend unchanged
        align_cfg = tmp_path / 'align.toml'
        align_cfg.write_text('[alignment]\npreset = "asm5"\nbest_n = 2\n', encoding='utf-8')
        code_a, html_a = _run_fasta_then_regenerate(project_db, tmp_path / 'ca', override=align_cfg)
        assert code_a == 0
        legend_pat = re.compile(r'binned as high.*?low \([\d.]+–[\d.]+&nbsp;%\)\.', re.S)
        assert legend_pat.search(html_a).group() == legend_pat.search(html0).group()

        # AF-bins override updates label to 80%
        af_cfg = tmp_path / 'af.toml'
        af_cfg.write_text('[af_bins_fasta]\nhigh = [0.8, 1.0]\nintermediate = [0.25, 0.8]\nlow = [0.0, 0.25]\n', encoding='utf-8')
        code_af, html_af = _run_fasta_then_regenerate(project_db, tmp_path / 'caf', override=af_cfg)
        assert code_af == 0 and '&ge;80&nbsp;%' in html_af and '&ge;75&nbsp;%' not in html_af

    def test_regenerate_cli_validation_errors(self, project_db: Path, tmp_path: Path) -> None:
        rdb = tmp_path / 'db.db'
        init_results_db(rdb).close()
        bad_json = tmp_path / 'invalid.results.json'
        bad_json.write_text('{"run": {"project_name": "x"}}', encoding='utf-8')
        for args, match in (
            (['regenerate', '--results-db', str(rdb), '--run-id', '1', '--output', str(tmp_path / 'o')], '--project'),
            (['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(project_db)], '--output'),
            (['regenerate', '--results-db', str(rdb), '--run-id', '999', '--project', str(project_db), '--output', str(tmp_path / 'o')], '999'),
            (['regenerate', '--json', str(bad_json), '--project', str(project_db), '--output', str(tmp_path / 'o')], 'invalid results json'),
        ):
            r = runner.invoke(app, args)
            assert r.exit_code != 0
            assert match in strip_ansi(r.output + str(r.exception or '')).lower()

    def test_regenerate_mat_peptide_renders_parent_cds_in_plot(
        self, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        mp_db = build_project_db(
            tmp_path / 'mp.db', name='MatPeptide Project',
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
        rdb = tmp_path / 'results.db'
        _run_profile(mp_db, sample_vcf, sample_ref_fasta, rdb, tmp_path)
        out_dir = tmp_path / 'regen_mp'
        res = runner.invoke(app, ['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(mp_db), '--output', str(out_dir)])
        assert res.exit_code == 0, res.output
        m = re.search(r'data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)', list(out_dir.glob('*.html'))[0].read_text())
        assert m is not None and 'gag-pol' in base64.b64decode(m.group(1)).decode('utf-8')

    def test_regenerate_preserves_zero_hit_drugs_with_database_label(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        conn = sqlite3.connect(project_db)
        conn.row_factory = sqlite3.Row
        conn.execute("INSERT INTO drug (project_id, name) VALUES (1, 'OtherDrug')")
        did = conn.execute("SELECT id FROM drug WHERE name = 'OtherDrug'").fetchone()['id']
        conn.execute("INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation, phenotype) VALUES (1, ?, 10, 'A', 'V', 'resistant'), (1, ?, 20, 'A', 'V', 'sensitive')", (did, did))
        conn.execute('INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) VALUES (1, ?, ?)', ('drug_interpretation', json.dumps({'name': 'drug_interpretation', 'method': 'by_phenotype'})))
        conn.commit()
        conn.close()

        rdb = tmp_path / 'results.db'
        pout = _run_profile(project_db, sample_vcf, sample_ref_fasta, rdb, tmp_path, '--export', 'json')
        json_path = list(pout.glob('*.results.json'))[0]
        live_html = list(pout.glob('*.html'))[0].read_text()

        out_db, out_json = tmp_path / 'r_db', tmp_path / 'r_json'
        assert runner.invoke(app, ['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(project_db), '--output', str(out_db)]).exit_code == 0
        assert runner.invoke(app, ['regenerate', '--json', str(json_path), '--project', str(project_db), '--output', str(out_json)]).exit_code == 0

        for html in (live_html, list(out_db.glob('*.html'))[0].read_text(), list(out_json.glob('*.html'))[0].read_text()):
            assert 'TestDrug' in html and 'OtherDrug' in html and 'Drugs assessed as sensitive:' in html

    def test_regenerate_uses_resolved_drug_kind_labels(
        self, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        pdb = build_project_db(
            tmp_path / 'ab.db',
            name='ab-proj',
            references=[{
                'name': 'tiny_ref', 'accession': 'tiny_ref', 'length': len(TINY_REF_SEQ),
                'features': [{'name': 'gag', 'protein': 'Gag', 'start': 0, 'end': 87, 'strand': '+', 'nt_sequence': TINY_REF_SEQ[:87]}],
            }],
            rules=[{'drug': 'nirsevimab', 'drug_kind': 'antibody', 'position': 1, 'reference': 'K', 'mutation': 'E', 'phenotype': 'resistant'}],
            mark_has_rules=True,
        )
        rdb = tmp_path / 'results.db'
        pout = _run_profile(pdb, sample_vcf, sample_ref_fasta, rdb, tmp_path, '--export', 'json')
        out_db, out_json = _regenerate_both(rdb, list(pout.glob('*.results.json'))[0], pdb, tmp_path, prefix='regen_ab')

        for html in (list(out_db.glob('*.html'))[0].read_text(), list(out_json.glob('*.html'))[0].read_text()):
            assert 'data-tab="drug-information"' in html
            assert 'Antibody Information' in html
            assert '<h2 class="summary-tile-title">Antibody Interpretation</h2>' in html

    def test_regenerate_preserves_frechet_formula_frequency_and_bin(self, tmp_path: Path) -> None:
        gb = write_genbank(tmp_path / 'tiny.gb', [{'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ, 'features': [{'feature': 'gag', 'protein': 'Pol', 'start': 1, 'end': 87, 'strand': '+'}]}])
        rt = tmp_path / 'rules.tsv'
        rt.write_text('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\ngag\ttiny_ref\t1\tK\tE\t\tunknown\tmut_a\ngag\ttiny_ref\t2\tA\tT\t\tunknown\tmut_b\n')
        ft = tmp_path / 'formula.tsv'
        ft.write_text('group_id\tantiviral\texpression\tphenotype\nformula_1\tComboDrug\tmut_a AND mut_b\tresistant\n')
        pdb = tmp_path / 'proj.db'
        init_project(db_path=pdb, name='frechet-parity', genbank_paths=[gb], rules_tsv=rt, formula_rules_tsv=ft, additional_info=False)

        vcf = tmp_path / 'sample.vcf'
        vcf.write_text(textwrap.dedent("""\
            ##fileformat=VCFv4.2
            ##INFO=<ID=AF,Number=A,Type=Float,Description="AF">
            ##INFO=<ID=DP,Number=1,Type=Integer,Description="DP">
            #CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
            tiny_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500
            tiny_ref\t7\t.\tG\tA\t80\tPASS\tAF=0.30;DP=200
        """))
        rfa = tmp_path / 'ref.fasta'
        rfa.write_text(f'>{TINY_REF_NAME}\n{TINY_REF_SEQ}\n')
        rdb = tmp_path / 'results.db'
        pout = _run_profile(pdb, vcf, rfa, rdb, tmp_path, '--export', 'json')

        def _combo_row(html: str) -> str:
            rows = [r for r in re.findall(r'<tr[^>]*db-hit-row.*?</tr>', html, re.DOTALL) if 'combodrug' in r.lower()]
            assert len(rows) == 1
            return rows[0]

        live_row = _combo_row(list(pout.glob('*.html'))[0].read_text())
        assert re.search(r'db-hit-af--(\w+)', live_row).group(1) == 'intermediate'

        out_db, out_json = _regenerate_both(rdb, list(pout.glob('*.results.json'))[0], pdb, tmp_path)
        assert _combo_row(list(out_db.glob('*.html'))[0].read_text()) == live_row
        assert _combo_row(list(out_json.glob('*.html'))[0].read_text()) == live_row

    def test_regenerate_persisted_formula_hits_and_negative_strand_split_feature(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        # Persisted formula hits
        rdb = tmp_path / 'r1.db'
        rconn, pconn = init_results_db(rdb), open_project_db(project_db)
        ann = AnnotatedVariant(VariantCall('tiny_ref', 3, 'A', 'G', 0.95, 100), 'gag', 1, 'AAA', 'GAA', 'K', 'E', 'missense', af_bin='high')
        rs = ResistanceRuleSet(1, 'TestDrug', 1, 'resistant', group_name='combo_regen_test')
        rs.members = [
            ResistanceRuleSetMember(1, 1, 'gag', 1, 'tiny_ref', 1, 'K', 'E'),
            ResistanceRuleSetMember(2, 1, 'gag', 1, 'tiny_ref', 5, 'A', 'V'),
        ]
        save_run(rconn, project_db.resolve(), pconn, make_profiling_result(
            project_name='Test Project', reference_name='tiny_ref', sample_name='sample_combo', vcf_name='sample.vcf',
            total_variants=1, variants_in_cds=1, resistance_hits=0, annotations=[ann],
            formula_hits=[FormulaRuleHit(rs, [ann])],
        ))
        pconn.close()
        rconn.close()
        out1 = tmp_path / 'regen_combo'
        assert runner.invoke(app, ['regenerate', '--results-db', str(rdb), '--run-id', '1', '--project', str(project_db), '--output', str(out1)]).exit_code == 0
        assert 'TestDrug' in list(out1.glob('*.html'))[0].read_text()

        # Negative-strand split feature roundtrip
        sdb = _init_split_project(tmp_path, feature_name='split_neg', strand='-', segments=[(30, 48), (90, 108)], reference_aa='S', mutation_aa='A')
        rdb2 = tmp_path / 'r2.db'
        rconn2, pconn2 = init_results_db(rdb2), open_project_db(sdb)
        try:
            ref_row = pconn2.execute("SELECT id, length FROM reference WHERE name = 'tiny_ref'").fetchone()
            rules = load_rules(pconn2, int(ref_row['id']))
            assert len(load_features_for_reference(pconn2, int(ref_row['id']))[0].segments) == 2
            ann_s = AnnotatedVariant(VariantCall('tiny_ref', 95, 'G', 'C', 0.98, 400), 'split_neg', 1, 'AGC', 'GCC', 'S', 'A', 'missense', af_bin='high', rule_matches=rules)
            save_run(rconn2, sdb.resolve(), pconn2, make_profiling_result(
                project_name='split-test', reference_name='tiny_ref', reference_length_nt=int(ref_row['length'] or 0),
                sample_name='split-neg-sample', vcf_name='split-neg.vcf', total_variants=1, variants_in_cds=1, resistance_hits=1, annotations=[ann_s],
            ))
        finally:
            pconn2.close()
            rconn2.close()
        out2 = tmp_path / 'regen_split'
        assert runner.invoke(app, ['regenerate', '--results-db', str(rdb2), '--run-id', '1', '--project', str(sdb), '--output', str(out2)]).exit_code == 0
        html2 = list(out2.glob('*.html'))[0].read_text(encoding='utf-8')
        assert 'split_neg' in html2 and 'split-neg-sample' in html2

    def test_live_vs_regenerated_tsv_and_html_database_hits_preserve_user_coords_and_comments(
        self, tmp_path: Path,
    ) -> None:
        gb = write_genbank(tmp_path / 'tiny.gb', [{
            'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ,
            'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}],
        }])
        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text(textwrap.dedent("""\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\tcomment
            gag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\tmut_a\tSingle rule clinical comment
            gag\ttiny_ref\t3\tA\tT\tDrugA\tunknown\tmut_b\tMember B note
        """), encoding='utf-8')
        formula_tsv = tmp_path / 'formula.tsv'
        formula_tsv.write_text(textwrap.dedent("""\
            group_id\tantiviral\texpression\tphenotype\tcomment
            combo_1\tComboDrug\tmut_a AND mut_b\tresistant\tFormula clinical comment
        """), encoding='utf-8')
        pdb = tmp_path / 'proj.db'
        init_project(
            db_path=pdb, name='parity-test', genbank_paths=[gb],
            rules_tsv=rules_tsv, formula_rules_tsv=formula_tsv, additional_info=False,
        )

        # Prefix supplied reference with 15 bp so user-ref coordinates differ from internal coords.
        prefix = 'CCCCCCCCCCCCCCC'
        rfa = tmp_path / 'shifted_ref.fasta'
        rfa.write_text(f'>user_contig\n{prefix}{TINY_REF_SEQ}\n', encoding='utf-8')
        vcf = tmp_path / 'shifted.vcf'
        vcf.write_text(textwrap.dedent(f"""\
            ##fileformat=VCFv4.2
            ##INFO=<ID=AF,Number=A,Type=Float,Description="AF">
            ##INFO=<ID=DP,Number=1,Type=Integer,Description="DP">
            #CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
            user_contig\t{len(prefix) + 4}\t.\tA\tG\t100\tPASS\tAF=0.95;DP=500
            user_contig\t{len(prefix) + 7}\t.\tG\tA\t100\tPASS\tAF=0.90;DP=400
        """), encoding='utf-8')

        rdb = tmp_path / 'results.db'
        live_out = _run_profile(pdb, vcf, rfa, rdb, tmp_path, '--export', 'tsv', '--export', 'json', out_name='live')
        live_tsv = list(live_out.glob('*.results.tsv'))[0].read_text(encoding='utf-8')
        live_html = list(live_out.glob('*.report.html'))[0].read_text(encoding='utf-8')
        live_json = list(live_out.glob('*.results.json'))[0]

        assert 'A19G' in live_tsv and 'G22A' in live_tsv
        assert 'Single rule clinical comment' in live_html
        assert 'Formula clinical comment' in live_html

        def _db_hit_rows(html: str) -> list[str]:
            return re.findall(r'<tr[^>]*db-hit-row.*?</tr>', html, re.DOTALL)

        for out_dir in _regenerate_both(rdb, live_json, pdb, tmp_path, '--export', 'tsv'):
            regen_tsv = list(out_dir.glob('*.results.tsv'))[0].read_text(encoding='utf-8')
            regen_html = list(out_dir.glob('*.report.html'))[0].read_text(encoding='utf-8')
            assert regen_tsv == live_tsv
            assert 'Single rule clinical comment' in regen_html
            assert 'Formula clinical comment' in regen_html
            assert _db_hit_rows(regen_html) == _db_hit_rows(live_html)

    def test_respro_add_triggers_drift_warning_preserves_provenance_and_sync_refreshes_hash(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        rdb = tmp_path / 'results.db'
        live_out = _run_profile(
            project_db, sample_vcf, sample_ref_fasta, rdb, tmp_path, '--export', 'json', out_name='live',
        )
        live_json = list(live_out.glob('*.results.json'))[0]
        live_raw = live_json.read_text(encoding='utf-8')
        assert str(tmp_path) not in live_raw
        live_payload = json.loads(live_raw)
        orig_prov = live_payload['provenance']
        assert live_payload['run']['project_db_path'] == project_db.name
        assert set(orig_prov['inputs']) == {'vcf', 'ref_fasta'}
        assert orig_prov['inputs']['vcf']['filename'] == sample_vcf.name
        assert orig_prov['inputs']['ref_fasta']['filename'] == sample_ref_fasta.name

        pconn = open_project_db(project_db)
        uuid_before = project_fingerprint(pconn)
        hash_before = project_content_hash(pconn)
        pconn.close()
        assert orig_prov['project_content_hash'] == hash_before

        # Add a rule to the same project DB via `respro add` (UUID unchanged, content hash changes).
        extra_rules = tmp_path / 'extra_rules.tsv'
        extra_rules.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\n'
            'gag\ttiny_ref\t4\tR\tQ\tTestDrug\tresistant\n',
            encoding='utf-8',
        )
        r_add = runner.invoke(app, [
            'add', '--project', str(project_db), '--rules', str(extra_rules), '--no-additional-info',
        ])
        assert r_add.exit_code == 0, r_add.output

        pconn = open_project_db(project_db)
        assert project_fingerprint(pconn) == uuid_before
        hash_after = project_content_hash(pconn)
        pconn.close()
        assert hash_after != hash_before

        # Regenerate from DB and JSON both warn on content hash drift, proceed, and preserve provenance on re-export.
        for args, out_name in (
            (['--results-db', str(rdb), '--run-id', '1'], 'regen_db_drift'),
            (['--json', str(live_json)], 'regen_json_drift'),
        ):
            caplog.clear()
            out_dir = tmp_path / out_name
            with caplog.at_level(logging.WARNING, logger='respro'):
                res = runner.invoke(app, [
                    'regenerate', *args, '--project', str(project_db),
                    '--output', str(out_dir), '--export', 'json',
                ])
            assert res.exit_code == 0, res.output
            assert any('project_content_hash' in rec.message for rec in caplog.records)
            reexported = json.loads(list(out_dir.glob('*.results.json'))[0].read_text(encoding='utf-8'))
            assert reexported['provenance'] == orig_prov
            assert reexported['run']['project_db_path'] == project_db.name

        # Sync refreshes project_content_hash; subsequent regenerate emits no drift warning.
        r_sync = runner.invoke(app, ['manage', 'results', str(rdb), '--sync', str(project_db)])
        assert r_sync.exit_code == 0, r_sync.output

        rconn = open_results_db(rdb)
        synced_run, _ = load_run(rconn, 1)
        rconn.close()
        synced_prov = json.loads(synced_run['provenance_json'])
        assert synced_prov['project_content_hash'] == hash_after
        assert synced_prov['inputs'] == orig_prov['inputs']
        assert synced_prov['config_digest'] == orig_prov['config_digest']

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger='respro'):
            r_clean = runner.invoke(app, [
                'regenerate', '--results-db', str(rdb), '--run-id', '1',
                '--project', str(project_db), '--output', str(tmp_path / 'regen_post_sync'),
            ])
        assert r_clean.exit_code == 0, r_clean.output
        assert not any('project_content_hash' in rec.message for rec in caplog.records)


# ── `respro classify` ─────────────────────────────────────────────────────────

class TestClassify:
    def test_classify_append_replace_errors_and_html_export(
        self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        rdb = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, rdb, tmp_path)

        # Requires at least one value & rejects unknown run-id
        r_noval = runner.invoke(app, ['classify', '--results-db', str(rdb), '--run-id', '1', '--drug', 'Acyclovir'])
        assert r_noval.exit_code != 0
        r_badid = runner.invoke(app, ['classify', '--results-db', str(rdb), '--run-id', '999', '--drug', 'Acyclovir', '--phenotype', 'resistant'])
        assert r_badid.exit_code != 0 and '999' in (r_badid.output + str(r_badid.exception or ''))

        # Save then replace existing classification
        r1 = runner.invoke(app, ['classify', '--results-db', str(rdb), '--run-id', '1', '--drug', 'Acyclovir', '--phenotype', 'resistant', '--note', 'first', '--source', 'lab'])
        assert r1.exit_code == 0 and 'Classification saved for run #1' in r1.output
        r2 = runner.invoke(app, ['classify', '--results-db', str(rdb), '--run-id', '1', '--drug', 'Acyclovir', '--phenotype', 'sensitive', '--note', 'updated'])
        assert r2.exit_code == 0

        rconn = open_results_db(rdb)
        pconn = open_project_db(project_db)
        try:
            rows = load_classifications(rconn, 1)
            assert len(rows) == 1 and rows[0]['phenotype'] == 'sensitive' and rows[0]['note'] == 'updated'

            run_dict, vrows = load_run(rconn, 1)
            ref_row = pconn.execute('SELECT id, organism, length FROM reference WHERE name = ?', (run_dict['reference_name'],)).fetchone()
            anns = reconstruct_annotations(vrows)
            res_obj = make_profiling_result(
                project_name=run_dict['project_name'], organism=ref_row['organism'] or '',
                reference_name=run_dict['reference_name'], reference_length_nt=int(ref_row['length'] or 0),
                sample_name=run_dict.get('sample_name', ''), vcf_name=run_dict['vcf_path'],
                run_timestamp=run_dict.get('created_at', ''), total_variants=run_dict.get('total_variants', 0),
                variants_in_cds=run_dict.get('variants_in_cds', 0), resistance_hits=run_dict.get('resistance_hits', 0),
                annotations=anns, formula_hits=reconstruct_formula_rule_hits(load_formula_rule_hits(rconn, 1), anns),
                coverage_gaps=load_coverage_gaps(rconn, 1), sample_classifications=rows,
            )
            out_dir = tmp_path / 'classified_html'
            rules = load_rules(pconn, int(ref_row['id']))
            outputs = export_results(
                res_obj, out_dir, features=load_features_for_reference(pconn, int(ref_row['id'])),
                rule_feature_names={r.feature_name for r in rules}, project_conn=pconn, rules=rules,
                output_html_path=out_dir / 'sample.report.html',
            )
            assert 'html' in outputs
            html = outputs['html'].read_text()
            assert 'Report:' in html and 'resistance profile' in html
        finally:
            rconn.close()
            pconn.close()


class TestUnconfirmedFormulaRegenerateAndSyncParity:
    """Live, DB-regenerated, JSON-regenerated, and post-sync reports preserve unconfirmed hits identically."""

    def test_live_regenerate_and_sync_preserve_unconfirmed_formula_hit_and_isolation(
        self, tmp_path: Path,
    ) -> None:
        from respro.cli.init import init_project
        from tests.conftest import TINY_REF_SEQ, write_genbank

        gb = tmp_path / 'tiny.gb'
        write_genbank(gb, [{
            'id': 'tiny_ref',
            'accession': 'tiny_ref',
            'sequence': TINY_REF_SEQ,
            'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}],
        }])
        # Two formula-only members at codon 2 (K->E, pos 4 A->G) and codon 3 (A->V, pos 8 C->T)
        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\n'
            'gag\ttiny_ref\t2\tK\tE\t\tunknown\tM1\n'
            'gag\ttiny_ref\t3\tA\tV\t\tunknown\tM2\n',
            encoding='utf-8',
        )
        formula_tsv = tmp_path / 'formula.tsv'
        formula_tsv.write_text(
            'group_id\tantiviral\texpression\tphenotype\tcomment\n'
            'combo_g1\tComboDrug\t(M1 AND M2)\tresistant\tNeeds phasing confirmation\n',
            encoding='utf-8',
        )
        db = tmp_path / 'project.db'
        init_project(
            db_path=db, name='combo-parity', genbank_paths=[gb],
            rules_tsv=rules_tsv, formula_rules_tsv=formula_tsv, additional_info=False,
        )

        ref_fa = tmp_path / 'ref.fasta'
        ref_fa.write_text(f'>tiny_ref\n{TINY_REF_SEQ}\n', encoding='utf-8')
        # Codon 2: AAA (pos 4..6) -> GAA (pos 4 A->G) at AF=0.50
        # Codon 3: GCT (pos 7..9) -> GTT (pos 8 C->T) at AF=0.50 -> L=0, U=0.5, F=0 -> unconfirmed!
        vcf = tmp_path / 'sample.vcf'
        vcf.write_text(
            '##fileformat=VCFv4.2\n'
            '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">\n'
            '##INFO=<ID=DP,Number=1,Type=Integer,Description="Read Depth">\n'
            '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
            'tiny_ref\t4\t.\tA\tG\t100\tPASS\tAF=0.50;DP=200\n'
            'tiny_ref\t8\t.\tC\tT\t100\tPASS\tAF=0.50;DP=200\n',
            encoding='utf-8',
        )

        rdb = tmp_path / 'results.db'
        live_dir = tmp_path / 'live'
        live_res = runner.invoke(app, [
            'vcf', '--project', str(db), '--vcf', str(vcf), '--ref-fasta', str(ref_fa),
            '--results-db', str(rdb), '--output', str(live_dir),
            '--export', 'json', '--min-af', '0.01', '--min-depth', '0',
        ])
        assert live_res.exit_code == 0, live_res.output

        live_html = (live_dir / 'sample.report.html').read_text(encoding='utf-8')
        live_json = live_dir / 'sample.results.json'

        assert 'No mutations found in database' in live_html
        assert 'data-status-value="Unconfirmed"' in live_html
        assert 'Needs phasing confirmation' in live_html

        def _regen(extra_args: list[str], name: str) -> str:
            out_dir = tmp_path / name
            res = runner.invoke(app, ['regenerate', *extra_args, '--project', str(db), '--output', str(out_dir)])
            assert res.exit_code == 0, res.output
            return (out_dir / 'sample.report.html').read_text(encoding='utf-8')

        regen_db_html = _regen(['--results-db', str(rdb), '--run-id', '1'], 'regen_db')
        regen_json_html = _regen(['--json', str(live_json)], 'regen_json')

        r_sync = runner.invoke(app, ['manage', 'results', str(rdb), '--sync', str(db)])
        assert r_sync.exit_code == 0, r_sync.output
        regen_sync_html = _regen(['--results-db', str(rdb), '--run-id', '1'], 'regen_sync')

        def _db_tab(html: str) -> str:
            return html.split('<div id="tab-database-hits"', 1)[1].split('<div id="tab-similarity', 1)[0]

        assert _db_tab(regen_db_html) == _db_tab(live_html)
        assert _db_tab(regen_json_html) == _db_tab(live_html)
        assert _db_tab(regen_sync_html) == _db_tab(live_html)
