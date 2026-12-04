"""Tests for interpretation algorithm validation, persistence, drug aliases, and drug assessment."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from respro.core.algorithms import compute_drug_assessment, validate_interpretation_algorithms
from respro.db.algorithms import (
    apply_drug_alias_mappings,
    load_interpretation_algorithms,
    store_interpretation_algorithms,
)
from respro.db.project_metadata import load_metadata_json
from respro.db.schema import create_schema


@pytest.fixture()
def project_db(tmp_path: Path) -> sqlite3.Connection:
    conn = create_schema(tmp_path / 'project.db')
    conn.execute("INSERT INTO project (name, schema_version, uuid) VALUES ('test', 1, 'test-uuid')")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def project_id(project_db: sqlite3.Connection) -> int:
    return int(project_db.execute('SELECT id FROM project LIMIT 1').fetchone()['id'])


def _drug(**overrides: Any) -> dict[str, Any]:
    """Build a drug-summary entry, translating convenience *_count kwargs to rank_counts."""
    legacy_to_rank = {
        'resistant_count': 5,
        'intermediate_count': 4,
        'low_level_resistance_count': 3,
        'sensitive_count': 1,
        'contradictory_count': -1,
    }
    rank_counts: dict[int, int] = {}
    for key, rank in legacy_to_rank.items():
        if key in overrides:
            val = overrides.pop(key)
            if val:
                rank_counts[rank] = val
    base: dict[str, Any] = {
        'hit_count': 0,
        'rank_counts': rank_counts,
        'score_total': 0.0,
        'ic50_values': [],
        'fold_ic50_values': [],
    }
    base.update(overrides)
    return base


class TestValidateInterpretationAlgorithms:
    """Schema, method, label, monotonicity, duplicate, and override validation."""

    @pytest.mark.parametrize(
        'algorithms',
        [
            pytest.param([{'name': 'drug_groups', 'groups': {'Nucleoside Analogues': ['ACV', 'PCV'], 'Pyrophosphate Analogues': ['FOS']}}], id='drug_groups'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_phenotype'}], id='by_phenotype'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 5}}], id='by_score_minimal'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 10, 'intermediate': 3}}], id='by_score_no_rank1'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'susceptible': 0, 'intermediate': 3, 'resistant': 10}}], id='by_score_rank1_zero'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'low-level resistance': 1}}], id='by_score_low_level_only'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'intermediate': 5}}], id='by_score_intermediate_only'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'susceptible': 1}}], id='by_score_susceptible_only'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}], id='by_ic50'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_fold_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}], id='by_fold_ic50'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 5.0}}], id='numeric_intermediate_no_resistant'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'low-level resistance': 3.0}}], id='numeric_low_level_no_resistant'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'low-level resistance': 3.0, 'resistant': 3.0}}], id='numeric_equal_thresholds'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'low-level resistance': 3.0, 'resistant': 10.0}}], id='numeric_ordered_thresholds'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'sensitive': 5.0, 'resistant': 10.0}}], id='distinct_same_rank_labels'),
            pytest.param([{'name': 'drug_alias', 'groups': {'Aciclovir': 'ACV', 'Ganciclovir': 'GCV'}}], id='drug_alias'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['frameshift'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], id='effect_as_resistant_single'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['frameshift', 'stop_gained', 'stop_lost', 'start_lost', 'insertion', 'deletion'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], id='effect_as_resistant_all'),
            pytest.param([{'name': 'drug_groups', 'groups': {'G1': ['DrugA']}}, {'name': 'drug_interpretation', 'method': 'by_phenotype'}], id='multiple_algorithms_coexist'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_phenotype'}, {'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 5}}], id='multiple_methods_coexist'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1, 'intermediate': 1}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'resistant': 2, 'intermediate': 1}}]}], id='override_by_score'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'low-level resistance': 2}}]}], id='override_no_resistant'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 3.0}, 'drug_thresholds': [{'reference': 'ref1', 'drug': 'ACV', 'thresholds': {'resistant': 5.0, 'intermediate': 2.0}}]}], id='override_with_reference'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'susceptible': 0.0, 'intermediate': 5.0}}]}], id='override_numeric_no_resistant'),
        ],
    )
    def test_valid_configs_round_trip(self, algorithms: list[dict]) -> None:
        assert validate_interpretation_algorithms(algorithms) == algorithms

    @pytest.mark.parametrize(
        ('raw_thresholds', 'expected_keys'),
        [
            pytest.param({5: 1, 3: 1}, {'resistant', 'low-level resistance'}, id='bare_int_ranks'),
            pytest.param({'4': 1, 'resistant': 1}, {'intermediate', 'resistant'}, id='bare_str_rank'),
            pytest.param({'Resistant': 1, 'Low-Level Resistance': 1}, {'resistant', 'low-level resistance'}, id='verbatim_lowercased'),
        ],
    )
    def test_threshold_key_normalization(self, raw_thresholds: dict, expected_keys: set[str]) -> None:
        res = validate_interpretation_algorithms([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': raw_thresholds}])
        assert set(res[0]['thresholds'].keys()) == expected_keys

    def test_normalization_strips_effect_whitespace_and_resolves_override_ranks(self) -> None:
        eff = validate_interpretation_algorithms([{
            'name': 'effect_as_resistant',
            'rules': [{'feature': ' UL23 ', 'effect': [' frameshift '], 'reference': ' NC_001806 ', 'drug': ' Aciclovir '}],
        }])
        assert eff[0]['rules'][0] == {'feature': 'UL23', 'effect': ['frameshift'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}

        ov = validate_interpretation_algorithms([{
            'name': 'drug_interpretation', 'method': 'by_ic50',
            'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 3.0},
            'drug_thresholds': [{'drug': 'ACV', 'thresholds': {5: 5.0, 4: 2.0}}],
        }])
        assert set(ov[0]['drug_thresholds'][0]['thresholds'].keys()) == {'resistant', 'intermediate'}

    @pytest.mark.parametrize(
        ('algorithms', 'match'),
        [
            pytest.param({'name': 'drug_groups'}, 'must be a list', id='non_list'),
            pytest.param(['not_a_dict'], 'must be a dict', id='non_dict_item'),
            pytest.param([{'name': 'mystery_algo'}], 'Unknown algorithm name', id='unknown_name'),
            pytest.param([{'name': 'frameshift_as_resistant', 'rules': [{'feature': 'UL23', 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'Unknown algorithm name', id='removed_frameshift_algo'),
            pytest.param([{'name': 'drug_groups', 'groups': {'G1': ['A']}}, {'name': 'drug_groups', 'groups': {'G2': ['B']}}], "Duplicate algorithm name 'drug_groups'", id='dup_algo_name'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_phenotype'}, {'name': 'drug_interpretation', 'method': 'by_phenotype'}], "Duplicate drug_interpretation method 'by_phenotype'", id='dup_interp_method'),
            pytest.param([{'name': 'drug_groups', 'groups': {'GroupA': []}}], 'non-empty list', id='empty_drug_group'),
            pytest.param([{'name': 'drug_groups', 'groups': {'GroupA': ['ACV'], 'GroupB': ['ACV', 'PCV']}}], "drug 'ACV' appears in both", id='dup_drug_across_groups'),
            pytest.param([{'name': 'drug_alias', 'groups': {}}], 'non-empty dict', id='empty_alias_groups'),
            pytest.param([{'name': 'drug_alias', 'groups': {'': 'ACV'}}], 'non-empty string', id='empty_alias_key'),
            pytest.param([{'name': 'drug_alias', 'groups': {'Aciclovir': ''}}], 'non-empty string', id='empty_alias_val'),
            pytest.param([{'name': 'drug_alias', 'groups': {'Aciclovir': 'ACV', 'Acyclovir': 'ACV'}}], 'duplicated across canonical names', id='dup_alias_val'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_magic', 'thresholds': {'resistant': 1}}], '"method" must be', id='invalid_method'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_phenotype', 'thresholds': {'resistant': 1}}], 'by_phenotype', id='by_phenotype_thresholds'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_phenotype', 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'resistant': 2}}]}], 'by_phenotype', id='by_phenotype_overrides'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'resistant': 10.0, 'intermediate': 3.0}}], 'rank-1', id='ic50_no_rank1'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_fold_ic50', 'thresholds': {'resistant': 10.0, 'intermediate': 3.0}}], 'rank-1', id='fold_ic50_no_rank1'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1.5}}], 'positive integer', id='score_non_int'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 0}}], 'positive integer', id='score_zero'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {}}], 'at least one severity label', id='empty_thresholds'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'unknown': 1}}], 'at least one severity label', id='only_unknown_label'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'r': 1}}], 'Unknown phenotype label', id='shorthand_r'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'s': 1}}], 'Unknown phenotype label', id='shorthand_s'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'res': 1, 'resistant': 1}}], 'Unknown phenotype label', id='shorthand_res'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 'high'}}], 'positive number', id='ic50_non_number'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': float('nan'), 'resistant': 5.0}}], None, id='ic50_nan'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': -1.0, 'resistant': 5.0}}], None, id='ic50_negative'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_fold_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 2.0, 'intermediate': 3.0}}], 'non-decreasing with rank', id='fold_non_monotonic'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'low-level resistance': 3.0, 'resistant': 2.0}}], 'non-decreasing with rank', id='ic50_non_monotonic'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'1': 0.0, 'susceptible': 5.0, 'resistant': 10.0}}], 'duplicate.*susceptible', id='rank_label_collision'),
            # effect_as_resistant errors
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['frameshift'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}, {'feature': 'UL23', 'effect': ['stop_gained'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'duplicate rule tuple', id='effect_dup_tuple'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': [], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'effect.*non-empty list', id='effect_empty_list'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], "missing required key 'effect'", id='effect_missing_key'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': 'frameshift', 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'effect.*non-empty list', id='effect_not_list'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['nonsense'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'invalid value', id='effect_nonsense'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['missense'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'invalid value', id='effect_missense'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['synonymous'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'invalid value', id='effect_synonymous'),
            pytest.param([{'name': 'effect_as_resistant', 'rules': [{'feature': 'UL23', 'effect': ['unknown'], 'reference': 'NC_001806', 'drug': 'Aciclovir'}]}], 'invalid value', id='effect_unknown'),
            # drug_thresholds override errors
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'unknown': 1}}]}], 'at least one severity label', id='override_no_severity'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'thresholds': {'resistant': 2}}]}], 'must be a non-empty string', id='override_missing_drug'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'drug': '  ', 'thresholds': {'resistant': 2}}]}], 'must be a non-empty string', id='override_blank_drug'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'resistant': 1.5}}]}], 'must be a positive integer', id='override_score_non_int'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 3.0}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'resistant': 'high'}}]}], 'must be a positive number', id='override_ic50_non_num'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'intermediate': 3.0}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'resistant': 2.0, 'intermediate': 3.0}}]}], 'non-decreasing with rank', id='override_non_monotonic'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'susceptible': 0.0, 'resistant': 1.0, 'low-level resistance': 5.0}}]}], 'non-decreasing with rank', id='override_multi_tier_non_monotonic'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'5': 5.0, 'resistant': 2.0}}]}], 'duplicate.*resistant', id='override_rank_collision'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'reference': 'ref1', 'drug': 'ACV', 'thresholds': {'resistant': 2}}, {'reference': 'ref1', 'drug': 'ACV', 'thresholds': {'resistant': 3}}]}], 'duplicate', id='override_dup_ref_drug'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'drug': 'ACV', 'thresholds': {'resistant': 2}}, {'drug': 'ACV', 'thresholds': {'resistant': 3}}]}], 'duplicate', id='override_dup_drug'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'reference': 'NC_001345', 'drug': 'ACV', 'thresholds': {'resistant': 2}}, {'reference': 'NC_001345.1', 'drug': 'ACV', 'thresholds': {'resistant': 3}}]}], 'duplicate', id='override_dup_accession_ver'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': {'drug': 'ACV', 'thresholds': {'resistant': 2}}}], 'must be a list', id='override_not_list'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': ['ACV']}], 'must be a dict', id='override_item_not_dict'),
            pytest.param([{'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 1}, 'drug_thresholds': [{'reference': '', 'drug': 'ACV', 'thresholds': {'resistant': 2}}]}], 'must be a non-empty string', id='override_empty_ref'),
        ],
    )
    def test_invalid_configs_rejected(self, algorithms: Any, match: str | None) -> None:
        with pytest.raises(ValueError, match=match):
            validate_interpretation_algorithms(algorithms)

    def test_non_monotonic_score_error_is_not_integer_error(self) -> None:
        cfg = {'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'susceptible': 0, 'intermediate': 20, 'resistant': 10}}
        with pytest.raises(ValueError) as exc_info:
            validate_interpretation_algorithms([cfg])
        assert 'integer' not in str(exc_info.value).lower()


class TestStoreLoadAndAliases:
    """DB persistence for interpretation algorithms, metadata.json loading, and drug_alias updates."""

    def test_store_load_replace_and_empty(self, project_db: sqlite3.Connection, project_id: int) -> None:
        assert load_interpretation_algorithms(project_db, project_id) == []

        first = [{'name': 'drug_groups', 'groups': {'Nucleoside Analogues': ['ACV', 'PCV']}}]
        store_interpretation_algorithms(project_db, project_id, first)
        project_db.commit()
        assert load_interpretation_algorithms(project_db, project_id) == first

        second = [
            {'name': 'drug_interpretation', 'method': 'by_phenotype'},
            {'name': 'drug_interpretation', 'method': 'by_score', 'thresholds': {'resistant': 5}},
        ]
        store_interpretation_algorithms(project_db, project_id, second)
        project_db.commit()
        assert load_interpretation_algorithms(project_db, project_id) == second

    def test_load_metadata_json_with_and_without_algorithms(self, tmp_path: Path) -> None:
        p = tmp_path / 'metadata.json'
        p.write_text(json.dumps({'description': 'test project', 'interpretation_algorithms': [{'name': 'drug_groups', 'groups': {'Nucleoside Analogues': ['ACV']}}]}), encoding='utf-8')
        payload, algos = load_metadata_json(p)
        assert payload.get('metadata_description') == 'test project'
        assert len(algos) == 1 and algos[0]['name'] == 'drug_groups'

        p.write_text(json.dumps({'description': 'none'}), encoding='utf-8')
        assert load_metadata_json(p)[1] == []

        p.write_text(json.dumps({'interpretation_algorithms': [{'name': 'does_not_exist'}]}), encoding='utf-8')
        with pytest.raises(ValueError, match='Unknown algorithm name'):
            load_metadata_json(p)

    def test_apply_drug_alias_mappings_case_missing_and_project_scoping(self, tmp_path: Path) -> None:
        conn = create_schema(tmp_path / 'aliases.db')
        try:
            proj_a = int(conn.execute("INSERT INTO project (name, schema_version, uuid) VALUES ('A', 1, 'uuid-a')").lastrowid)
            proj_b = int(conn.execute("INSERT INTO project (name, schema_version, uuid) VALUES ('B', 1, 'uuid-b')").lastrowid)
            conn.execute("INSERT INTO drug (project_id, name) VALUES (?, 'aciclovir')", (proj_a,))
            conn.execute("INSERT INTO drug (project_id, name) VALUES (?, 'Ganciclovir')", (proj_a,))
            conn.execute("INSERT INTO drug (project_id, name) VALUES (?, 'Aciclovir')", (proj_b,))
            conn.commit()

            cfg = {'name': 'drug_alias', 'groups': {'Aciclovir': 'ACV', 'Ganciclovir': 'GCV', 'MissingDrug': 'MD'}}
            updated = apply_drug_alias_mappings(conn, proj_a, cfg)
            conn.commit()

            assert updated == 2
            rows_a = [dict(r) for r in conn.execute('SELECT name, alias FROM drug WHERE project_id = ? ORDER BY name', (proj_a,)).fetchall()]
            assert rows_a == [{'name': 'Ganciclovir', 'alias': 'GCV'}, {'name': 'aciclovir', 'alias': 'ACV'}]
            row_b = conn.execute('SELECT alias FROM drug WHERE project_id = ?', (proj_b,)).fetchone()
            assert row_b['alias'] == ''
        finally:
            conn.close()


class TestComputeDrugAssessment:
    """Single-method, rank-based, multi-tier, multi-method, tier-1 precedence, and override assessments."""

    @pytest.mark.parametrize(
        ('drug_kw', 'expected'),
        [
            pytest.param({'hit_count': 2, 'resistant_count': 1}, 'resistant', id='resistant_hit'),
            pytest.param({'hit_count': 1, 'low_level_resistance_count': 1}, 'low-level resistance', id='low_level_hit'),
            pytest.param({'hit_count': 2, 'resistant_count': 1, 'low_level_resistance_count': 1}, 'resistant', id='highest_rank_wins'),
            pytest.param({'hit_count': 1, 'contradictory_count': 1}, 'contradictory', id='contradictory_only'),
            pytest.param({'hit_count': 5, 'sensitive_count': 1, 'contradictory_count': 4}, 'contradictory', id='contradictory_beats_susceptible'),
            pytest.param({'hit_count': 5, 'resistant_count': 1, 'contradictory_count': 4}, 'resistant', id='resistant_beats_contradictory'),
            pytest.param({'hit_count': 1, 'sensitive_count': 1}, 'susceptible', id='susceptible_only'),
            pytest.param({'hit_count': 0}, 'susceptible', id='zero_hits_default'),
            pytest.param({'hit_count': 0, 'tier1_label': 'sensitive'}, 'sensitive', id='zero_hits_tier1_label'),
            pytest.param({'hit_count': 1, 'tier1_label': 'sensitive'}, 'sensitive', id='unmappable_hits_tier1_label'),
        ],
    )
    def test_by_phenotype_assessments(self, drug_kw: dict, expected: str) -> None:
        final, methods = compute_drug_assessment(_drug(**drug_kw), [{'method': 'by_phenotype'}], drug_name='DrugA')
        assert final == expected
        assert len(methods) == 1
        assert methods[0]['method'] == 'by_phenotype' and methods[0]['label'] == 'Phenotype'
        assert methods[0]['assessment'] == expected

    @pytest.mark.parametrize(
        ('drug_kw', 'config', 'expected'),
        [
            # by_score
            pytest.param({'hit_count': 0, 'score_total': 0.0}, {'method': 'by_score', 'thresholds': {'resistant': 1}}, 'susceptible', id='score_zero'),
            pytest.param({'hit_count': 0, 'tier1_label': 'sensitive'}, {'method': 'by_score', 'thresholds': {'resistant': 5}}, 'sensitive', id='score_tier1_zero_hit'),
            pytest.param({'hit_count': 1, 'score_total': 1.0, 'tier1_label': 'sensitive'}, {'method': 'by_score', 'thresholds': {'resistant': 5}}, 'sensitive', id='score_below_uses_tier1'),
            pytest.param({'hit_count': 1, 'score_total': 15.0}, {'method': 'by_score', 'thresholds': {'susceptible': 0, 'intermediate': 3, 'resistant': 10}}, 'resistant', id='score_rank1_no_short_circuit'),
            pytest.param({'hit_count': 1, 'score_total': 5.0}, {'method': 'by_score', 'thresholds': {'susceptible': 0, 'intermediate': 3, 'resistant': 10}}, 'intermediate', id='score_intermediate'),
            pytest.param({'hit_count': 1, 'score_total': 1.0}, {'method': 'by_score', 'thresholds': {'susceptible': 0, 'intermediate': 3, 'resistant': 10}}, 'susceptible', id='score_below_rank1_key'),
            pytest.param({'hit_count': 1, 'score_total': 15.0}, {'method': 'by_score', 'thresholds': {'susceptible': 0, 'resistant': 10, 'high-level resistance': 20}}, 'resistant', id='score_same_rank_between'),
            # by_ic50 & by_fold_ic50
            pytest.param({'hit_count': 1, 'ic50_values': [15.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}, 'resistant', id='ic50_resistant'),
            pytest.param({'hit_count': 1, 'ic50_values': [5.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}, 'intermediate', id='ic50_intermediate'),
            pytest.param({'hit_count': 1, 'ic50_values': [1.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}, 'susceptible', id='ic50_below_rank1'),
            pytest.param({'hit_count': 1, 'ic50_values': [1.0]}, {'method': 'by_ic50', 'thresholds': {'sensitive': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}, 'sensitive', id='ic50_custom_rank1'),
            pytest.param({'hit_count': 0, 'tier1_label': 'sensitive'}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}, 'susceptible', id='ic50_thresholds_rank1_beats_tier1'),
            pytest.param({'hit_count': 1, 'ic50_values': [1.0], 'tier1_label': 'sensitive'}, {'method': 'by_ic50', 'thresholds': {'resistant': 10.0}}, 'sensitive', id='ic50_legacy_no_rank1_uses_tier1'),
            pytest.param({'hit_count': 1, 'ic50_values': [15.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'high-level resistance': 20.0}}, 'resistant', id='ic50_same_rank_between'),
            pytest.param({'hit_count': 1, 'ic50_values': [25.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0, 'high-level resistance': 20.0}}, 'high-level resistance', id='ic50_same_rank_above'),
            pytest.param({'hit_count': 1, 'ic50_values': [4.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'low-level resistance': 5.0}}, 'intermediate', id='ic50_cross_rank_alpha'),
            pytest.param({'hit_count': 1, 'ic50_values': [6.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 5.0}}, 'intermediate', id='ic50_no_resistant_above'),
            pytest.param({'hit_count': 1, 'ic50_values': [3.0]}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 5.0}}, 'susceptible', id='ic50_no_resistant_below'),
            pytest.param({'hit_count': 1, 'fold_ic50_values': [1.0]}, {'method': 'by_fold_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}}, 'susceptible', id='fold_ic50_below'),
            pytest.param({'hit_count': 1}, {'method': 'by_fold_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}}, 'susceptible', id='fold_ic50_no_values'),
        ],
    )
    def test_numeric_and_score_assessments(self, drug_kw: dict, config: dict, expected: str) -> None:
        final, methods = compute_drug_assessment(_drug(**drug_kw), [config])
        assert final == expected
        assert methods[0]['assessment'] == expected

    def test_multi_method_strongest_wins_and_tier1_consistency(self) -> None:
        # All four methods return 'sensitive' for zero-hit drug with sensitive rank-1 keys.
        all_four = [
            {'method': 'by_phenotype'},
            {'method': 'by_score', 'thresholds': {'sensitive': 0, 'resistant': 5}},
            {'method': 'by_ic50', 'thresholds': {'sensitive': 0.0, 'intermediate': 3.0, 'resistant': 10.0}},
            {'method': 'by_fold_ic50', 'thresholds': {'sensitive': 0.0, 'intermediate': 3.0, 'resistant': 10.0}},
        ]
        final, methods = compute_drug_assessment(_drug(hit_count=0, tier1_label='sensitive'), all_four)
        assert final == 'sensitive' and [m['assessment'] for m in methods] == ['sensitive'] * 4

        pair = [{'method': 'by_phenotype'}, {'method': 'by_score', 'thresholds': {'resistant': 5, 'intermediate': 2}}]
        assert compute_drug_assessment(_drug(hit_count=2, resistant_count=1, score_total=3.0), pair)[0] == 'resistant'
        assert compute_drug_assessment(_drug(hit_count=1, sensitive_count=1, score_total=3.0), pair)[0] == 'intermediate'
        assert compute_drug_assessment(_drug(hit_count=2, contradictory_count=1, score_total=3.0), pair)[0] == 'intermediate'
        assert compute_drug_assessment(_drug(hit_count=2, resistant_count=1, contradictory_count=1, score_total=6.0), pair)[0] == 'resistant'
        assert compute_drug_assessment(_drug(hit_count=1, contradictory_count=1, score_total=1.0), pair)[0] == 'contradictory'

        triple = [
            {'method': 'by_phenotype'},
            {'method': 'by_score', 'thresholds': {'resistant': 5}},
            {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'intermediate': 3.0, 'resistant': 10.0}},
        ]
        final3, methods3 = compute_drug_assessment(_drug(hit_count=3, resistant_count=1, sensitive_count=2, score_total=1.0, ic50_values=[15.0]), triple)
        assert final3 == 'resistant' and len(methods3) == 3

        no_data = [{'method': 'by_phenotype'}, {'method': 'by_ic50', 'thresholds': {'susceptible': 0.0, 'resistant': 10.0}}]
        final_nd, methods_nd = compute_drug_assessment(_drug(hit_count=1, sensitive_count=1), no_data)
        assert final_nd == 'susceptible' and [m['assessment'] for m in methods_nd] == ['susceptible', 'susceptible']

    @pytest.mark.parametrize(
        ('override', 'ref', 'expected'),
        [
            pytest.param({'reference': 'ref1', 'drug': 'ACV', 'thresholds': {'resistant': 1}}, 'ref1', 'resistant', id='ref_drug_match'),
            pytest.param({'reference': 'ref2', 'drug': 'ACV', 'thresholds': {'resistant': 1}}, 'ref1', 'susceptible', id='ref_mismatch_uses_global'),
            pytest.param({'drug': 'ACV', 'thresholds': {'resistant': 1}}, 'ref1', 'resistant', id='drug_only_match'),
        ],
    )
    def test_drug_thresholds_overrides_in_assessment(self, override: dict, ref: str, expected: str) -> None:
        cfg = [{'method': 'by_score', 'thresholds': {'resistant': 2}, 'drug_thresholds': [override]}]
        final, _ = compute_drug_assessment(_drug(hit_count=1, score_total=1.0), cfg, reference_name=ref, drug_name='ACV')
        assert final == expected
