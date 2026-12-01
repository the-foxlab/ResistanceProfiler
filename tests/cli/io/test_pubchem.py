"""Tests for the PubChem REST client and drug enrichment fallback chain."""

from __future__ import annotations

import logging
import sqlite3
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from respro.db.drugs import enrich_drugs_from_pubchem as _get_drugs_from_pubchem
from respro.db.models import (
    AnnotatedVariant,
    FeatureMatch,
    FeatureRecord,
    ResistanceRule,
    VariantCall,
)
from respro.db.schema import create_schema
from respro.io.http import LookupResult, LookupStatus
from respro.io.pubchem import (
    PubChemRecord,
    _fetch_cid,
    _fetch_description,
    _fetch_substance_sids,
    _fetch_substance_synonyms,
    lookup_drug,
)
from respro.report.html.main import render_html
from tests.conftest import make_profiling_result
from tests.helpers.http import mock_json_response

# ── Shared fixtures & payloads ────────────────────────────────────────────────

NIRSEVIMAB_SIDS = [381128205, 404720251, 472418861, 480403174, 481988037, 483928786, 508534155, 513905715, 523051129]
NIRSEVIMAB_SYNONYMS = ['Nirsevimab [USAN]', 'VRN8S9CW5V', '1989556-22-0', 'UNII-VRN8S9CW5V', 'MEDI8897', 'Nirsevimab']

_COMPOUND_REC = PubChemRecord(
    cid=135398513,
    url='https://pubchem.ncbi.nlm.nih.gov/compound/135398513',
    description='Antiviral drug.',
    structure_url='https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/135398513/PNG',
)
_SUBSTANCE_REC = PubChemRecord(
    cid=None,
    url='https://pubchem.ncbi.nlm.nih.gov/substance/381128205',
    description='Nirsevimab',
)


def _sids_payload(sids: list[int]) -> dict:
    return {'IdentifierList': {'SID': sids}}


def _substance_record_payload(synonyms: list[str], sid: int = 381128205) -> dict:
    return {'PC_Substances': [{'sid': {'id': sid}, 'synonyms': synonyms, 'sourceName': 'ChemIDplus'}]}


def _make_drug_db(tmp_path: Path, drugs: list[str]) -> sqlite3.Connection:
    conn = create_schema(tmp_path / 'drugs.db')
    conn.row_factory = sqlite3.Row
    conn.execute("INSERT INTO project (name, schema_version) VALUES ('Test', 7)")
    conn.executemany('INSERT INTO drug (project_id, name) VALUES (1, ?)', [(d,) for d in drugs])
    conn.commit()
    return conn


# ── lookup_drug & JSON shape validation ───────────────────────────────────────

class TestLookupDrugAndValidation:
    @pytest.mark.parametrize(
        'cid_res,desc_val,sids_res,exp_status,exp_cid,exp_desc',
        [
            (LookupResult.found(135398513), 'Antiviral drug.', None, LookupStatus.FOUND, 135398513, 'Antiviral drug.'),
            (LookupResult.found(99), '', None, LookupStatus.FOUND, 99, ''),
            (LookupResult.not_found(), '', LookupResult.not_found(), LookupStatus.NOT_FOUND, None, None),
            (LookupResult.error(), '', None, LookupStatus.ERROR, None, None),
        ],
    )
    def test_lookup_drug_compound_paths(
        self, cid_res: LookupResult, desc_val: str, sids_res: LookupResult | None,
        exp_status: LookupStatus, exp_cid: int | None, exp_desc: str | None,
    ) -> None:
        sids_mock = MagicMock(return_value=sids_res or LookupResult.not_found())
        with patch('respro.io.pubchem._fetch_cid', return_value=cid_res), \
             patch('respro.io.pubchem._fetch_description', return_value=desc_val), \
             patch('respro.io.pubchem._fetch_substance_sids', sids_mock):
            result = lookup_drug('Aciclovir')
        assert result.status is exp_status
        if exp_status is LookupStatus.FOUND:
            assert isinstance(result.value, PubChemRecord)
            assert result.value.cid == exp_cid and result.value.description == exp_desc
            assert result.value.url == f'https://pubchem.ncbi.nlm.nih.gov/compound/{exp_cid}'
            sids_mock.assert_not_called()
        elif exp_status is LookupStatus.ERROR:
            sids_mock.assert_not_called()

    @pytest.mark.parametrize('payload', [{'IdentifierList': []}, {'IdentifierList': {'CID': 'x'}}])
    def test_fetch_cid_rejects_malformed_json(self, payload: dict) -> None:
        with patch('urllib.request.urlopen', return_value=mock_json_response(payload)):
            assert _fetch_cid('Aciclovir', timeout=1).status is LookupStatus.ERROR

    def test_fetch_description_handles_malformed_json(self) -> None:
        with patch('urllib.request.urlopen', return_value=mock_json_response({'InformationList': []})):
            assert _fetch_description(123, timeout=1) == ''
        with patch(
            'urllib.request.urlopen',
            side_effect=[mock_json_response({'InformationList': {'Information': []}}), mock_json_response({'PropertyTable': []})],
        ):
            assert _fetch_description(123, timeout=1) == ''

    def test_fetch_cid_url_encodes_slashes_and_rejects_bool_or_non_ascii_digits(self) -> None:
        captured: list[str] = []

        def fake_fetch(url: str, **_kwargs):
            captured.append(url)
            return LookupResult.found({'IdentifierList': {'CID': [True]}})

        with patch('respro.io.pubchem.fetch_json_lookup', side_effect=fake_fetch):
            assert _fetch_cid('Lopinavir/Ritonavir', timeout=5).status is LookupStatus.ERROR
        assert any('Lopinavir%2FRitonavir' in u for u in captured)

        with patch('respro.io.pubchem.fetch_json_lookup', return_value=LookupResult.found({'IdentifierList': {'CID': ['²']}})):
            assert _fetch_cid('DrugX', timeout=5).status is LookupStatus.ERROR
        with patch('respro.io.pubchem.fetch_json_lookup', return_value=LookupResult.found({'IdentifierList': {'SID': ['²']}})):
            assert _fetch_substance_sids('DrugX', timeout=5).status is LookupStatus.NOT_FOUND


