"""
Sync recovery without the query-reference cache.

``respro sync`` re-annotates stored runs; for FASTA-mode runs it must recover
the profiled feature set from persisted run data (the ``run_reference_group``
table), not from the project-DB query cache — the cache is privacy-minimal and
stores only checksums and CIGAR mappings, so no query header or sequence can
be recovered from it.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from respro.cli.main import app
from tests.conftest import TINY_REF_SEQ
from tests.helpers.cli import strip_ansi


def _add_zero_hit_drug(project_db: Path) -> None:
    """Add OtherDrug with rules the sample never hits, plus by_phenotype assessment.

    OtherDrug's rank-1 (tier-1) rule says 'sensitive', so its zero-hit
    assessment must use the database-derived tier-1 label.
    """
    conn = sqlite3.connect(project_db)
    conn.row_factory = sqlite3.Row
    conn.execute("INSERT INTO drug (project_id, name) VALUES (?, ?)", (1, 'OtherDrug'))
    other_drug_id = conn.execute(
        "SELECT id FROM drug WHERE name = 'OtherDrug'"
    ).fetchone()['id']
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
        'INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) '
        'VALUES (?, ?, ?)',
        (1, 'drug_interpretation', json.dumps({'name': 'drug_interpretation', 'method': 'by_phenotype'})),
    )
    conn.commit()
    conn.close()


def _profile_fasta(project_db: Path, tmp_path: Path) -> tuple[Path, Path]:
    # One-SNP consensus: produces a TestDrug hit at codon 1 so OtherDrug
    # (rules at codons 10 and 20, never hit) is assessed with its database
    # tier-1 label ('sensitive').
    query_seq = list(TINY_REF_SEQ)
    query_seq[4] = 'G' if query_seq[4] != 'G' else 'C'
    query_fasta = tmp_path / 'query.fasta'
    query_fasta.write_text(f'>patient_sample\n{"".join(query_seq)}\n')

    results_db = tmp_path / 'results.db'
    run_result = CliRunner().invoke(app, [
        'fasta',
        '--project', str(project_db),
        '--fasta', str(query_fasta),
        '--results-db', str(results_db),
        '--output', str(tmp_path / 'fasta_out'),
    ])
    assert run_result.exit_code == 0, run_result.output
    return results_db, query_fasta


def _purge_query_cache(project_db: Path) -> None:
    """Remove every cached query reference and mapping from the project DB."""
    conn = sqlite3.connect(project_db)
    conn.execute('DELETE FROM query_feature_mapping')
    conn.execute('DELETE FROM query_reference')
    conn.commit()
    conn.close()


class TestSyncWithoutQueryCache:
    def test_sync_fasta_run_succeeds_with_purged_cache(
        self, project_db: Path, tmp_path: Path
    ) -> None:
        results_db, _ = _profile_fasta(project_db, tmp_path)
        _purge_query_cache(project_db)

        result = CliRunner().invoke(app, [
            'manage', 'results', str(results_db),
            '--sync', str(project_db),
        ])

        assert result.exit_code == 0, strip_ansi(result.output)
        assert 'synced' in result.output.lower()

    def test_sync_preserves_zero_hit_drugs_with_database_label(
        self, project_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _add_zero_hit_drug(project_db)
        results_db, _ = _profile_fasta(project_db, tmp_path)
        _purge_query_cache(project_db)

        monkeypatch.chdir(tmp_path)
        sync_result = CliRunner().invoke(app, [
            'manage', 'results', str(results_db),
            '--sync', str(project_db),
        ])
        assert sync_result.exit_code == 0, strip_ansi(sync_result.output)
        assert list(tmp_path.glob('*.html')) == [], 'sync must not write stray HTML into CWD'

        regen_dir = tmp_path / 'regen'
        regen_result = CliRunner().invoke(app, [
            'regenerate',
            '--results-db', str(results_db),
            '--run-id', '1',
            '--project', str(project_db),
            '--output', str(regen_dir),
        ])
        assert regen_result.exit_code == 0, strip_ansi(regen_result.output)

        html_files = list(regen_dir.glob('*.html'))
        assert html_files, 'regenerate must write an HTML report'
        html = html_files[0].read_text()
        assert 'TestDrug' in html
        assert 'OtherDrug' in html
        assert 'Drugs assessed as sensitive' in html

    def test_sync_preserves_multi_contig_run_reference_groups_and_refreshes_content_hash(
        self, project_db: Path, tmp_path: Path,
    ) -> None:
        from respro.db.results import (
            load_run,
            load_run_reference_groups,
            project_content_hash,
        )
        from respro.db.schema import open_project_db, open_results_db

        # Two contigs mapping to tiny_ref: contig_a carries a SNP, contig_b has zero variants.
        ref_fa = tmp_path / 'two_contigs.fasta'
        ref_fa.write_text(
            f'>contig_a\n{TINY_REF_SEQ}\n>contig_b\n{TINY_REF_SEQ}\n',
            encoding='utf-8',
        )
        vcf = tmp_path / 'two_contigs.vcf'
        vcf.write_text(
            '##fileformat=VCFv4.2\n'
            '##contig=<ID=contig_a>\n'
            '##contig=<ID=contig_b>\n'
            '#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n'
            'contig_a\t4\t.\tA\tG\t100\tPASS\tAF=0.95;DP=100\n',
            encoding='utf-8',
        )
        results_db = tmp_path / 'results.db'
        run_res = CliRunner().invoke(app, [
            'vcf', '--project', str(project_db), '--vcf', str(vcf), '--ref-fasta', str(ref_fa),
            '--results-db', str(results_db), '--output', str(tmp_path / 'live_out'),
            '--min-af', '0.01', '--min-depth', '0',
        ])
        assert run_res.exit_code == 0, strip_ansi(run_res.output)

        # Insert an extra zero-variant contig row directly into run_reference_group to verify sync preserves it.
        rconn = open_results_db(results_db)
        rconn.execute(
            'INSERT INTO run_reference_group (run_id, group_order, reference_name, query_name, profiled_features_json) '
            'VALUES (1, 1, ?, ?, ?)',
            ('tiny_ref', 'contig_b', '[]'),
        )
        rconn.commit()
        rconn.close()

        # Mutate project rules, then sync.
        pconn = open_project_db(project_db)
        pconn.execute(
            'INSERT INTO resistance_rule (feature_id, drug_id, position, mutation) VALUES (1, 1, 5, ?)',
            ('V',),
        )
        pconn.commit()
        updated_hash = project_content_hash(pconn)
        pconn.close()

        sync_res = CliRunner().invoke(app, [
            'manage', 'results', str(results_db), '--sync', str(project_db),
        ])
        assert sync_res.exit_code == 0, strip_ansi(sync_res.output)

        rconn = open_results_db(results_db)
        run_dict, _ = load_run(rconn, 1)
        groups = load_run_reference_groups(rconn, 1)
        rconn.close()
        assert json.loads(run_dict['provenance_json'])['project_content_hash'] == updated_hash
        assert [(g['reference_name'], g['query_name'], g['profiled_feature_names']) for g in groups] == [
            ('tiny_ref', 'contig_a', ['gag']),
            ('tiny_ref', 'contig_b', []),
        ]
