"""Tests for the NCBI E-utilities and CrossRef publication metadata clients."""

from __future__ import annotations

import urllib.error
from email.message import Message
from unittest.mock import patch

import pytest

from respro.io.http import LookupResult, parse_retry_after
from respro.io.publications import (
    fetch_publication_metadata,
    fetch_pubmed_id_for_doi,
    fetch_pubmed_metadata,
    normalize_doi_token,
)
from tests.helpers.http import mock_json_response


def _http_err(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    hdrs: Message | None = None
    if retry_after is not None:
        hdrs = Message()
        hdrs['Retry-After'] = retry_after
    return urllib.error.HTTPError(url='', code=code, msg='Err', hdrs=hdrs, fp=None)  # type: ignore[arg-type]


_ESUMMARY_WITH_DOI = {
    'result': {
        '12345678': {
            'title': 'Some antiviral resistance study.',
            'articleids': [{'idtype': 'pubmed', 'value': '12345678'}, {'idtype': 'doi', 'value': '10.1234/xyz'}],
        }
    }
}
_ESUMMARY_WITH_AUTHORS = {
    'result': {
        '12345678': {
            'title': 'Some antiviral resistance study.',
            'authors': [{'name': 'Smith J'}, {'name': 'Doe A'}],
            'fulljournalname': 'Journal of Virology',
            'pubdate': '2021 Jan 15',
            'articleids': [{'idtype': 'pubmed', 'value': '12345678'}, {'idtype': 'doi', 'value': '10.1234/xyz'}],
        }
    }
}
_CROSSREF_WITH_AUTHORS = {
    'message': {
        'title': ['A CrossRef Title'],
        'author': [{'family': 'Smith', 'given': 'J.'}, {'family': 'Doe', 'given': 'A.'}],
        'container-title': ['Antimicrobial Agents and Chemotherapy'],
        'published': {'date-parts': [[2022, 3, 1]]},
        'issued': {'date-parts': [[2022]]},
    }
}


# ── fetch_pubmed_metadata ─────────────────────────────────────────────────────

class TestFetchPubmedMetadata:
    @pytest.mark.parametrize(
        'pmid,payload,expected',
        [
            ('12345678', _ESUMMARY_WITH_DOI, {'title': 'Some antiviral resistance study.', 'doi': '10.1234/xyz', 'first_author': '', 'year': '', 'journal': ''}),
            ('99999999', {'result': {'99999999': {'title': 'Old paper without a DOI.', 'articleids': [{'idtype': 'pubmed', 'value': '99999999'}]}}}, {'title': 'Old paper without a DOI.', 'doi': '', 'first_author': '', 'year': '', 'journal': ''}),
            ('1', {'result': {'1': {'articleids': []}}}, {'title': '', 'doi': '', 'first_author': '', 'year': '', 'journal': ''}),
            ('33055248', {'result': {'33055248': {'title': '<i>In Vitro</i> Profiling of Laninamivir-Resistant Substitutions', 'articleids': []}}}, {'title': 'In Vitro Profiling of Laninamivir-Resistant Substitutions', 'doi': '', 'first_author': '', 'year': '', 'journal': ''}),
            ('12345678', _ESUMMARY_WITH_AUTHORS, {'title': 'Some antiviral resistance study.', 'doi': '10.1234/xyz', 'first_author': 'Smith J', 'year': '2021', 'journal': 'Journal of Virology'}),
            ('1', {'result': {'1': {'title': 'T', 'pubdate': '1998', 'authors': [{'name': 'Lee K'}], 'articleids': []}}}, {'title': 'T', 'doi': '', 'first_author': 'Lee K', 'year': '1998', 'journal': ''}),
        ],
    )
    def test_parses_metadata_and_rich_fields(self, pmid: str, payload: dict, expected: dict) -> None:
        with patch('urllib.request.urlopen', return_value=mock_json_response(payload)):
            assert fetch_pubmed_metadata(pmid) == expected

    @pytest.mark.parametrize(
        'patch_kw',
        [
            {'side_effect': _http_err(500)},
            {'side_effect': OSError('no network')},
            {'return_value': mock_json_response({'foo': 'bar'})},
            {'return_value': mock_json_response({'result': {'12345678': {'title': 'x', 'articleids': {}}}})},
        ],
    )
    def test_returns_none_on_error_or_malformed_json(self, patch_kw: dict) -> None:
        with patch('urllib.request.urlopen', **patch_kw):
            assert fetch_pubmed_metadata('12345678') is None

    def test_retries_on_429_and_gives_up_when_exhausted(self) -> None:
        rl = _http_err(429, retry_after='0')
        with patch('urllib.request.urlopen', side_effect=[rl, mock_json_response(_ESUMMARY_WITH_DOI)]), \
             patch('time.sleep') as mock_sleep:
            res = fetch_pubmed_metadata('12345678')
        assert res is not None and res['doi'] == '10.1234/xyz'
        mock_sleep.assert_called_once_with(0.0)

        with patch('urllib.request.urlopen', side_effect=[rl] * 4), patch('time.sleep') as mock_sleep:
            assert fetch_pubmed_metadata('12345678') is None
        assert mock_sleep.call_count == 3


# ── fetch_publication_metadata (CrossRef) ────────────────────────────────────

class TestFetchPublicationMetadata:
    @pytest.mark.parametrize(
        'raw_title,expected_title',
        [
            ('A CrossRef Title', 'A CrossRef Title'),
            ('  Trimmed Title  ', 'Trimmed Title'),
            (
                'Drug susceptibility surveillance in the <scp>U</scp>nited <scp>S</scp>tates: application of the <scp>WHO</scp> criteria',
                'Drug susceptibility surveillance in the United States: application of the WHO criteria',
            ),
            (
                '... during the 2011\n                    <scp>S</scp>\n                    outhern\n                    <scp>H</scp>\n                    emisphere season',
                '... during the 2011 Southern Hemisphere season',
            ),
            (
                'Progressive emergence of an oseltamivir‐resistant <scp>A</scp>(<scp>H</scp>3<scp>N</scp>2) virus',
                'Progressive emergence of an oseltamivir‐resistant A(H3N2) virus',
            ),
            ('Variants Selected<i>In Vitro</i>with Laninamivir', 'Variants Selected In Vitro with Laninamivir'),
            ('application of the <scp>WHO</scp> antiviral criteria', 'application of the WHO antiviral criteria'),
        ],
    )
    def test_title_cleanup_and_jats_stripping(self, raw_title: str, expected_title: str) -> None:
        with patch('urllib.request.urlopen', return_value=mock_json_response({'message': {'title': [raw_title]}})):
            assert fetch_publication_metadata('10.1234/xyz') == {
                'title': expected_title, 'first_author': '', 'year': '', 'journal': '',
            }

    @pytest.mark.parametrize(
        'payload,expected',
        [
            (_CROSSREF_WITH_AUTHORS, {'title': 'A CrossRef Title', 'first_author': 'Smith', 'year': '2022', 'journal': 'Antimicrobial Agents and Chemotherapy'}),
            (
                {'message': {'title': ['T'], 'author': [{'family': 'Ng', 'given': 'P.'}], 'container-title': ['JCM'], 'issued': {'date-parts': [[2019, 6]]}}},
                {'title': 'T', 'first_author': 'Ng', 'year': '2019', 'journal': 'JCM'},
            ),
        ],
    )
    def test_rich_fields_and_issued_fallback(self, payload: dict, expected: dict) -> None:
        with patch('urllib.request.urlopen', return_value=mock_json_response(payload)):
            assert fetch_publication_metadata('10.1234/xyz') == expected

    @pytest.mark.parametrize(
        'patch_kw',
        [
            {'side_effect': _http_err(404)},
            {'side_effect': OSError('no network')},
            {'return_value': mock_json_response({'message': {'title': []}})},
            {'return_value': mock_json_response({'message': {'title': 'not-a-list'}})},
        ],
    )
    def test_returns_none_on_error_or_empty_title(self, patch_kw: dict) -> None:
        with patch('urllib.request.urlopen', **patch_kw):
            assert fetch_publication_metadata('10.1234/xyz') is None

    def test_retries_on_429(self) -> None:
        rl = _http_err(429, retry_after='0')
        with patch('urllib.request.urlopen', side_effect=[rl, mock_json_response({'message': {'title': ['A CrossRef Title']}})]), \
             patch('time.sleep') as mock_sleep:
            res = fetch_publication_metadata('10.1234/xyz')
        assert res is not None and res['title'] == 'A CrossRef Title'
        mock_sleep.assert_called_once_with(0.0)


# ── fetch_pubmed_id_for_doi & HTTP helpers ───────────────────────────────────

class TestFetchPubmedIdForDoiAndHelpers:
    @pytest.mark.parametrize('doi_in', ['10.1234/xyz', 'doi.org/10.1234/xyz'])
    def test_returns_pmid_on_success(self, doi_in: str) -> None:
        payload = {'records': [{'doi': '10.1234/xyz', 'pmid': '12345678'}]}
        with patch('urllib.request.urlopen', return_value=mock_json_response(payload)):
            assert fetch_pubmed_id_for_doi(doi_in) == '12345678'

    @pytest.mark.parametrize(
        'patch_kw',
        [
            {'return_value': mock_json_response({'records': [{'doi': '10.1234/xyz'}]})},
            {'return_value': mock_json_response({'records': []})},
            {'return_value': mock_json_response({'records': {'pmid': '12345678'}})},
            {'side_effect': _http_err(500)},
            {'side_effect': _http_err(400)},
            {'side_effect': OSError('no network')},
        ],
    )
    def test_returns_none_on_missing_or_error(self, patch_kw: dict) -> None:
        with patch('urllib.request.urlopen', **patch_kw):
            assert fetch_pubmed_id_for_doi('10.1234/xyz') is None

    def test_skips_non_doi_retries_429_and_handles_null_pmid(self) -> None:
        with patch('urllib.request.urlopen') as mock_open:
            assert fetch_pubmed_id_for_doi('PMID:12345678') is None
        mock_open.assert_not_called()

        rl = _http_err(429, retry_after='0')
        payload = {'records': [{'doi': '10.1234/xyz', 'pmid': '12345678'}]}
        with patch('urllib.request.urlopen', side_effect=[rl, mock_json_response(payload)]), \
             patch('time.sleep') as mock_sleep:
            assert fetch_pubmed_id_for_doi('10.1234/xyz') == '12345678'
        mock_sleep.assert_called_once_with(0.0)

        with patch('respro.io.publications.fetch_json_lookup', return_value=LookupResult.found({'records': [{'pmid': None}]})):
            assert fetch_pubmed_id_for_doi('10.1000/abc') is None

    def test_retry_after_parsing_and_doi_normalization(self) -> None:
        assert parse_retry_after(_http_err(429, 'inf')) is None
        assert parse_retry_after(_http_err(429, 'nan')) is None
        assert parse_retry_after(_http_err(429, '9999')) == 60.0
        assert normalize_doi_token('HTTPS://DX.DOI.ORG/10.1000/ABC') == '10.1000/ABC'