# ── Substance (SID) fallback ──────────────────────────────────────────────────

class TestSubstanceFallback:
    @pytest.mark.parametrize(
        'query,sids,synonyms,exp_desc',
        [
            ('Nirsevimab', NIRSEVIMAB_SIDS, NIRSEVIMAB_SYNONYMS, 'Nirsevimab'),
            ('nirsevimab', NIRSEVIMAB_SIDS, NIRSEVIMAB_SYNONYMS, 'Nirsevimab'),
            ('Nirsevimab', [523051129, 381128205, 472418861], NIRSEVIMAB_SYNONYMS, 'Nirsevimab'),
            ('Nirsevimab', NIRSEVIMAB_SIDS, ['Nirsevimab [USAN]', 'MEDI8897'], 'Nirsevimab [USAN]'),
            ('Nirsevimab', [381128205], [], ''),
        ],
    )
    def test_substance_fallback_selects_lowest_sid_and_synonym(
        self, query: str, sids: list[int], synonyms: list[str], exp_desc: str,
    ) -> None:
        with patch('respro.io.pubchem._fetch_cid', return_value=LookupResult.not_found()), \
             patch('urllib.request.urlopen', side_effect=[mock_json_response(_sids_payload(sids)), mock_json_response(_substance_record_payload(synonyms))]):
            result = lookup_drug(query)
        assert result.status is LookupStatus.FOUND and result.value is not None
        assert result.value.cid is None and result.value.structure_url == ''
        assert result.value.url == 'https://pubchem.ncbi.nlm.nih.gov/substance/381128205'
        assert result.value.description == exp_desc

    def test_substance_fallback_error_and_not_found_paths(self, caplog) -> None:
        err_404 = urllib.error.HTTPError('https://pubchem.ncbi.nlm.nih.gov/sids/JSON', 404, 'Not Found', None, None)
        with caplog.at_level(logging.DEBUG, logger='respro.io.pubchem'), \
             patch('respro.io.pubchem._fetch_cid', return_value=LookupResult.not_found()), \
             patch('urllib.request.urlopen', side_effect=err_404):
            assert lookup_drug('UnknownDrug').status is LookupStatus.NOT_FOUND
        assert any('no substance found' in r.message for r in caplog.records)

        for patch_kw in ({'side_effect': OSError('conn refused')}, {'return_value': mock_json_response({'IdentifierList': []})}):
            with patch('respro.io.pubchem._fetch_cid', return_value=LookupResult.not_found()), \
                 patch('urllib.request.urlopen', **patch_kw):
                assert lookup_drug('Nirsevimab').status is LookupStatus.ERROR

    def test_substance_helper_payload_validation(self) -> None:
        with patch('urllib.request.urlopen', return_value=mock_json_response({'IdentifierList': {'SID': 'x'}})):
            assert _fetch_substance_sids('Nirsevimab', timeout=1).status is LookupStatus.ERROR
        with patch('urllib.request.urlopen', return_value=mock_json_response({'IdentifierList': {'SID': [381128205, 'x', None]}})):
            res = _fetch_substance_sids('Nirsevimab', timeout=1)
            assert res.status is LookupStatus.FOUND and res.value == [381128205]

        for bad_syn in ({}, {'PC_Substances': [{'synonyms': 'Nirsevimab'}]}):
            with patch('urllib.request.urlopen', return_value=mock_json_response(bad_syn)):
                assert _fetch_substance_synonyms(381128205, timeout=1).status is LookupStatus.ERROR
        with patch('urllib.request.urlopen', return_value=mock_json_response({'PC_Substances': [{'synonyms': ['  Nirsevimab ', '', None]}]})):
            res_syn = _fetch_substance_synonyms(381128205, timeout=1)
            assert res_syn.status is LookupStatus.FOUND and res_syn.value == ['Nirsevimab']


