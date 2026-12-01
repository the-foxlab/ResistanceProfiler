"""
Tests for CLI commands (regenerate, classify) and manage database/results flows.
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import textwrap
import uuid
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
    reconstruct_annotations,
    reconstruct_formula_rule_hits,
    save_run,
)
from respro.db.rules_queries import load_rules
from respro.db.schema import create_schema, init_results_db, open_project_db, open_results_db
from respro.report.non_html_exports import export_results
from tests.conftest import TINY_REF_NAME, TINY_REF_SEQ, make_profiling_result, write_genbank


def _strip_ansi(text: str) -> str:
    """Return text with ANSI escape sequences removed."""
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


def _init_split_project(
    tmp_path: Path,
    *,
    feature_name: str,
    strand: str,
    segments: list[tuple[int, int]],
    reference_aa: str,
    mutation_aa: str,
) -> Path:
    gb_path = tmp_path / f'{feature_name}.gb'
    record = SeqRecord(Seq('GCT' * 120), id='tiny_ref', name='tiny_ref', description='')
    record.annotations['molecule_type'] = 'DNA'
    record.annotations['accessions'] = ['tiny_ref']
    record.features = [
        SeqFeature(
            CompoundLocation(
                [
                    FeatureLocation(start, end, strand=1 if strand == '+' else -1)
                    for start, end in segments
                ]
            ),
            type='CDS',
            qualifiers={
                'gene': [feature_name],
                'product': ['DNA polymerase'],
                'codon_start': ['1'],
            },
        )
    ]
    with open(gb_path, 'w') as handle:
        SeqIO.write([record], handle, 'genbank')

    rules_tsv = tmp_path / f'{feature_name}.tsv'
    rules_tsv.write_text(
        textwrap.dedent(
            f'''\
            feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype
            {feature_name}\ttiny_ref\t2\t{reference_aa}\t{mutation_aa}\tDrugA\tresistant
            '''
        ),
        encoding='utf-8',
    )

    db_path = tmp_path / f'{feature_name}.db'
    init_project(
        db_path=db_path,
        name='split-test',
        genbank_paths=[gb_path],
        rules_tsv=rules_tsv,
        additional_info=False,
    )
    return db_path


def _run_profile(project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, results_db: Path, tmp_path: Path) -> None:
    """Helper: run vcf with --results-db and assert success."""
    result = CliRunner().invoke(app, [
        'vcf',
        '--project', str(project_db),
        '--vcf', str(sample_vcf),
        '--ref-fasta', str(sample_ref_fasta),
        '--results-db', str(results_db),
        '--output', str(tmp_path / 'profile_out'),
        '--min-af', '0.01',
        '--min-depth', '0',
    ])
    assert result.exit_code == 0, result.output


class TestExploreRuns:
    def test_explore_shows_stored_runs(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        result = CliRunner().invoke(app, [
            'manage', 'results', str(results_db), '--list',
        ])

        assert result.exit_code == 0, result.output
        assert '1' in result.output
        assert 'tiny_ref' in result.output
        assert 'Status' not in result.output
        assert 'stale' not in result.output.lower()

    def test_explore_empty_db_reports_no_results(self, tmp_path: Path) -> None:
        results_db = tmp_path / 'empty.db'
        conn = init_results_db(results_db)
        conn.close()

        result = CliRunner().invoke(app, [
            'manage', 'results', str(results_db), '--list',
        ])

        assert result.exit_code == 0, result.output
        assert 'No stored results found' in result.output

    def test_explore_missing_result_db_is_an_error(self, tmp_path: Path) -> None:
        result = CliRunner().invoke(app, [
            'manage', 'results', str(tmp_path / 'nonexistent.db'), '--list',
        ])

        assert result.exit_code != 0

    def test_explore_no_flag_is_an_error(self, tmp_path: Path) -> None:
        result = CliRunner().invoke(app, ['manage'])

        assert result.exit_code != 0

    def test_explore_info_shows_non_empty_project_metadata(self, project_db: Path) -> None:
        conn = open_project_db(project_db)
        conn.execute(
            "UPDATE project SET name = ?, uuid = ?, metadata_maintainers = ?, metadata_contact = ?, "
            "metadata_license = ?, metadata_website = '' WHERE id = 1",
            (
                'Metadata Test DB',
                '123e4567-e89b-12d3-a456-426614174000',
                'Alice; Bob',
                'team@example.org',
                'MIT',
            ),
        )
        conn.commit()
        conn.close()

        result = CliRunner().invoke(app, ['manage', 'database', str(project_db), '--info'])

        assert result.exit_code == 0, result.output
        assert 'Metadata Test DB' in result.output
        assert '123e4567-e89b-12d3-a456-426614174000' in result.output
        assert 'Alice; Bob' in result.output
        assert 'team@example.org' in result.output
        assert 'MIT' in result.output
        assert 'Website' not in result.output

    def test_explore_runs_delete_removes_run(self, project_db: Path, sample_vcf: Path, sample_ref_fasta: Path, tmp_path: Path) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        delete_result = CliRunner().invoke(
            app,
            ['manage', 'results', str(results_db), '--delete', '1', '--force'],
        )
        assert delete_result.exit_code == 0, delete_result.output
        assert 'Deleted run 1' in delete_result.output

        list_result = CliRunner().invoke(app, ['manage', 'results', str(results_db), '--list'])
        assert list_result.exit_code == 0, list_result.output
        assert 'No stored results found' in list_result.output


class TestRegenerate:
    @pytest.fixture()
    def mat_peptide_project_db(self, tmp_path: Path) -> Path:
        """Project DB shaped like stanford-hiv: rules on a mat_peptide, ruleless parent CDS."""
        db_path = tmp_path / 'mat_peptide_project.db'
        conn = create_schema(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            'INSERT INTO project (name, schema_version, uuid) VALUES (?, ?, ?)',
            ('MatPeptide Project', 6, str(uuid.uuid4())),
        )
        conn.execute(
            'INSERT INTO reference (project_id, name, length) VALUES (?, ?, ?)',
            (1, TINY_REF_NAME, len(TINY_REF_SEQ)),
        )
        conn.execute(
            'INSERT INTO feature (reference_id, name, protein, start, end, strand, '
            'nt_sequence, feature_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (1, 'gag-pol', 'GagPol', 0, 87, '+', TINY_REF_SEQ, 'CDS'),
        )
        conn.execute(
            'INSERT INTO feature (reference_id, name, protein, start, end, strand, '
            'nt_sequence, feature_type, parent_feature_name) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (1, 'prot', 'Prot', 0, 87, '+', TINY_REF_SEQ, 'mat_peptide', 'gag-pol'),
        )
        conn.execute(
            'INSERT INTO drug (project_id, name) VALUES (?, ?)',
            (1, 'TestDrug'),
        )
        conn.execute(
            'INSERT INTO resistance_rule '
            '(feature_id, drug_id, position, reference, mutation, phenotype) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (2, 1, 1, 'K', 'E', 'resistant'),
        )
        conn.execute('UPDATE feature SET has_rules = 1 WHERE id = 2')
        conn.commit()
        conn.close()
        return db_path

    def test_regenerate_mat_peptide_run_renders_plot_with_parent_cds(
        self, mat_peptide_project_db: Path, sample_vcf: Path,
        sample_ref_fasta: Path, tmp_path: Path,
    ) -> None:
        """Regenerating a stored run must plot the ruleless parent CDS (stanford-hiv)."""
        results_db = tmp_path / 'results.db'
        _run_profile(mat_peptide_project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        out_dir = tmp_path / 'regenerated_mp'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(mat_peptide_project_db),
            '--output', str(out_dir),
        ])

        assert result.exit_code == 0, result.output
        html = list(out_dir.glob('*.html'))[0].read_text()
        match = re.search(r'data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)', html)
        assert match is not None, 'regenerated report must embed the plot SVG'
        svg = base64.b64decode(match.group(1)).decode('utf-8')
        assert 'gag-pol' in svg

    def test_regenerate_generates_html_report(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        out_dir = tmp_path / 'regenerated'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(out_dir),
        ])

        assert result.exit_code == 0, result.output
        assert 'Regenerated run #1' in result.output
        html_files = list(out_dir.glob('*.html'))
        assert len(html_files) == 1
        assert 'resistance profile' in html_files[0].read_text()

    def test_regenerate_vcf_report_shows_user_ref_column(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        """A regenerated VCF run shows the NT change user reference column."""
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        out_dir = tmp_path / 'regenerated_vcf'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(out_dir),
        ])
        assert result.exit_code == 0, result.output
        html = list(out_dir.glob('*.html'))[0].read_text()
        assert 'NT change stored reference' in html
        assert '<th>NT change user reference</th>' in html

    def test_regenerate_fasta_report_hides_user_ref_column(
        self,
        project_db: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        """A regenerated FASTA run hides the NT change user reference column.

        Uses a consensus query with one SNP so the All Mutations table is
        non-empty and the column-header assertion is meaningful.
        """
        from tests.conftest import TINY_REF_SEQ

        query_seq = list(TINY_REF_SEQ)
        query_seq[4] = 'G' if query_seq[4] != 'G' else 'C'
        query_fasta = tmp_path / 'query.fasta'
        query_fasta.write_text(f'>tiny_ref\n{"".join(query_seq)}\n')

        results_db = tmp_path / 'results.db'
        run_result = CliRunner().invoke(app, [
            'fasta',
            '--project', str(project_db),
            '--fasta', str(query_fasta),
            '--results-db', str(results_db),
            '--output', str(tmp_path / 'fasta_out'),
        ])
        assert run_result.exit_code == 0, run_result.output

        out_dir = tmp_path / 'regenerated_fasta'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(out_dir),
        ])
        assert result.exit_code == 0, result.output
        html = list(out_dir.glob('*.html'))[0].read_text()
        # The All Mutations table must be non-empty (the SNP produced a row).
        assert 'class="mutation-table"' in html
        assert 'NT change stored reference' in html
        assert '<th>NT change user reference</th>' not in html

    def test_regenerate_missing_project_flag_is_an_error(self, tmp_path: Path) -> None:
        results_db = tmp_path / 'db.db'
        conn = init_results_db(results_db)
        conn.close()

        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--output', str(tmp_path / 'out'),
        ])

        assert result.exit_code != 0
        assert '--project' in _strip_ansi(result.output)

    def test_regenerate_missing_out_flag_is_an_error(
        self,
        project_db: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'db.db'
        conn = init_results_db(results_db)
        conn.close()

        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
        ])

        assert result.exit_code != 0
        assert '--output' in _strip_ansi(result.output)

    def test_regenerate_unknown_run_id_raises_error(
        self,
        project_db: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'db.db'
        conn = init_results_db(results_db)
        conn.close()

        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '999',
            '--project', str(project_db),
            '--output', str(tmp_path / 'out'),
        ])

        assert result.exit_code != 0
        assert '999' in (result.output + str(result.exception or ''))

    def test_regenerate_fingerprint_mismatch_raises_error(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        # Tamper with the stored fingerprint so it no longer matches.
        conn = sqlite3.connect(results_db)
        conn.execute("UPDATE run SET project_fingerprint = 'deadbeef' WHERE id = 1")
        conn.commit()
        conn.close()

        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(tmp_path / 'out'),
        ])

        assert result.exit_code != 0
        assert 'uuid mismatch' in (result.output + str(result.exception or '')).lower()

    def test_regenerate_from_json_generates_html_report(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        profile_out = tmp_path / 'profile_out'
        results_db = tmp_path / 'results.db'
        profile_result = CliRunner().invoke(app, [
            'vcf',
            '--project', str(project_db),
            '--vcf', str(sample_vcf),
            '--ref-fasta', str(sample_ref_fasta),
            '--results-db', str(results_db),
            '--output', str(profile_out),
            '--min-af', '0.01',
            '--min-depth', '0',
            '--export', 'json',
        ])
        assert profile_result.exit_code == 0, profile_result.output

        json_files = list(profile_out.glob('*.results.json'))
        assert len(json_files) == 1

        out_dir = tmp_path / 'regenerated_from_json'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--json', str(json_files[0]),
            '--project', str(project_db),
            '--output', str(out_dir),
            '--export', 'pdf',
        ])

        assert result.exit_code == 0, result.output
        html_files = list(out_dir.glob('*.html'))
        pdf_files = list(out_dir.glob('*.report.pdf'))
        assert len(html_files) == 1
        assert len(pdf_files) == 1

    def test_regenerate_from_json_generates_pdf_report(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        profile_out = tmp_path / 'profile_out_pdf'
        results_db = tmp_path / 'results_pdf.db'
        profile_result = CliRunner().invoke(app, [
            'vcf',
            '--project', str(project_db),
            '--vcf', str(sample_vcf),
            '--ref-fasta', str(sample_ref_fasta),
            '--results-db', str(results_db),
            '--output', str(profile_out),
            '--min-af', '0.01',
            '--min-depth', '0',
            '--export', 'json',
        ])
        assert profile_result.exit_code == 0, profile_result.output

        json_files = list(profile_out.glob('*.results.json'))
        assert len(json_files) == 1

        out_dir = tmp_path / 'regenerated_from_json_pdf'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--json', str(json_files[0]),
            '--project', str(project_db),
            '--output', str(out_dir),
            '--export', 'pdf',
        ])

        assert result.exit_code == 0, result.output
        pdf_files = list(out_dir.glob('*.report.pdf'))
        assert len(pdf_files) == 1

    def test_regenerate_preserves_zero_hit_drugs_with_database_label(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        """A zero-hit drug with a database tier-1 label must survive regenerate
        from both the results DB and the JSON export, assessed with that label.

        Regression: ``regenerate`` previously rebuilt the profiling result with
        ``feature_matches=[]``, which starved the drug-interpretation table's
        in-scope drug set (populated from the project DB via
        ``WHERE f.name IN (profiled_features)``). Zero-hit drugs were dropped
        from the regenerated Summary tab and PDF. The fix persists the profiled
        feature names in the results DB (``profiled_feature`` table) and the
        JSON export, and ``regenerate`` synthesises ``FeatureMatch`` shells
        from them so the in-scope drug set is restored.
        """
        # Extend the project DB: add a second drug with rules for the same
        # feature (gag) at codon positions the sample VCF does not hit, so the
        # drug has zero hits. Its rank-1 (tier-1) rule says 'sensitive', so the
        # zero-hit drug must be assessed 'sensitive' — the database-derived
        # tier-1 label, not a hard-coded constant. Also add a by_phenotype
        # drug_interpretation config so assessments are computed.
        conn = sqlite3.connect(project_db)
        conn.row_factory = sqlite3.Row
        conn.execute("INSERT INTO drug (project_id, name) VALUES (?, ?)", (1, 'OtherDrug'))
        other_drug_id = conn.execute(
            "SELECT id FROM drug WHERE name = 'OtherDrug'"
        ).fetchone()['id']
        # Positions 10 and 20 (0-based AA) — well beyond the single hit at codon 1.
        conn.execute(
            'INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation, phenotype) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (1, other_drug_id, 10, 'A', 'V', 'resistant'),
        )
        conn.execute(
            'INSERT INTO resistance_rule (feature_id, drug_id, position, reference, mutation, phenotype) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (1, other_drug_id, 20, 'A', 'V', 'sensitive'),
        )
        conn.execute(
            'INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) VALUES (?, ?, ?)',
            (1, 'drug_interpretation', json.dumps({'name': 'drug_interpretation', 'method': 'by_phenotype'})),
        )
        conn.commit()
        conn.close()

        # Live profile with both results DB and JSON export.
        profile_out = tmp_path / 'profile_out'
        results_db = tmp_path / 'results.db'
        profile_result = CliRunner().invoke(app, [
            'vcf',
            '--project', str(project_db),
            '--vcf', str(sample_vcf),
            '--ref-fasta', str(sample_ref_fasta),
            '--results-db', str(results_db),
            '--output', str(profile_out),
            '--min-af', '0.01',
            '--min-depth', '0',
            '--export', 'json',
        ])
        assert profile_result.exit_code == 0, profile_result.output

        # The live report must include both drugs; the zero-hit drug is
        # assessed with its database tier-1 label and surfaces in the
        # narrative list section.
        live_html = list(profile_out.glob('*.html'))[0].read_text()
        assert 'TestDrug' in live_html
        assert 'OtherDrug' in live_html
        assert 'Drugs assessed as sensitive:' in live_html

        # Regenerate from the results DB.
        regen_db_dir = tmp_path / 'regen_db'
        regen_db_result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(regen_db_dir),
        ])
        assert regen_db_result.exit_code == 0, regen_db_result.output
        regen_db_html = list(regen_db_dir.glob('*.html'))[0].read_text()
        assert 'TestDrug' in regen_db_html
        assert 'OtherDrug' in regen_db_html
        assert 'Drugs assessed as sensitive:' in regen_db_html

        # Regenerate from the JSON export.
        json_files = list(profile_out.glob('*.results.json'))
        assert len(json_files) == 1
        regen_json_dir = tmp_path / 'regen_json'
        regen_json_result = CliRunner().invoke(app, [
            'regenerate',
            '--json', str(json_files[0]),
            '--project', str(project_db),
            '--output', str(regen_json_dir),
        ])
        assert regen_json_result.exit_code == 0, regen_json_result.output
        regen_json_html = list(regen_json_dir.glob('*.html'))[0].read_text()
        assert 'TestDrug' in regen_json_html
        assert 'OtherDrug' in regen_json_html
        assert 'Drugs assessed as sensitive:' in regen_json_html


    def test_regenerate_preserves_frechet_formula_frequency_and_bin(
        self,
        tmp_path: Path,
    ) -> None:
        """Regenerated reports reproduce the live Database Hits row's Fréchet
        frequency + AF bin for a formula hit — including a sub-'high' bin.

        The live path computes frechet_lower at match time; regenerate must
        recover it from the persisted hit_json (results DB / JSON export),
        never from a cache, so the rendered frequency chip and bin are
        bit-identical to the live report.
        """
        import re as _re

        # Project: two member rules on gag (formula components) plus a formula
        # rule over them. Codon 1 K->E (member A, af=0.95), codon 2 A->T
        # (member B, af=0.30). AND bound: lower = 0.95+0.30-1 = 0.25,
        # ff = 0.25/0.30 = 0.833 >= 2/3 -> fires with frechet_lower = 0.25
        # ('intermediate' bin, not 'high').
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
                feature\treference_identifier\tposition\treference\tmutation\tphenotype\tmember_id
                gag\ttiny_ref\t1\tK\tE\tunknown\tmut_a
                gag\ttiny_ref\t2\tA\tT\tunknown\tmut_b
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
            name='frechet-parity',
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

        # Live profile with both results DB and JSON export.
        profile_out = tmp_path / 'profile_out'
        results_db = tmp_path / 'results.db'
        profile_result = CliRunner().invoke(app, [
            'vcf',
            '--project', str(project_db),
            '--vcf', str(vcf_path),
            '--ref-fasta', str(ref_fasta),
            '--results-db', str(results_db),
            '--output', str(profile_out),
            '--min-af', '0.01',
            '--min-depth', '0',
            '--export', 'json',
        ])
        assert profile_result.exit_code == 0, profile_result.output
        live_html = list(profile_out.glob('*.html'))[0].read_text()

        def _formula_db_hit_row(html: str) -> str:
            """Extract the Database Hits row for the formula drug."""
            rows = _re.findall(r'<tr[^>]*db-hit-row.*?</tr>', html, _re.DOTALL)
            combo_rows = [r for r in rows if 'combodrug' in r.lower()]
            assert len(combo_rows) == 1, f'expected 1 ComboDrug row, got {len(combo_rows)}'
            return combo_rows[0]

        live_row = _formula_db_hit_row(live_html)
        # The formula hit must fire with a sub-'high' bin (0.25 -> intermediate).
        live_bin = _re.search(r'db-hit-af--(\w+)', live_row).group(1)
        assert live_bin == 'intermediate', live_bin

        # Regenerate from the results DB.
        regen_db_dir = tmp_path / 'regen_db'
        regen_db_result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(regen_db_dir),
        ])
        assert regen_db_result.exit_code == 0, regen_db_result.output
        regen_db_html = list(regen_db_dir.glob('*.html'))[0].read_text()
        regen_db_row = _formula_db_hit_row(regen_db_html)
        # The full row (frequency chip + bin + metrics) is bit-identical.
        assert regen_db_row == live_row

        # Regenerate from the JSON export.
        json_files = list(profile_out.glob('*.results.json'))
        assert len(json_files) == 1
        regen_json_dir = tmp_path / 'regen_json'
        regen_json_result = CliRunner().invoke(app, [
            'regenerate',
            '--json', str(json_files[0]),
            '--project', str(project_db),
            '--output', str(regen_json_dir),
        ])
        assert regen_json_result.exit_code == 0, regen_json_result.output
        regen_json_html = list(regen_json_dir.glob('*.html'))[0].read_text()
        regen_json_row = _formula_db_hit_row(regen_json_html)
        assert regen_json_row == live_row

    def test_regenerate_from_json_rejects_invalid_json(
        self,
        project_db: Path,
        tmp_path: Path,
    ) -> None:
        invalid_json = tmp_path / 'invalid.results.json'
        invalid_json.write_text('{"run": {"project_name": "x"}}', encoding='utf-8')

        result = CliRunner().invoke(app, [
            'regenerate',
            '--json', str(invalid_json),
            '--project', str(project_db),
            '--output', str(tmp_path / 'out'),
        ])

        assert result.exit_code != 0
        assert 'invalid results json' in (result.output + str(result.exception or '')).lower()

    def test_regenerate_from_json_uuid_mismatch_raises_error(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        profile_out = tmp_path / 'profile_out'
        results_db = tmp_path / 'results.db'
        profile_result = CliRunner().invoke(app, [
            'vcf',
            '--project', str(project_db),
            '--vcf', str(sample_vcf),
            '--ref-fasta', str(sample_ref_fasta),
            '--results-db', str(results_db),
            '--output', str(profile_out),
            '--min-af', '0.01',
            '--min-depth', '0',
            '--export', 'json',
        ])
        assert profile_result.exit_code == 0, profile_result.output

        json_path = list(profile_out.glob('*.results.json'))[0]
        payload = json.loads(json_path.read_text(encoding='utf-8'))
        payload['run']['project_fingerprint'] = 'not-the-active-uuid'
        tampered_path = tmp_path / 'tampered.results.json'
        tampered_path.write_text(json.dumps(payload), encoding='utf-8')

        result = CliRunner().invoke(app, [
            'regenerate',
            '--json', str(tampered_path),
            '--project', str(project_db),
            '--output', str(tmp_path / 'out'),
        ])

        assert result.exit_code != 0
        output_lower = (result.output + str(result.exception or '')).lower()
        assert 'uuid mismatch' in output_lower
        assert 'database updates currently do not allow' in output_lower

    def test_regenerate_restores_persisted_formula_rule_hits(
        self,
        project_db: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        results_conn = init_results_db(results_db)
        project_conn = open_project_db(project_db)

        variant = VariantCall(chrom='tiny_ref', pos=3, ref='A', alt='G', allele_freq=0.95, depth=100)
        ann = AnnotatedVariant(
            variant=variant,
            feature_name='gag',
            codon_pos=1,
            ref_codon='AAA',
            alt_codon='GAA',
            ref_aa='K',
            alt_aa='E',
            consequence='missense',
            af_bin='high',
        )
        rule_set = ResistanceRuleSet(
            id=1,
            drug_name='TestDrug',
            drug_id=1,
            phenotype='resistant',
            group_name='combo_regen_test',
        )
        rule_set.members = [
            ResistanceRuleSetMember(
                id=1,
                rule_set_id=1,
                feature_name='gag',
                feature_id=1,
                reference_identifier='tiny_ref',
                position=1,
                reference='K',
                mutation='E',
            ),
            ResistanceRuleSetMember(
                id=2,
                rule_set_id=1,
                feature_name='gag',
                feature_id=1,
                reference_identifier='tiny_ref',
                position=5,
                reference='A',
                mutation='V',
            ),
        ]
        result_obj = make_profiling_result(
            project_name='Test Project',
            reference_name='tiny_ref',
            sample_name='sample_combo',
            vcf_name='sample.vcf',
            total_variants=1,
            variants_in_cds=1,
            resistance_hits=0,
            annotations=[ann],
            formula_hits=[FormulaRuleHit(rule_set=rule_set, matched_variants=[ann])],
        )
        save_run(results_conn, project_db.resolve(), project_conn, result_obj)
        project_conn.close()
        results_conn.close()

        out_dir = tmp_path / 'regenerated_combo'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(out_dir),
        ])

        assert result.exit_code == 0, result.output
        html_files = list(out_dir.glob('*.html'))
        assert len(html_files) == 1
        html = html_files[0].read_text()
        assert 'TestDrug' in html

    def test_regenerate_handles_negative_strand_split_feature_roundtrip(self, tmp_path: Path) -> None:
        project_db = _init_split_project(
            tmp_path,
            feature_name='split_neg',
            strand='-',
            segments=[(30, 48), (90, 108)],
            reference_aa='S',
            mutation_aa='A',
        )
        results_db = tmp_path / 'results.db'
        results_conn = init_results_db(results_db)
        project_conn = open_project_db(project_db)

        try:
            ref_row = project_conn.execute(
                'SELECT id, length FROM reference WHERE name = ?',
                ('tiny_ref',),
            ).fetchone()
            assert ref_row is not None

            rules = load_rules(project_conn, int(ref_row['id']))
            features = load_features_for_reference(project_conn, int(ref_row['id']))
            assert len(features) == 1
            assert len(features[0].segments) == 2

            ann = AnnotatedVariant(
                variant=VariantCall(
                    chrom='tiny_ref',
                    pos=95,
                    ref='G',
                    alt='C',
                    allele_freq=0.98,
                    depth=400,
                ),
                feature_name='split_neg',
                codon_pos=1,
                ref_codon='AGC',
                alt_codon='GCC',
                ref_aa='S',
                alt_aa='A',
                consequence='missense',
                af_bin='high',
                rule_matches=rules,
            )
            save_run(
                results_conn,
                project_db.resolve(),
                project_conn,
                make_profiling_result(
                    project_name='split-test',
                    reference_name='tiny_ref',
                    reference_length_nt=int(ref_row['length'] or 0),
                    sample_name='split-neg-sample',
                    vcf_name='split-neg.vcf',
                    total_variants=1,
                    variants_in_cds=1,
                    resistance_hits=1,
                    annotations=[ann],
                ),
            )
        finally:
            project_conn.close()
            results_conn.close()

        out_dir = tmp_path / 'regenerated_split_neg'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(out_dir),
        ])

        assert result.exit_code == 0, result.output
        html_files = list(out_dir.glob('*.html'))
        assert len(html_files) == 1
        html = html_files[0].read_text(encoding='utf-8')
        assert 'split_neg' in html
        assert 'split-neg-sample' in html

    def test_regenerate_surfaces_manual_classifications_in_html(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        classify_result = CliRunner().invoke(app, [
            'classify',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--drug', 'Acyclovir',
            '--phenotype', 'resistant',
            '--note', 'manual review',
            '--source', 'lab report',
        ])
        assert classify_result.exit_code == 0, classify_result.output

        results_conn = open_results_db(results_db)
        run_dict, variant_rows = load_run(results_conn, 1)
        coverage_gaps = load_coverage_gaps(results_conn, 1)
        combo_rows = load_formula_rule_hits(results_conn, 1)
        sample_classifications = load_classifications(results_conn, 1)

        project_conn = open_project_db(project_db)
        ref_row = project_conn.execute(
            'SELECT id, organism, length FROM reference WHERE name = ?',
            (run_dict['reference_name'],),
        ).fetchone()
        assert ref_row is not None

        annotations = reconstruct_annotations(variant_rows)
        formula_hits = reconstruct_formula_rule_hits(combo_rows, annotations)
        profiling_result = make_profiling_result(
            project_name=run_dict['project_name'],
            organism=ref_row['organism'] or '',
            reference_name=run_dict['reference_name'],
            reference_length_nt=int(ref_row['length'] or 0),
            sample_name=run_dict.get('sample_name', ''),
            vcf_name=run_dict['vcf_path'],
            run_timestamp=run_dict.get('created_at', ''),
            total_variants=run_dict.get('total_variants', 0),
            variants_in_cds=run_dict.get('variants_in_cds', 0),
            resistance_hits=run_dict.get('resistance_hits', 0),
            annotations=annotations,
            formula_hits=formula_hits,
            coverage_gaps=coverage_gaps,
            sample_classifications=sample_classifications,
        )

        out_dir = tmp_path / 'regenerated_with_classification'
        rules = load_rules(project_conn, int(ref_row['id']))
        features = load_features_for_reference(project_conn, int(ref_row['id']))
        outputs = export_results(
            profiling_result,
            out_dir,
            features=features,
            rule_feature_names={rule.feature_name for rule in rules},
            project_conn=project_conn,
            rules=rules,
            output_html_path=out_dir / 'sample.report.html',
        )
        results_conn.close()
        project_conn.close()

        assert 'html' in outputs

        html_files = list(out_dir.glob('*.html'))
        assert len(html_files) == 1
        html = html_files[0].read_text()
        assert 'Report:' in html
        assert 'resistance profile' in html


class TestClassify:
    def test_classify_appends_row(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        result = CliRunner().invoke(app, [
            'classify',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--phenotype', 'resistant',
            '--drug', 'Acyclovir',
            '--note', 'manual review',
        ])

        assert result.exit_code == 0, result.output
        assert 'Classification saved for run #1' in result.output

    def test_classify_requires_at_least_one_value(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        result = CliRunner().invoke(app, [
            'classify',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--drug', 'Acyclovir',
        ])

        assert result.exit_code != 0
        assert 'at least one' in (result.output + str(result.exception or '')).lower() or 'required' in (result.output + str(result.exception or '')).lower()

    def test_classify_unknown_run_id_raises_error(
        self,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'empty.db'
        conn = init_results_db(results_db)
        conn.close()

        result = CliRunner().invoke(app, [
            'classify',
            '--results-db', str(results_db),
            '--run-id', '999',
            '--drug', 'Acyclovir',
            '--phenotype', 'resistant',
        ])

        assert result.exit_code != 0
        assert '999' in (result.output + str(result.exception or ''))

    def test_classify_replaces_existing_classification(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        first = CliRunner().invoke(app, [
            'classify',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--drug', 'Acyclovir',
            '--phenotype', 'resistant',
            '--note', 'first note',
        ])
        assert first.exit_code == 0, first.output

        second = CliRunner().invoke(app, [
            'classify',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--drug', 'Acyclovir',
            '--phenotype', 'sensitive',
            '--note', 'updated note',
        ])
        assert second.exit_code == 0, second.output

        conn = open_results_db(results_db)
        rows = load_classifications(conn, 1)
        conn.close()

        assert len(rows) == 1
        assert rows[0]['phenotype'] == 'sensitive'
        assert rows[0]['note'] == 'updated note'


class TestSync:
    def test_sync_updates_all_runs_via_manage_results_sync(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        result = CliRunner().invoke(app, [
            'manage', 'results', str(results_db),
            '--sync', str(project_db),
        ])

        assert result.exit_code == 0, result.output
        assert 'synced' in result.output.lower()

    def test_sync_fingerprint_mismatch_is_reported_and_skipped(
        self,
        project_db: Path,
        sample_vcf: Path,
        sample_ref_fasta: Path,
        tmp_path: Path,
    ) -> None:
        results_db = tmp_path / 'results.db'
        _run_profile(project_db, sample_vcf, sample_ref_fasta, results_db, tmp_path)

        conn = sqlite3.connect(results_db)
        conn.execute("UPDATE run SET project_fingerprint = 'deadbeef' WHERE id = 1")
        conn.commit()
        conn.close()

        result = CliRunner().invoke(app, [
            'manage', 'results', str(results_db),
            '--sync', str(project_db),
        ])

        assert result.exit_code == 0, result.output
        assert 'fingerprint' in result.output.lower()


class TestExploreRules:
    def test_rules_shows_rules(
        self,
        project_db: Path,
    ) -> None:
        result = CliRunner().invoke(app, [
            'manage', 'database', str(project_db), '--rules',
        ])

        assert result.exit_code == 0, result.output
        # project_db is built from conftest fixtures; should have at least one rule.
        # Verify table output contains expected columns and at least one rule
        assert 'Reference' in result.output
        assert 'Feature' in result.output
        assert 'Drug' in result.output
        assert 'TestDrug' in result.output

    def test_rules_with_reference_filter(
        self,
        project_db: Path,
    ) -> None:
        result = CliRunner().invoke(app, [
            'manage', 'database', str(project_db), '--rules',
            '--reference', 'tiny_ref',
        ])

        assert result.exit_code == 0, result.output

    def test_rules_unknown_reference_raises_error(
        self,
        project_db: Path,
    ) -> None:
        result = CliRunner().invoke(app, [
            'manage', 'database', str(project_db), '--rules',
            '--reference', 'nonexistent_genome',
        ])

        assert result.exit_code != 0
        assert 'No reference matching' in (result.output + str(result.exception or ''))

    def test_rules_output_includes_browse_compatible_optional_columns(
        self,
        project_db: Path,
    ) -> None:
        conn = sqlite3.connect(project_db)
        conn.execute(
            "UPDATE resistance_rule SET publication = ?, comment = ? WHERE id = 1",
            ('10.1000/example-doi', 'example-comment'),
        )
        conn.commit()
        conn.close()

        result = CliRunner().invoke(app, [
            'manage', 'database', str(project_db), '--rules',
        ])

        assert result.exit_code == 0, result.output
        assert 'DOI' in result.output
        assert 'Comment' in result.output
        assert '10.1000/example-doi' in result.output
        assert 'example-comment' in result.output

    def test_rules_lists_single_and_combi_with_rendered_expression(self, tmp_path: Path) -> None:
        genbank_path = write_genbank(
            tmp_path / 'ref.gb',
            [
                {
                    'id': 'tiny_ref',
                    'accession': 'tiny_ref',
                    'sequence': TINY_REF_SEQ,
                    'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}],
                }
            ],
        )
        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text(
            'feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\tmember_id\n'
            'gag\ttiny_ref\t2\tK\tE\tDrugA\tunknown\tmut_k2e\n'
            'gag\ttiny_ref\t6\tP\tV\tDrugA\tunknown\tmut_p6v\n',
            encoding='utf-8',
        )
        formula_tsv = tmp_path / 'formula.tsv'
        formula_tsv.write_text(
            'group_id\tantiviral\texpression\tphenotype\n'
            'group_1\tDrugA\tmut_k2e AND mut_p6v\tresistant\n',
            encoding='utf-8',
        )

        db_path = tmp_path / 'project.db'
        init_project(
            db_path=db_path,
            name='Combo Project',
            genbank_paths=[genbank_path],
            rules_tsv=rules_tsv,
            formula_rules_tsv=formula_tsv,
            additional_info=False,
        )

        both = CliRunner().invoke(app, ['manage', 'database', str(db_path), '--rules'])
        assert both.exit_code == 0, both.output
        assert 'Single rules' in both.output
        assert 'Combination rules' in both.output
        assert 'gag:K2E' in both.output
        assert 'gag:P6V' in both.output
        assert 'AND' in both.output

        combi_only = CliRunner().invoke(
            app,
            ['manage', 'database', str(db_path), '--rules', '--list-combi'],
        )
        assert combi_only.exit_code == 0, combi_only.output
        assert 'Combination rules' in combi_only.output
        assert 'Single rules' not in combi_only.output

        single_only = CliRunner().invoke(
            app,
            ['manage', 'database', str(db_path), '--rules', '--list-single'],
        )
        assert single_only.exit_code == 0, single_only.output
        assert 'Single rules' in single_only.output
        assert 'Combination rules' not in single_only.output


class TestRegenerateConfigFlag:
    """Tests for the --config override flag on `respro regenerate` (U3/U5)."""

    def test_help_lists_config_flag(self) -> None:
        """`respro regenerate --help` should list the --config flag."""
        result = CliRunner().invoke(app, ['regenerate', '--help'])
        assert result.exit_code == 0
        assert '--config' in _strip_ansi(result.output)

    def test_invalid_override_toml_exits_with_error_naming_bad_key(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        """An override TOML with an unknown key should exit 1 naming the bad key."""
        from respro.db.schema import init_results_db

        override = tmp_path / 'override.toml'
        override.write_text('[af_bins]\nbogus = 1\n', encoding='utf-8')
        results_db = tmp_path / 'results.db'
        conn = init_results_db(results_db)
        conn.close()
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(tmp_path / 'out'),
            '--config', str(override),
        ])
        assert result.exit_code == 1
        assert 'bogus' in result.output
        assert 'Traceback' not in result.output

    def test_valid_override_toml_is_accepted(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        """A valid override TOML should be accepted by regenerate (exit 0)."""
        # Produce a stored run by profiling a one-SNP consensus FASTA.
        query_seq = list(TINY_REF_SEQ)
        query_seq[4] = 'G' if query_seq[4] != 'G' else 'C'
        query_fasta = tmp_path / 'query.fasta'
        query_fasta.write_text(f'>tiny_ref\n{"".join(query_seq)}\n')

        results_db = tmp_path / 'results.db'
        run_result = CliRunner().invoke(app, [
            'fasta',
            '--project', str(project_db),
            '--fasta', str(query_fasta),
            '--results-db', str(results_db),
            '--output', str(tmp_path / 'fasta_out'),
        ])
        assert run_result.exit_code == 0, run_result.output

        override = tmp_path / 'override.toml'
        override.write_text('[af_bins]\nhigh = [0.8, 1.0]\n', encoding='utf-8')

        out_dir = tmp_path / 'regenerated'
        result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(out_dir),
            '--config', str(override),
        ])
        assert result.exit_code == 0, result.output


def _run_fasta_then_regenerate(
    project_db: Path, tmp_path: Path, override: Path | None = None,
) -> tuple[int, str]:
    """Profile a one-SNP consensus FASTA (producing a resistance hit), then regenerate.

    Returns (regenerate_exit_code, regenerated_html). The hit ensures the AF-bin
    legend (which carries the af_high_pct label) is rendered.
    """
    query_seq = list(TINY_REF_SEQ)
    query_seq[4] = 'G' if query_seq[4] != 'G' else 'C'
    query_fasta = tmp_path / 'query.fasta'
    query_fasta.write_text(f'>tiny_ref\n{"".join(query_seq)}\n')

    results_db = tmp_path / 'results.db'
    run_result = CliRunner().invoke(app, [
        'fasta',
        '--project', str(project_db),
        '--fasta', str(query_fasta),
        '--results-db', str(results_db),
        '--output', str(tmp_path / 'fasta_out'),
    ])
    assert run_result.exit_code == 0, run_result.output

    out_dir = tmp_path / 'regenerated'
    cmd = [
        'regenerate',
        '--results-db', str(results_db),
        '--run-id', '1',
        '--project', str(project_db),
        '--output', str(out_dir),
    ]
    if override is not None:
        cmd += ['--config', str(override)]
    result = CliRunner().invoke(app, cmd)
    html = list(out_dir.glob('*.html'))[0].read_text() if result.exit_code == 0 else ''
    return result.exit_code, html


class TestRegenerateConfigParity:
    """U5: a regenerated report honours the same --config override as a live run."""

    def test_override_af_bins_high_shows_80_pct_label(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        """Regenerating with [af_bins_fasta] high = [0.8, 1.0] shows the high-AF label at 80%."""
        override = tmp_path / 'override.toml'
        override.write_text(
            '[af_bins_fasta]\nhigh = [0.8, 1.0]\nintermediate = [0.25, 0.8]\nlow = [0.0, 0.25]\n',
            encoding='utf-8',
        )
        exit_code, html = _run_fasta_then_regenerate(project_db, tmp_path, override=override)
        assert exit_code == 0
        assert '&ge;80&nbsp;%' in html
        assert '&ge;75&nbsp;%' not in html

    def test_no_override_reproduces_original_labels(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        """Regenerating without --config reproduces the original 75% label."""
        exit_code, html = _run_fasta_then_regenerate(project_db, tmp_path, override=None)
        assert exit_code == 0
        assert '&ge;75&nbsp;%' in html

    def test_alignment_only_override_is_noop_on_regenerate(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        """An override containing only [alignment] keys leaves the report-stage
        labels unchanged (alignment overrides have no effect on regenerate). The
        embedded plot SVG carries a non-deterministic creation timestamp, so we
        compare the AF-threshold legend text rather than the full HTML."""
        import re

        def af_legend(html: str) -> str:
            # Extract the "binned as high ... low (...–...%)" legend paragraph.
            m = re.search(r'binned as high.*?low \([\d.]+–[\d.]+&nbsp;%\)\.', html, re.S)
            assert m is not None, 'AF-bin legend not found in regenerated report'
            return m.group()

        exit_code_none, html_none = _run_fasta_then_regenerate(project_db, tmp_path, override=None)
        assert exit_code_none == 0
        legend_none = af_legend(html_none)

        override = tmp_path / 'align_override.toml'
        override.write_text(
            '[alignment]\npreset = "asm5"\nbest_n = 2\n', encoding='utf-8',
        )
        exit_code_align, html_align = _run_fasta_then_regenerate(project_db, tmp_path, override=override)
        assert exit_code_align == 0
        legend_align = af_legend(html_align)

        assert legend_align == legend_none

