"""Composable SQLite project database builder for tests."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from respro.db.schema import PROJECT_SCHEMA_VERSION, create_schema


def build_project_db(
    path: Path,
    *,
    name: str = 'TestDB',
    schema_version: int = PROJECT_SCHEMA_VERSION,
    project_uuid: str | None = None,
    insert_project_row: bool = True,
    example_fasta: str = '',
    description: str | None = None,
    metadata_tags: str = '',
    references: list[dict[str, Any]] | None = None,
    rules: list[dict[str, Any]] | None = None,
    algorithms: list[tuple[str, str]] | None = None,
    mark_has_rules: bool = False,
) -> Path:
    """Create a populated SQLite project database at *path*.

    Each entry in *references* may specify:
      - ``name`` (required), ``accession`` (default ``'ACC1'``), ``organism`` (default ``''``),
        ``length`` (default ``120``), and optional ``features`` (list of feature dicts; defaults
        to one ``gag`` feature spanning 0..90).
    Each entry in *rules* may specify:
      - ``drug`` (required), ``ref_name`` (optional if only one reference exists),
        ``feature`` (default first feature of the reference), ``position`` (default 1),
        ``reference`` (default ``'K'``), ``mutation`` (default ``'E'``),
        ``phenotype`` (default ``'resistant'``), ``ic50``, ``fold_ic50``, ``score``,
        ``publication``.
    """
    conn = create_schema(path)
    conn.row_factory = sqlite3.Row
    try:
        if insert_project_row:
            uid = project_uuid if project_uuid is not None else str(uuid.uuid4())
            desc = f'Description for {name}' if description is None else description
            conn.execute(
                'INSERT INTO project (name, schema_version, uuid, example_fasta, metadata_description, metadata_tags) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (name, schema_version, uid, example_fasta, desc, metadata_tags),
            )

        feature_ids: dict[tuple[str, str], int] = {}
        first_feature_for_ref: dict[str, int] = {}
        default_ref_name: str | None = None

        for ref in references or []:
            ref_name = ref['name']
            if default_ref_name is None:
                default_ref_name = ref_name
            conn.execute(
                'INSERT INTO reference (project_id, name, accession, organism, length) '
                'VALUES (?, ?, ?, ?, ?)',
                (
                    1,
                    ref_name,
                    ref.get('accession', 'ACC1'),
                    ref.get('organism', ''),
                    ref.get('length', 120),
                ),
            )
            ref_id = int(conn.execute('SELECT last_insert_rowid()').fetchone()[0])

            feats = ref.get('features')
            if feats is None:
                feats = [{'name': 'gag', 'protein': 'Gag', 'start': 0, 'end': 90, 'strand': '+', 'nt_sequence': 'ATG' * 30}]
            for feat in feats:
                conn.execute(
                    'INSERT INTO feature (reference_id, name, protein, start, end, strand, '
                    'codon_start, nt_sequence, feature_type, parent_feature_name, has_rules) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        ref_id,
                        feat['name'],
                        feat.get('protein', feat['name']),
                        feat.get('start', 0),
                        feat.get('end', 90),
                        feat.get('strand', '+'),
                        feat.get('codon_start', 0),
                        feat.get('nt_sequence', 'ATG' * 30),
                        feat.get('feature_type', 'CDS'),
                        feat.get('parent_feature_name', ''),
                        feat.get('has_rules', 0),
                    ),
                )
                fid = int(conn.execute('SELECT last_insert_rowid()').fetchone()[0])
                feature_ids[(ref_name, feat['name'])] = fid
                first_feature_for_ref.setdefault(ref_name, fid)

        drug_ids: dict[str, int] = {}
        for rule in rules or []:
            drug_name = rule['drug']
            if drug_name not in drug_ids:
                conn.execute(
                    'INSERT INTO drug (project_id, name, kind) VALUES (?, ?, ?)',
                    (1, drug_name, rule.get('drug_kind', 'drug')),
                )
                drug_ids[drug_name] = int(conn.execute('SELECT last_insert_rowid()').fetchone()[0])

            feat_spec = rule.get('feature')
            if isinstance(feat_spec, tuple):
                ref_name, feat_name = feat_spec
            else:
                feat_name = feat_spec
                ref_name = rule.get('ref_name')
                if ref_name is None and feat_name is not None:
                    matches = [rn for (rn, fn) in feature_ids if fn == feat_name]
                    ref_name = matches[0] if len(matches) == 1 else default_ref_name
                elif ref_name is None:
                    ref_name = default_ref_name
            assert ref_name is not None, 'rules require at least one reference'
            fid = (
                feature_ids[(ref_name, feat_name)]
                if feat_name is not None and (ref_name, feat_name) in feature_ids
                else first_feature_for_ref[ref_name]
            )
            conn.execute(
                'INSERT INTO resistance_rule '
                '(feature_id, drug_id, position, reference, mutation, phenotype, ic50, fold_ic50, score, publication) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    fid,
                    drug_ids[drug_name],
                    rule.get('position', 1),
                    rule.get('reference', 'K'),
                    rule.get('mutation', 'E'),
                    rule.get('phenotype', 'resistant'),
                    rule.get('ic50', ''),
                    rule.get('fold_ic50', ''),
                    rule.get('score', ''),
                    rule.get('publication', ''),
                ),
            )
            if mark_has_rules:
                conn.execute('UPDATE feature SET has_rules = 1 WHERE id = ?', (fid,))

        for alg_name, cfg_json in algorithms or []:
            conn.execute(
                'INSERT INTO interpretation_algorithm (project_id, algorithm_name, config_json) '
                'VALUES (?, ?, ?)',
                (1, alg_name, cfg_json),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def make_report_db_conn(
    *configs: dict,
    drug_rows: list[tuple[str, str]] | None = None,
    include_project: bool = False,
    extra_sql: list[tuple[str, tuple]] | None = None,
) -> sqlite3.Connection:
    """Create a lightweight in-memory project DB connection for report/export tests."""
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute(
        'CREATE TABLE interpretation_algorithm '
        '(id INTEGER PRIMARY KEY AUTOINCREMENT, algorithm_name TEXT, config_json TEXT)'
    )
    for cfg in configs:
        conn.execute(
            'INSERT INTO interpretation_algorithm (algorithm_name, config_json) VALUES (?, ?)',
            (cfg.get('name', 'drug_interpretation'), json.dumps(cfg)),
        )
    if include_project:
        conn.execute(
            'CREATE TABLE project (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, uuid TEXT, updated_at TEXT)'
        )
        conn.execute(
            "INSERT INTO project (name, uuid, updated_at) VALUES ('Test', 'fixed-uuid', '2026-01-01 00:00:00')"
        )
    if drug_rows is not None:
        conn.execute(
            'CREATE TABLE drug (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, alias TEXT, '
            'kind TEXT, pubchem_url TEXT, description TEXT, structure_url TEXT)'
        )
        conn.executemany(
            "INSERT INTO drug (name, alias, kind, pubchem_url, description, structure_url) "
            "VALUES (?, '', ?, '', '', '')",
            drug_rows,
        )
    for stmt, params in extra_sql or []:
        conn.execute(stmt, params)
    conn.commit()
    return conn
