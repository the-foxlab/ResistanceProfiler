"""API tests for database comparison routes and project DB confinement."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.backend.conftest import establish_session, make_client
from tests.helpers.db_factory import build_project_db
from web.backend.services.session import record_artifact, reset_memory_stores
from web.backend.startup_config import StartupConfig


@pytest.fixture(autouse=True)
def _reset_session_stores() -> Any:
    reset_memory_stores()
    yield
    reset_memory_stores()


def _build_compare_db(path: Path, *, name: str, accession: str, rules: list[dict[str, Any]]) -> Path:
    return build_project_db(
        path,
        name=name,
        references=[{'name': f'ref_{accession}', 'accession': accession, 'length': 100}],
        rules=rules,
    )


def _cmp_rule(position: int = 1, reference: str = 'K', mutation: str = 'E', drug: str = 'DrugA', **kw: Any) -> dict[str, Any]:
    return {'position': position, 'reference': reference, 'mutation': mutation, 'drug': drug, **kw}


class TestDatabaseComparisonRoutes:
    """Routes for comparing 2-3 databases by rule overlap on a shared reference."""

    @pytest.fixture()
    def compare_config(self, startup_config: StartupConfig) -> StartupConfig:
        db_dir = startup_config.project_databases_dir
        _build_compare_db(
            db_dir / 'cmp_a.db',
            name='CmpA',
            accession='ACC1',
            rules=[_cmp_rule(1, 'K', 'E', 'DrugA'), _cmp_rule(2, 'M', 'V', 'DrugB')],
        )
        _build_compare_db(
            db_dir / 'cmp_b.db',
            name='CmpB',
            accession='ACC1',
            rules=[_cmp_rule(1, 'K', 'E', 'DrugA'), _cmp_rule(3, 'R', 'Q', 'DrugD')],
        )
        return startup_config

    def test_shared_references_and_organism(self, client: TestClient, compare_config: StartupConfig) -> None:
        resp = client.get('/api/databases/shared-references', params={'ids': 'cmp_a.db,cmp_b.db'})
        assert resp.status_code == 200
        items = resp.json()['data']['items']
        assert [i['accession'] for i in items] == ['ACC1']
        assert items[0]['present_in'] == ['cmp_a.db', 'cmp_b.db']

        # Bundled DB has no accession -> empty intersection.
        bundled = next(
            p.name for p in compare_config.project_databases_dir.glob('*.db') if not p.name.startswith('cmp_')
        )
        empty = client.get('/api/databases/shared-references', params={'ids': f'cmp_a.db,{bundled}'})
        assert empty.status_code == 200
        assert empty.json()['data']['items'] == []

        with sqlite3.connect(compare_config.project_databases_dir / 'cmp_a.db') as conn:
            conn.execute("UPDATE reference SET organism = 'Monkeypox virus' WHERE accession = 'ACC1'")
        with_org = client.get('/api/databases/shared-references', params={'ids': 'cmp_a.db,cmp_b.db'})
        assert with_org.status_code == 200
        assert with_org.json()['data']['items'][0]['organism'] == 'Monkeypox virus'

    def test_compare_returns_venn_and_rows(self, client: TestClient, compare_config: StartupConfig) -> None:
        resp = client.post(
            '/api/databases/compare',
            json={'database_ids': ['cmp_a.db', 'cmp_b.db'], 'accession': 'ACC1'},
        )
        assert resp.status_code == 200
        data = resp.json()['data']
        assert data['reference']['accession'] == 'ACC1'
        regions = {frozenset(r['region']): r['count'] for r in data['venn']}
        assert regions[frozenset({'cmp_a.db', 'cmp_b.db'})] == 1
        assert regions[frozenset({'cmp_a.db'})] == 1
        assert regions[frozenset({'cmp_b.db'})] == 1
        assert len(data['rows']) == 3
        shared = next(
            r for r in data['rows']
            if (r['feature'], r['position'], r['reference'], r['mutation'], r['drug']) == ('gag', 1, 'K', 'E', 'DrugA')
        )
        assert shared['per_db']['cmp_a.db']['drug'] == 'DrugA'
        assert shared['per_db']['cmp_b.db']['drug'] == 'DrugA'

    @pytest.mark.parametrize('case', ['missing_accession', 'one_db', 'four_dbs'])
    def test_compare_invalid_requests_return_400(
        self, client: TestClient, compare_config: StartupConfig, case: str,
    ) -> None:
        db_dir = compare_config.project_databases_dir
        if case == 'missing_accession':
            bundled = next(p.name for p in db_dir.glob('*.db') if not p.name.startswith('cmp_'))
            db_ids = ['cmp_a.db', bundled]
        elif case == 'one_db':
            db_ids = ['cmp_a.db']
        else:
            _build_compare_db(db_dir / 'cmp_c.db', name='CmpC', accession='ACC1', rules=[_cmp_rule()])
            _build_compare_db(db_dir / 'cmp_d.db', name='CmpD', accession='ACC1', rules=[_cmp_rule()])
            db_ids = ['cmp_a.db', 'cmp_b.db', 'cmp_c.db', 'cmp_d.db']

        resp = client.post('/api/databases/compare', json={'database_ids': db_ids, 'accession': 'ACC1'})
        assert resp.status_code == 400
        if case == 'missing_accession':
            assert 'ACC1' in resp.json()['detail']

    def test_reference_accessions_success_unknown_and_corrupt(
        self, client: TestClient, compare_config: StartupConfig,
    ) -> None:
        ok = client.get('/api/databases/reference-accessions', params={'ids': 'cmp_a.db,cmp_b.db'})
        assert ok.status_code == 200
        items = ok.json()['data']['items']
        assert items['cmp_a.db']['ACC1'] == {'name': 'ref_ACC1', 'organism': ''}
        assert items['cmp_b.db']['ACC1'] == {'name': 'ref_ACC1', 'organism': ''}

        assert client.get('/api/databases/reference-accessions', params={'ids': 'cmp_a.db,missing.db'}).status_code == 400

        (compare_config.project_databases_dir / 'cmp_a.db').write_bytes(b'not a sqlite database')
        assert client.get('/api/databases/reference-accessions', params={'ids': 'cmp_a.db,cmp_b.db'}).status_code == 400

    def test_compare_confines_project_db_even_under_custom_allowed_roots(
        self, startup_config: StartupConfig, tmp_path: Path,
    ) -> None:
        outside_db = tmp_path / 'outside.db'
        with sqlite3.connect(outside_db) as conn:
            conn.execute('CREATE TABLE reference (id INTEGER PRIMARY KEY, name TEXT, accession TEXT, organism TEXT)')
            conn.execute('CREATE TABLE feature (id INTEGER PRIMARY KEY, reference_id INTEGER, name TEXT, protein TEXT, feature_type TEXT)')
            conn.execute("INSERT INTO reference VALUES (1, 'Ref1', 'A1', 'Virus')")
            conn.execute("INSERT INTO feature VALUES (1, 1, 'f1', 'LEAKED_DB_PROTEIN', 'mat_peptide')")

        client = make_client(replace(startup_config, allowed_roots=(tmp_path,)))
        session_hash = establish_session(client)
        res_json = startup_config.results_dir / 'cmp.20261124000001000000.results.json'
        res_json.write_text(
            json.dumps({
                'run': {
                    'sample_name': 'S1',
                    'project_name': 'Demo',
                    'project_db_path': str(outside_db),
                    'reference_name': 'Ref1',
                    'references': [{'reference_name': 'Ref1'}],
                },
                'variant_result': [
                    {'feature_name': 'f1', 'codon_pos': 0, 'ref_aa': 'K', 'alt_aa': 'E', 'allele_freq': 0.5, 'rule_match': 1, 'consequence': 'missense'},
                ],
                'coverage_gap': [],
                'formula_rule_hit': [],
                'sample_classification': [],
            }),
            encoding='utf-8',
        )
        art_id = record_artifact(session_hash=session_hash, canonical_path=res_json, media_type='application/json')
        resp = client.post('/api/compare', json={'artifact_ids': [art_id]})
        assert resp.status_code in (200, 400)
        assert 'LEAKED_DB_PROTEIN' not in resp.text