# ── DB drug enrichment fallback chain & caching ──────────────────────────────

class TestDrugEnrichmentChain:
    def test_enriches_compound_skips_complete_and_fills_missing_description(self, tmp_path: Path, caplog) -> None:
        conn = _make_drug_db(tmp_path, ['Aciclovir', 'Foscarnet'])
        try:
            def _se(name: str) -> LookupResult[PubChemRecord]:
                return LookupResult.found(_COMPOUND_REC) if name == 'Aciclovir' else LookupResult.not_found()

            with caplog.at_level(logging.INFO, logger='respro.db.drugs'), \
                 patch('respro.db.drugs.lookup_drug', side_effect=_se), \
                 patch('respro.db.drugs.lookup_summary', return_value=LookupResult.not_found()):
                _get_drugs_from_pubchem(conn, project_id=1)

            assert any('PubChem: added data for' in r.message for r in caplog.records)
            aci = conn.execute("SELECT * FROM drug WHERE name='Aciclovir'").fetchone()
            fos = conn.execute("SELECT * FROM drug WHERE name='Foscarnet'").fetchone()
            assert aci['pubchem_cid'] == '135398513' and aci['structure_url'] != '' and aci['pubchem_lookup_failed'] == 0
            assert fos['pubchem_cid'] == '' and fos['pubchem_lookup_failed'] == 1

            # Complete Aciclovir and failed Foscarnet are both skipped on rerun
            conn.execute("UPDATE drug SET pubchem_lookup_failed = 0 WHERE name='Foscarnet'")
            conn.commit()
            with patch('respro.db.drugs.lookup_drug', return_value=LookupResult.not_found()) as mocked_lookup, \
                 patch('respro.db.drugs.lookup_summary', return_value=LookupResult.not_found()):
                _get_drugs_from_pubchem(conn, project_id=1)
            mocked_lookup.assert_called_once_with('Foscarnet')

            # Existing CID with missing description is re-queried
            conn.execute("UPDATE drug SET description = '' WHERE name='Aciclovir'")
            conn.commit()
            with patch('respro.db.drugs.lookup_drug', side_effect=_se), \
                 patch('respro.db.drugs.lookup_summary', return_value=LookupResult.not_found()):
                _get_drugs_from_pubchem(conn, project_id=1)
            assert conn.execute("SELECT description FROM drug WHERE name='Aciclovir'").fetchone()['description'] == 'Antiviral drug.'
        finally:
            conn.close()

    @pytest.mark.parametrize(
        'pubchem_res,wiki_res,exp_url,exp_desc,exp_failed',
        [
            (LookupResult.found(_SUBSTANCE_REC), LookupResult.not_found(), _SUBSTANCE_REC.url, 'Nirsevimab', 0),
            (LookupResult.not_found(), LookupResult.found('Monoclonal antibody.'), '', 'Monoclonal antibody.', 0),
            (LookupResult.not_found(), LookupResult.not_found(), '', '', 1),
        ],
    )
    def test_fallback_chain_outcomes_and_rerun_skip(
        self, tmp_path: Path, pubchem_res: LookupResult, wiki_res: LookupResult,
        exp_url: str, exp_desc: str, exp_failed: int,
    ) -> None:
        conn = _make_drug_db(tmp_path, ['nirsevimab'])
        try:
            with patch('respro.db.drugs.lookup_drug', return_value=pubchem_res), \
                 patch('respro.db.drugs.lookup_summary', return_value=wiki_res):
                _get_drugs_from_pubchem(conn, project_id=1)

            row = conn.execute("SELECT pubchem_cid, pubchem_url, description, structure_url, pubchem_lookup_failed FROM drug WHERE name='nirsevimab'").fetchone()
            assert (row['pubchem_cid'], row['pubchem_url'], row['description'], row['structure_url'], row['pubchem_lookup_failed']) == (
                '', exp_url, exp_desc, '', exp_failed,
            )

            # Second run must skip (complete or definitively failed)
            m_drug, m_wiki = MagicMock(), MagicMock()
            with patch('respro.db.drugs.lookup_drug', m_drug), patch('respro.db.drugs.lookup_summary', m_wiki):
                _get_drugs_from_pubchem(conn, project_id=1)
            m_drug.assert_not_called()
            m_wiki.assert_not_called()
        finally:
            conn.close()

    @pytest.mark.parametrize(
        'first_pubchem,first_wiki,second_pubchem,second_wiki,exp_desc',
        [
            (LookupResult.error(), LookupResult.error(), LookupResult.found(_SUBSTANCE_REC), LookupResult.not_found(), 'Nirsevimab'),
            (LookupResult.not_found(), LookupResult.error(), LookupResult.not_found(), LookupResult.found('Antibody.'), 'Antibody.'),
        ],
    )
    def test_transient_failures_not_flagged_and_retried(
        self, tmp_path: Path, first_pubchem: LookupResult, first_wiki: LookupResult,
        second_pubchem: LookupResult, second_wiki: LookupResult, exp_desc: str,
    ) -> None:
        conn = _make_drug_db(tmp_path, ['nirsevimab'])
        try:
            with patch('respro.db.drugs.lookup_drug', return_value=first_pubchem), \
                 patch('respro.db.drugs.lookup_summary', return_value=first_wiki):
                _get_drugs_from_pubchem(conn, project_id=1)
            row = conn.execute("SELECT description, pubchem_lookup_failed FROM drug WHERE name='nirsevimab'").fetchone()
            assert row['description'] == '' and row['pubchem_lookup_failed'] == 0

            with patch('respro.db.drugs.lookup_drug', return_value=second_pubchem), \
                 patch('respro.db.drugs.lookup_summary', return_value=second_wiki):
                _get_drugs_from_pubchem(conn, project_id=1)
            row2 = conn.execute("SELECT description, pubchem_lookup_failed FROM drug WHERE name='nirsevimab'").fetchone()
            assert row2['description'] == exp_desc and row2['pubchem_lookup_failed'] == 0
        finally:
            conn.close()


# ── Rendered report card for an SID-only drug ────────────────────────────────

class TestSubstanceOnlyDrugReportCard:
    def test_sid_only_card_renders_link_and_description_without_structure_button(self) -> None:
        rule = ResistanceRule(
            id=1, feature_name='F', feature_id=1, drug_name='nirsevimab', drug_id=1,
            reference_identifier='ref', position=1, reference='K', mutation='R', phenotype='resistant',
        )
        feat = FeatureRecord(
            id=1, reference_id=1, name='F', protein='F', start=0, end=9, strand='+',
            codon_start=0, nt_sequence='ATGAAAGCT',
        )
        ann = AnnotatedVariant(
            variant=VariantCall(chrom='ref', pos=4, ref='A', alt='G', allele_freq=1.0, depth=100),
            feature_name='F', codon_pos=1, ref_aa='K', alt_aa='R', consequence='missense',
            af_bin='high', rule_matches=[rule],
        )
        result = make_profiling_result(
            project_name='T', reference_name='ref', reference_length_nt=1000, sample_name='S1',
            vcf_name='test.vcf', total_variants=1, variants_in_cds=1, resistance_hits=1,
            annotations=[ann], query_sequence='ATGAAAGCT',
            feature_matches=[FeatureMatch(
                feature=feat, identity=1.0, cds_coverage=1.0, query_coverage=1.0,
                query_start=0, query_end=9, strand='+', cigar='9M', cds_start=0,
            )],
        )
        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE drug (id INTEGER PRIMARY KEY, name TEXT, pubchem_url TEXT DEFAULT '', description TEXT DEFAULT '', structure_url TEXT DEFAULT '')")
        conn.execute(
            "INSERT INTO drug (name, pubchem_url, description, structure_url) VALUES "
            "('nirsevimab', 'https://pubchem.ncbi.nlm.nih.gov/substance/381128205', "
            "'Nirsevimab is a monoclonal antibody for RSV prophylaxis.', '')"
        )
        conn.commit()
        html = render_html(result, similarity_high=1, similarity_moderate=0, project_conn=conn)
        conn.close()

        assert 'href="https://pubchem.ncbi.nlm.nih.gov/substance/381128205"' in html
        assert 'Nirsevimab is a monoclonal antibody for RSV prophylaxis.' in html
        assert 'data-structure-url="' not in html
