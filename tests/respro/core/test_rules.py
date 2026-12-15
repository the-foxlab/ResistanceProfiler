"""Tests for resistance rule loading, matching, combined states, formula evaluation, and Fréchet bounds."""

from __future__ import annotations

import itertools
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from respro.cli.init import init_project
from respro.cli.main import app
from respro.core.combined_snp import _compute_codon_frechet_states
from respro.core.frechet import frechet_and_bound
from respro.core.rules import (
    _indel_anchor_mismatch_warning,
    _matches_rule_alleles,
    evaluate_formula_rules,
    match_formula_rules,
    match_rules,
)
from respro.db.models import (
    AnnotatedVariant,
    CodonState,
    FormulaRuleHit,
    ProfilingResult,
    ResistanceRule,
    ResistanceRuleSet,
    ResistanceRuleSetMember,
)
from respro.db.rules_queries import load_rules
from respro.db.schema import open_project_db
from respro.report.row_helpers import collect_formula_hit_annotation_ids
from tests.conftest import TINY_REF_SEQ, write_genbank
from tests.helpers.models import make_annotation, make_rule, make_variant


def _formula_rule(
    external_id: str,
    mutation: str,
    *,
    rule_id: int = 1,
    position: int = 1,
    drug_id: int = 1,
    is_internal: bool = True,
) -> ResistanceRule:
    return make_rule(
        id=rule_id,
        feature_name='gag',
        drug_name='__formula_component__' if is_internal and drug_id == 0 else ('DrugA' if drug_id == 1 else 'DrugB'),
        drug_id=drug_id or 1,
        reference_identifier='',
        position=position,
        reference='K',
        mutation=mutation,
        external_id=external_id,
        is_internal_formula_component=is_internal,
    )


def _formula_set(expression: str, members: list[ResistanceRule]) -> ResistanceRuleSet:
    return ResistanceRuleSet(
        id=1,
        drug_name='DrugA',
        drug_id=1,
        phenotype='resistant',
        clinical_phenotype='unknown',
        group_name='Formula 1',
        logic_expression=expression,
        members=[
            ResistanceRuleSetMember(
                id=idx,
                rule_set_id=1,
                feature_name=r.feature_name,
                feature_id=r.feature_id,
                reference_identifier=r.reference_identifier,
                position=r.position,
                reference=r.reference,
                mutation=r.mutation,
                external_id=r.external_id,
            )
            for idx, r in enumerate(members, start=1)
            if r.external_id
        ],
    )


def _matched_ann(
    codon_pos: int,
    ref_aa: str,
    alt_aa: str,
    rule: ResistanceRule | None = None,
    *,
    effect_lower: float = 0.9,
    allele_freq: float | None = None,
) -> AnnotatedVariant:
    af = effect_lower if allele_freq is None else allele_freq
    ann = make_annotation(
        make_variant(chrom='ref', pos=codon_pos * 3, ref='A', alt='T', allele_freq=af, depth=100),
        feature_name='gag',
        codon_pos=codon_pos,
        ref_aa=ref_aa,
        alt_aa=alt_aa,
        rule_matches=[rule] if rule is not None else [],
    )
    if rule is not None:
        ann.rule_effect_aa_freq[rule.id] = effect_lower
    return ann


class TestLoadAndMatchRules:
    """DB rule loading, exact/indel/frameshift/INS_any matching, and sentinel isolation."""

    def test_loads_from_db(self, project_db: Path) -> None:
        conn = open_project_db(project_db)
        try:
            rules = load_rules(conn, reference_id=1)
        finally:
            conn.close()
        assert len(rules) == 1
        r = rules[0]
        assert (r.feature_name, r.drug_name, r.position, r.reference, r.mutation, r.phenotype) == (
            'gag', 'TestDrug', 1, 'K', 'E', 'resistant',
        )
        assert (r.reference_identifier, r.ic50, r.publications) == ('', '', [])

    @pytest.mark.parametrize(
        ('rule_kw', 'ann_kw', 'expected_match'),
        [
            pytest.param({'position': 1, 'mutation': 'E'}, {'codon_pos': 1, 'alt_aa': 'E'}, True, id='exact_missense'),
            pytest.param({'position': 4, 'mutation': 'E'}, {'codon_pos': 1, 'alt_aa': 'E'}, False, id='wrong_position'),
            pytest.param({'position': 1, 'mutation': 'K'}, {'codon_pos': 1, 'alt_aa': 'K', 'consequence': 'synonymous'}, False, id='synonymous_skipped'),
            pytest.param({'position': 1, 'mutation': 'any'}, {'codon_pos': 1, 'alt_aa': 'Q'}, False, id='any_not_wildcard'),
            pytest.param({'position': 1, 'mutation': '*'}, {'codon_pos': 1, 'alt_aa': 'Q'}, False, id='star_not_wildcard'),
            pytest.param({'position': 1, 'mutation': 'x'}, {'codon_pos': 1, 'alt_aa': 'Q'}, False, id='x_not_wildcard'),
            pytest.param({'position': 4, 'reference': 'A', 'mutation': 'FG'}, {'codon_pos': 4, 'ref_aa': 'F', 'alt_aa': 'FG', 'consequence': 'insertion'}, True, id='insertion_by_state'),
            pytest.param({'position': 4, 'reference': 'K', 'mutation': 'KfsX'}, {'codon_pos': 4, 'ref_aa': 'R', 'alt_aa': 'RfsX', 'consequence': 'frameshift'}, True, id='frameshift_anchor_differs'),
            pytest.param({'position': 4, 'reference': 'K', 'mutation': 'KfsX'}, {'codon_pos': 4, 'ref_aa': 'K', 'alt_aa': 'E', 'consequence': 'missense'}, False, id='frameshift_rule_skips_missense'),
            pytest.param({'position': 4, 'reference': 'F', 'mutation': 'INS_any'}, {'codon_pos': 4, 'ref_aa': 'F', 'alt_aa': 'FGG', 'consequence': 'insertion'}, True, id='ins_any_matches_insertion'),
            pytest.param({'position': 4, 'reference': 'F', 'mutation': 'INS_any'}, {'codon_pos': 4, 'ref_aa': 'F', 'alt_aa': 'FfsX', 'consequence': 'frameshift'}, False, id='ins_any_skips_frameshift'),
            pytest.param({'position': 4, 'reference': 'F', 'mutation': 'INS_any'}, {'codon_pos': 4, 'ref_aa': 'F', 'alt_aa': 'F', 'consequence': 'deletion'}, False, id='ins_any_skips_deletion'),
        ],
    )
    def test_single_rule_matching(self, rule_kw: dict, ann_kw: dict, expected_match: bool) -> None:
        rule = make_rule(reference_identifier='', **rule_kw)
        ann = make_annotation(make_variant(chrom='ref', pos=12, allele_freq=0.9, depth=100), **ann_kw)
        res = match_rules([ann], [rule])
        assert res[0].is_resistance_hit is expected_match

    def test_multiple_drugs_deletion_block_and_ins_any_precedence(self) -> None:
        # Multiple drugs at same position.
        ann = make_annotation(make_variant(chrom='ref', pos=4, allele_freq=0.9, depth=100), codon_pos=1)
        rules = [
            make_rule(id=1, drug_name='DrugA', drug_id=1, reference_identifier='', position=1),
            make_rule(id=2, drug_name='DrugB', drug_id=2, reference_identifier='', position=1, phenotype='intermediate'),
        ]
        assert {m.drug_name for m in match_rules([ann], rules)[0].rule_matches} == {'DrugA', 'DrugB'}

        # Deletion rule requires full reference block.
        del_ann = make_annotation(make_variant(chrom='ref', pos=12, allele_freq=0.9, depth=100), codon_pos=4, ref_aa='YP', alt_aa='Y', consequence='deletion')
        del_rules = [
            make_rule(id=1, drug_name='DrugA', drug_id=1, reference_identifier='', position=4, reference='YP', mutation='Y'),
            make_rule(id=2, drug_name='DrugB', drug_id=2, reference_identifier='', position=4, reference='YQ', mutation='Y'),
        ]
        assert [m.drug_name for m in match_rules([del_ann], del_rules)[0].rule_matches] == ['DrugA']

        # Specific insertion takes precedence over INS_any.
        ins_ann = make_annotation(make_variant(chrom='ref', pos=12, allele_freq=0.9, depth=100), codon_pos=4, ref_aa='F', alt_aa='FGG', consequence='insertion')
        ins_rules = [
            make_rule(id=1, reference_identifier='', position=4, reference='F', mutation='FGG'),
            make_rule(id=2, reference_identifier='', position=4, reference='F', mutation='INS_any'),
        ]
        assert [r.mutation for r in match_rules([ins_ann], ins_rules)[0].rule_matches] == ['FGG']

    @pytest.mark.parametrize(
        ('rule_ref', 'rule_mut', 'ann_ref', 'ann_alt', 'consequence'),
        [
            pytest.param('A', 'AG', 'R', 'RG', 'insertion', id='insertion_anchor_mismatch'),
            pytest.param('AG', 'A', 'RG', 'R', 'deletion', id='deletion_anchor_mismatch'),
        ],
    )
    def test_indel_payload_match_warns_on_anchor_mismatch(
        self, caplog, rule_ref: str, rule_mut: str, ann_ref: str, ann_alt: str, consequence: str,
    ) -> None:
        caplog.set_level('WARNING')
        rule = make_rule(reference_identifier='', position=4, reference=rule_ref, mutation=rule_mut)
        ann = make_annotation(make_variant(chrom='ref', pos=12, allele_freq=0.9, depth=100), codon_pos=4, ref_aa=ann_ref, alt_aa=ann_alt, consequence=consequence)
        assert len(match_rules([ann], [rule])[0].rule_matches) == 1
        assert 'Indel anchor mismatch' in caplog.text

    def test_del_aa_insertion_vs_lowercase_del_sentinel_isolation(self) -> None:
        assert not _matches_rule_alleles(reference='D', mutation='DEL', ann_ref='KD', ann_alt='K', ann_consequence='deletion')
        assert not _matches_rule_alleles(reference='D', mutation='DEL', ann_ref='D', ann_alt='del', ann_consequence='deletion')
        assert _matches_rule_alleles(reference='D', mutation='DEL', ann_ref='D', ann_alt='DEL', ann_consequence='insertion')
        assert _matches_rule_alleles(reference='M', mutation='del', ann_ref='M', ann_alt='del', ann_consequence='deletion')
        assert not _matches_rule_alleles(reference='M', mutation='del', ann_ref='M', ann_alt='MEL', ann_consequence='insertion')
        assert not _matches_rule_alleles(reference='', mutation='del', ann_ref='?', ann_alt='?', ann_consequence='deletion')
        assert _indel_anchor_mismatch_warning(rule_reference='M', rule_mutation='del', ann_ref='K', ann_alt='KGG', ann_consequence='insertion', feature_name='g', codon_pos=0) is None
        assert _indel_anchor_mismatch_warning(rule_reference='MKAL', rule_mutation='del', ann_ref='AMKAL', ann_alt='A', ann_consequence='deletion', feature_name='g', codon_pos=0) is None
        assert _indel_anchor_mismatch_warning(rule_reference='AM', rule_mutation='A', ann_ref='M', ann_alt='del', ann_consequence='deletion', feature_name='g', codon_pos=0) is None


class TestMatchCombinedStates:
    """Combined-codon rule matching, dedup, zero-frequency gates, and effect alt/freq tracking."""

    @staticmethod
    def _ann(alt_aa: str, allele_freq: float, states: list[CodonState] | None = None, codon_pos: int = 1) -> AnnotatedVariant:
        return make_annotation(
            make_variant(chrom='c', pos=4, ref='A', alt='T', allele_freq=allele_freq, depth=100),
            feature_name='testf', codon_pos=codon_pos, ref_aa='K', alt_aa=alt_aa, combined_states=states or [],
        )

    def test_single_and_combined_state_matching_records_effect_freq_and_alt(self) -> None:
        # Non-combined single hit uses allele_freq and single alt_aa.
        r_n = make_rule(id=1, feature_name='testf', reference_identifier='', position=1, mutation='N')
        ann_n = self._ann('N', 0.9)
        assert ann_n.single_exchange_aa_freq == pytest.approx(0.9)
        res_n = match_rules([ann_n], [r_n])[0]
        assert [r.id for r in res_n.rule_matches] == [1]
        assert res_n.rule_effect_aa_freq[1] == pytest.approx(0.9)
        assert res_n.rule_effect_alt[1] == 'N'

        # Combined state hit (single=M, combined=[I@0.5, M@0.5]): both I and M use combined lower 0.5.
        states = [
            CodonState(alt_codon='ATT', alt_aa='I', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0, 1)),
            CodonState(alt_codon='ATG', alt_aa='M', lower=0.5, upper=0.5, forced_fraction=1.0, accepted=True, member_indices=(0,)),
        ]
        r_i = make_rule(id=10, feature_name='testf', reference_identifier='', position=1, mutation='I')
        r_m = make_rule(id=20, feature_name='testf', reference_identifier='', position=1, mutation='M')
        r_x = make_rule(id=30, feature_name='testf', reference_identifier='', position=1, mutation='X')
        res_c = match_rules([self._ann('M', 1.0, states=states)], [r_i, r_m, r_x])[0]
        assert {r.id for r in res_c.rule_matches} == {10, 20}
        assert res_c.rule_effect_aa_freq == {10: pytest.approx(0.5), 20: pytest.approx(0.5)}
        assert res_c.rule_effect_alt == {10: 'I', 20: 'M'}

        # Promoted single (combined_states=[]) uses row AF; synonymous single still fires non-syn combined state.
        res_promo = match_rules([self._ann('I', 0.5)], [r_i])[0]
        assert res_promo.rule_effect_aa_freq[10] == pytest.approx(0.5)
        ann_syn = self._ann('K', 1.0, states=states[:1])
        ann_syn.consequence = 'synonymous'
        res_syn = match_rules([ann_syn], [r_i])[0]
        assert res_syn.rule_effect_aa_freq[10] == pytest.approx(0.5)

    def test_combined_codon_dedup_is_frame_independent_and_keeps_max_freq(self) -> None:
        # Same physical codon across raw positions 4193/4195 (different //3 buckets) fires once.
        r_s = make_rule(id=30, feature_name='testf', reference_identifier='', position=139, mutation='S')
        m1 = self._ann('S', 1.0, codon_pos=139)
        m2 = self._ann('S', 1.0, codon_pos=139)
        m1.is_combined_codon_event = m2.is_combined_codon_event = True
        m1.combined_member_count = m2.combined_member_count = 2
        m1.variant.pos, m2.variant.pos = 4193, 4195
        res = match_rules([m1, m2], [r_s])
        assert [r.id for a in res for r in a.rule_matches] == [30]
        assert res[0].rule_effect_alt[30] == 'S' and res[0].rule_effect_aa_freq[30] == pytest.approx(1.0)

        # Dedup keeps higher-AF member and rejects indel mismatch.
        r_e = make_rule(id=1, feature_name='g', reference_identifier='ref', position=1, mutation='E')
        a_low = make_annotation(make_variant(chrom='g', pos=3, allele_freq=0.2, depth=0), feature_name='g', codon_pos=1, is_combined_codon_event=True)
        a_high = make_annotation(make_variant(chrom='g', pos=4, allele_freq=0.8, depth=0), feature_name='g', codon_pos=1, is_combined_codon_event=True)
        match_rules([a_low, a_high], [r_e])
        assert len(a_low.rule_matches) == 0 and len(a_high.rule_matches) == 1

        del_ann = make_annotation(make_variant(chrom='g', pos=3, ref='AAA', alt='A', allele_freq=1.0, depth=0), feature_name='g', codon_pos=1, ref_aa='KE', alt_aa='E', consequence='deletion')
        match_rules([del_ann], [r_e])
        assert del_ann.rule_matches == []

    @pytest.mark.parametrize(
        ('mutation', 'alt_aa', 'af', 'single_lower', 'states', 'expected_freq'),
        [
            pytest.param('E', 'E', 0.9, 0.0, [], None, id='combined_single_zero_lower_blocked'),
            pytest.param('M', 'M', 0.99, 0.09, [], 0.09, id='combined_single_nonzero_lower'),
            pytest.param('I', 'M', 0.9, 0.0, [CodonState('ATT', 'I', 0.0, 0.5, 0.0, False, (0, 1))], None, id='rejected_zero_state'),
            pytest.param('I', 'M', 0.9, 0.0, [CodonState('ATT', 'I', 0.0, 0.5, 1.0, True, (0, 1))], None, id='accepted_zero_lower_state'),
            pytest.param('N', 'N', 0.0, None, [], None, id='non_combined_zero_af'),
        ],
    )
    def test_zero_frequency_gates(
        self, mutation: str, alt_aa: str, af: float, single_lower: float | None,
        states: list[CodonState], expected_freq: float | None,
    ) -> None:
        rule = make_rule(id=80, feature_name='testf', reference_identifier='', position=1, mutation=mutation)
        ann = self._ann(alt_aa, af, states=states)
        if single_lower is not None:
            ann.is_combined_codon_event = True
            ann.single_exchange_aa_freq = single_lower
        res = match_rules([ann], [rule])[0]
        if expected_freq is None:
            assert res.rule_matches == [] and 80 not in res.rule_effect_aa_freq
        else:
            assert len(res.rule_matches) == 1 and res.rule_effect_aa_freq[80] == pytest.approx(expected_freq)


class TestFrechetAndBound:
    """Analytical worked examples, invariants, monotonicity, and cross-validation for frechet_and_bound."""

    MIN_FRACTION = 2 / 3

    @pytest.mark.parametrize(
        ('q_values', 'exp_lower', 'exp_upper', 'exp_ff', 'exp_accepted'),
        [
            pytest.param([0.5], 0.5, 0.5, 1.0, True, id='k1_passes'),
            pytest.param([0.0], 0.0, 0.0, 0.0, False, id='k1_zero_rejected'),
            pytest.param([0.9, 0.9], 0.8, 0.9, 0.8 / 0.9, True, id='k2_tight_pair'),
            pytest.param([0.8, 0.74], 0.54, 0.74, 0.54 / 0.74, True, id='k2_below_old_075_gate'),
            pytest.param([1.0, 2 / 3], 2 / 3, 2 / 3, 1.0, True, id='k2_exact_boundary'),
            pytest.param([1.0, 1.0, 0.7], 0.7, 0.7, 1.0, True, id='k3_fixed_forces_overlap'),
            pytest.param([1.0, 1.0, 1.0, 1.0, 0.2], 0.2, 0.2, 1.0, True, id='k5_tight'),
            pytest.param([0.75, 0.2], 0.0, 0.2, 0.0, False, id='k2_no_overlap'),
            pytest.param([0.6, 0.6], 0.2, 0.6, 1 / 3, False, id='k2_loose_overlap'),
            pytest.param([0.9, 0.01], 0.0, 0.01, 0.0, False, id='k2_near_absent'),
            pytest.param([0.5, 0.5, 0.5], 0.0, 0.5, 0.0, False, id='k3_half_rejected'),
            pytest.param([0.75, 1.0, 0.76, 0.8, 0.9], 0.21, 0.75, 0.21 / 0.75, False, id='k5_weak_joint'),
        ],
    )
    def test_worked_examples(
        self, q_values: list[float], exp_lower: float, exp_upper: float, exp_ff: float, exp_accepted: bool,
    ) -> None:
        lower, upper, ff, accepted = frechet_and_bound(q_values, self.MIN_FRACTION)
        assert lower == pytest.approx(exp_lower)
        assert upper == pytest.approx(exp_upper)
        assert ff == pytest.approx(exp_ff)
        assert accepted is exp_accepted

    def test_bounds_ordering_monotonicity_and_custom_threshold(self) -> None:
        grid = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]
        for k in (1, 2, 3, 5):
            for combo in itertools.product(grid, repeat=k):
                lower, upper, ff, _ = frechet_and_bound(list(combo), self.MIN_FRACTION)
                assert 0.0 <= lower <= upper <= 1.0 + 1e-12
                assert 0.0 <= ff <= 1.0 + 1e-12

        for k in (2, 3):
            for combo in itertools.product(grid, repeat=k):
                base = list(combo)
                if not frechet_and_bound(base, self.MIN_FRACTION)[3]:
                    continue
                for i in range(k):
                    for higher in grid:
                        if higher > base[i]:
                            raised = list(base)
                            raised[i] = higher
                            assert frechet_and_bound(raised, self.MIN_FRACTION)[3], (base, i, higher)

        assert frechet_and_bound([0.6, 0.6], 0.3)[3] is True
        assert frechet_and_bound([0.6, 0.6], 0.9)[3] is False

    def test_cross_validation_with_codon_frechet_states(self) -> None:
        for q in itertools.product([0.2, 0.4, 0.6, 0.8, 1.0], repeat=2):
            states = _compute_codon_frechet_states(
                [{'codon_pos': 0, 'alts': [('T', q[0])]}, {'codon_pos': 1, 'alts': [('T', q[1])]}],
                'AAA',
                self.MIN_FRACTION,
            )
            all_alt = next((s for s in states if len(s.member_indices) == 2), None)
            if all_alt is None:
                continue
            lower, upper, ff, accepted = frechet_and_bound(list(q), self.MIN_FRACTION)
            assert all_alt.accepted == accepted
            assert all_alt.lower == pytest.approx(lower)
            assert all_alt.upper == pytest.approx(upper)
            assert all_alt.forced_fraction == pytest.approx(ff)


class TestMatchFormulaRules:
    """Boolean formula evaluation (AND/OR/XOR/NOT), Fréchet gating, eps, and pure-OR deduplication."""

    MIN_FRACTION = 2 / 3

    def test_formula_hit_defaults_and_serialization(self) -> None:
        hit = FormulaRuleHit(rule_set=_formula_set('(mut_a AND mut_b)', []))
        assert (hit.frechet_lower, hit.forced_fraction, hit.member_count) == (0.0, 0.0, 1)
        hit.frechet_lower, hit.forced_fraction, hit.member_count = 0.8, 0.889, 2
        d = hit.to_dict()
        assert d['frechet_lower'] == pytest.approx(0.8)
        assert d['forced_fraction'] == pytest.approx(0.889)
        assert d['member_count'] == 2

    def test_and_or_xor_not_and_mixed_clause_semantics(self) -> None:
        ma = _formula_rule('mut_a', 'E', rule_id=1, position=1)
        mb = _formula_rule('mut_b', 'V', rule_id=2, position=5)
        mc = _formula_rule('mut_c', 'I', rule_id=3, position=9)
        md = _formula_rule('mut_d', 'Q', rule_id=4, position=13)

        # AND passes at 0.9/0.9 (lower 0.8) and 0.80/0.74 (below old 0.75 gate); fails at 0.6/0.6 unless min_fraction lowered.
        hits = match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.9), _matched_ann(5, 'A', 'V', mb, effect_lower=0.9)], [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION)
        assert len(hits) == 1 and hits[0].frechet_lower == pytest.approx(0.8) and {v.alt_aa for v in hits[0].matched_variants} == {'E', 'V'}

        hits_low = match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.8), _matched_ann(5, 'A', 'V', mb, effect_lower=0.74)], [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION)
        assert len(hits_low) == 1 and hits_low[0].frechet_lower == pytest.approx(0.54) and hits_low[0].forced_fraction == pytest.approx(0.54 / 0.74) and hits_low[0].member_count == 2

        loose_anns = [_matched_ann(1, 'K', 'E', ma, effect_lower=0.6), _matched_ann(5, 'A', 'V', mb, effect_lower=0.6)]
        assert match_formula_rules(loose_anns, [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION) == []
        assert len(match_formula_rules(loose_anns, [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=0.3)) == 1

        # OR prefers highest lower bound (including compound vs single branch, and below old 0.75 gate).
        or_hits = match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.6), _matched_ann(5, 'A', 'V', mb, effect_lower=0.5)], [_formula_set('(mut_a OR mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION)
        assert len(or_hits) == 1 and or_hits[0].matched_variants[0].alt_aa == 'E' and or_hits[0].frechet_lower == pytest.approx(0.6) and or_hits[0].forced_fraction == pytest.approx(1.0)

        or_branch = match_formula_rules(
            [_matched_ann(1, 'K', 'E', ma, effect_lower=0.9), _matched_ann(2, 'A', 'V', mb, effect_lower=0.8), _matched_ann(3, 'G', 'I', mc, effect_lower=0.85)],
            [_formula_set('(mut_a AND mut_b) OR mut_c', [ma, mb, mc])],
            min_fraction=self.MIN_FRACTION,
        )
        assert len(or_branch) == 1 and or_branch[0].matched_member_ids == ['mut_c'] and or_branch[0].frechet_lower == pytest.approx(0.85)

        # Mixed (A AND B) OR (C AND D) fires only on accepted clause.
        mixed = match_formula_rules(
            [_matched_ann(1, 'K', 'E', ma, effect_lower=0.6), _matched_ann(5, 'A', 'V', mb, effect_lower=0.6), _matched_ann(9, 'L', 'I', mc, effect_lower=0.9), _matched_ann(13, 'M', 'Q', md, effect_lower=0.9)],
            [_formula_set('(mut_a AND mut_b) OR (mut_c AND mut_d)', [ma, mb, mc, md])],
            min_fraction=self.MIN_FRACTION,
        )
        assert len(mixed) == 1 and mixed[0].matched_member_ids == ['mut_c', 'mut_d'] and mixed[0].frechet_lower == pytest.approx(0.8)

        # XOR parity: 1 present fires, 2 present fails, 3 present fires with AND bound.
        xor2 = _formula_set('(mut_a XOR mut_b)', [ma, mb])
        assert match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.7)], [xor2], min_fraction=self.MIN_FRACTION)[0].frechet_lower == pytest.approx(0.7)
        assert match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.9), _matched_ann(5, 'A', 'V', mb, effect_lower=0.9)], [xor2], min_fraction=self.MIN_FRACTION) == []
        xor3 = match_formula_rules(
            [_matched_ann(1, 'K', 'E', ma, effect_lower=1.0), _matched_ann(5, 'A', 'V', mb, effect_lower=1.0), _matched_ann(9, 'L', 'I', mc, effect_lower=0.7)],
            [_formula_set('(mut_a XOR mut_b XOR mut_c)', [ma, mb, mc])],
            min_fraction=self.MIN_FRACTION,
        )
        assert len(xor3) == 1 and xor3[0].frechet_lower == pytest.approx(0.7) and xor3[0].member_count == 3

        # NOT semantics: present blocks NOT; absent fires; pure-NOT compound/AND/XOR fire with 0.0 lower.
        not_f = _formula_set('(mut_a AND (NOT mut_b))', [ma, mb])
        assert match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.9), _matched_ann(5, 'A', 'V', mb, effect_lower=0.6)], [not_f], min_fraction=self.MIN_FRACTION) == []
        h_not = match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.8)], [not_f], min_fraction=self.MIN_FRACTION)
        assert len(h_not) == 1 and h_not[0].frechet_lower == pytest.approx(0.8)
        for expr, mems, anns in [
            ('NOT (mut_a AND mut_b)', [ma, mb], [_matched_ann(1, 'K', 'E', ma, effect_lower=0.9)]),
            ('(NOT mut_a AND NOT mut_b)', [ma, mb], []),
            ('(NOT mut_a XOR NOT mut_b XOR NOT mut_c)', [ma, mb, mc], []),
        ]:
            h = match_formula_rules(anns, [_formula_set(expr, mems)], min_fraction=self.MIN_FRACTION)
            assert len(h) == 1 and h[0].frechet_lower == 0.0 and h[0].matched_variants == []

    def test_member_selection_zero_aa_gate_eps_and_determinism(self) -> None:
        ma = _formula_rule('mut_a', 'E', rule_id=1, position=1)
        mb = _formula_rule('mut_b', 'V', rule_id=2, position=5)

        # Zero amino-acid freq member cannot receive a rule match or satisfy AND.
        ann_zero = _matched_ann(1, 'K', 'E', None, effect_lower=0.9)
        ann_zero.is_combined_codon_event = True
        ann_zero.single_exchange_aa_freq = 0.0
        match_rules([ann_zero], [ma])
        assert ann_zero.rule_matches == []
        assert match_formula_rules([ann_zero, _matched_ann(5, 'A', 'V', mb)], [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION) == []

        # Member with no rule_matches never enters; higher effect_lower beats higher nucleotide AF.
        or_res = match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.95), _matched_ann(5, 'A', 'V', None, effect_lower=0.95)], [_formula_set('(mut_a OR mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION)
        assert or_res[0].matched_variants[0].alt_aa == 'E'
        sel = match_formula_rules([_matched_ann(1, 'K', 'E', ma, effect_lower=0.5, allele_freq=0.95), _matched_ann(1, 'K', 'E', ma, effect_lower=0.9, allele_freq=0.6)], [_formula_set('mut_a', [ma])], min_fraction=self.MIN_FRACTION)
        assert sel[0].frechet_lower == pytest.approx(0.9)

        # eps parameter controls member gate and AND acceptance tolerance.
        ann_tiny = _matched_ann(1, 'K', 'E', ma, effect_lower=1e-7)
        assert len(match_formula_rules([ann_tiny], [_formula_set('mut_a', [ma])], min_fraction=self.MIN_FRACTION)) == 1
        assert match_formula_rules([ann_tiny], [_formula_set('mut_a', [ma])], min_fraction=self.MIN_FRACTION, eps=1e-6) == []

        boundary_anns = [_matched_ann(1, 'K', 'E', ma, effect_lower=0.8), _matched_ann(5, 'A', 'V', mb, effect_lower=0.74)]
        assert match_formula_rules(boundary_anns, [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=0.73) == []
        assert match_formula_rules(boundary_anns, [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=0.73, eps=1e-3)[0].frechet_lower == pytest.approx(0.54)

        # Deterministic across repeated runs.
        dup_f = _formula_set('(mut_a AND mut_b) OR (mut_a AND mut_b)', [ma, mb])
        h1 = match_formula_rules([_matched_ann(1, 'K', 'E', ma), _matched_ann(5, 'A', 'V', mb)], [dup_f], min_fraction=self.MIN_FRACTION)
        h2 = match_formula_rules([_matched_ann(1, 'K', 'E', ma), _matched_ann(5, 'A', 'V', mb)], [dup_f], min_fraction=self.MIN_FRACTION)
        assert (h1[0].matched_member_ids, h1[0].frechet_lower) == (h2[0].matched_member_ids, h2[0].frechet_lower)

    def test_pure_or_single_member_dedup_guardrail(self) -> None:
        real_a = _formula_rule('mut_a', 'E', rule_id=1, drug_id=1, is_internal=False)
        real_b = _formula_rule('mut_b', 'V', rule_id=2, drug_id=1, is_internal=False)
        diff_a = _formula_rule('mut_a', 'E', rule_id=1, drug_id=2, is_internal=False)
        diff_b = _formula_rule('mut_b', 'V', rule_id=2, drug_id=2, is_internal=False)
        internal_c = _formula_rule('mut_c', 'Q', rule_id=3, position=9, drug_id=0, is_internal=True)

        # Suppressed for same-drug real atomic rule on pure OR; fires for different drug, AND/NOT, or internal-only member.
        assert match_formula_rules([_matched_ann(1, 'K', 'E', real_a)], [_formula_set('(mut_a OR mut_b OR mut_c)', [real_a, real_b])], min_fraction=self.MIN_FRACTION) == []
        assert len(match_formula_rules([_matched_ann(1, 'K', 'E', diff_a)], [_formula_set('(mut_a OR mut_b)', [diff_a, diff_b])], min_fraction=self.MIN_FRACTION)) == 1
        assert len(match_formula_rules([_matched_ann(1, 'K', 'E', real_a)], [_formula_set('(mut_a AND (NOT mut_b))', [real_a, real_b])], min_fraction=self.MIN_FRACTION)) == 1
        assert len(match_formula_rules([_matched_ann(9, 'K', 'Q', internal_c)], [_formula_set('(mut_a OR mut_b OR mut_c)', [real_a, real_b, internal_c])], min_fraction=self.MIN_FRACTION)) == 1


class TestEvaluateFormulaRulesUnconfirmed:
    """Dual Fréchet-gated + presence-only AST evaluation and strict isolation of unconfirmed hits."""

    MIN_FRACTION = 0.5

    @pytest.mark.parametrize(
        ('expression', 'freqs', 'expect_confirmed_len'),
        [
            pytest.param('(mut_a OR mut_b)', {'mut_a': 0.5, 'mut_b': 0.5}, 1, id='pure_or'),
            pytest.param('(mut_a AND mut_b) OR mut_c', {'mut_a': 0.5, 'mut_b': 0.5, 'mut_c': 0.4}, 1, id='satisfied_or_branch'),
            pytest.param('NOT (mut_a AND mut_b)', {'mut_a': 0.5, 'mut_b': 0.5}, 1, id='not_of_failed_and'),
            pytest.param('(mut_a AND mut_b) XOR mut_c', {'mut_a': 0.5, 'mut_b': 0.5, 'mut_c': 0.8}, 1, id='xor_with_satisfied_branch'),
            pytest.param('(mut_a AND (NOT mut_b))', {'mut_a': 0.5, 'mut_b': 0.5}, 0, id='and_not_blocked'),
            pytest.param('(mut_a AND (NOT mut_b))', {'mut_a': 0.5}, 1, id='and_not_confirmed'),
        ],
    )
    def test_no_spurious_unconfirmed_candidates(
        self, expression: str, freqs: dict[str, float], expect_confirmed_len: int,
    ) -> None:
        rules = {
            'mut_a': _formula_rule('mut_a', 'E', rule_id=1, position=1),
            'mut_b': _formula_rule('mut_b', 'V', rule_id=2, position=5),
            'mut_c': _formula_rule('mut_c', 'I', rule_id=3, position=9),
        }
        anns = [
            _matched_ann(rules[k].position, 'K', rules[k].mutation, rules[k], effect_lower=v)
            for k, v in freqs.items()
        ]
        formula = _formula_set(expression, list(rules.values()))

        confirmed, unconfirmed = evaluate_formula_rules(anns, [formula], min_fraction=self.MIN_FRACTION)

        assert len(confirmed) == expect_confirmed_len
        assert unconfirmed == []

    def test_and_with_negation_and_three_way_xor_emit_unconfirmed(self) -> None:
        ma = _formula_rule('mut_a', 'E', rule_id=1, position=1)
        mb = _formula_rule('mut_b', 'V', rule_id=2, position=5)
        mc = _formula_rule('mut_c', 'I', rule_id=3, position=9)

        # A AND B AND NOT C (A=0.5, B=0.5, C absent)
        anns_ab = [_matched_ann(1, 'K', 'E', ma, effect_lower=0.5), _matched_ann(5, 'A', 'V', mb, effect_lower=0.5)]
        conf, unconf = evaluate_formula_rules(
            anns_ab, [_formula_set('(mut_a AND mut_b AND (NOT mut_c))', [ma, mb, mc])], min_fraction=self.MIN_FRACTION,
        )
        assert conf == []
        assert len(unconf) == 1
        assert unconf[0].matched_member_ids == ['mut_a', 'mut_b']
        assert unconf[0].frechet_lower == pytest.approx(0.0)
        assert unconf[0].frechet_upper == pytest.approx(0.5)

        # A XOR B XOR C (0.5/0.5/0.5)
        anns_abc = [*anns_ab, _matched_ann(9, 'G', 'I', mc, effect_lower=0.5)]
        conf_x, unconf_x = evaluate_formula_rules(
            anns_abc, [_formula_set('(mut_a XOR mut_b XOR mut_c)', [ma, mb, mc])], min_fraction=self.MIN_FRACTION,
        )
        assert conf_x == []
        assert len(unconf_x) == 1
        assert unconf_x[0].matched_member_ids == ['mut_a', 'mut_b', 'mut_c']
        assert unconf_x[0].frechet_lower == pytest.approx(0.0)
        assert unconf_x[0].frechet_upper == pytest.approx(0.5)
        assert unconf_x[0].forced_fraction == pytest.approx(0.0)

    @pytest.mark.parametrize(
        ('afs', 'expected_winner'),
        [
            pytest.param((0.5, 0.5, 0.6, 0.6), ['mut_c', 'mut_d'], id='higher_lower_wins'),
            pytest.param((0.55, 0.55, 0.6, 0.5), ['mut_c', 'mut_d'], id='higher_forced_fraction_wins'),
            pytest.param((0.4, 0.4, 0.5, 0.5), ['mut_c', 'mut_d'], id='higher_upper_wins'),
            pytest.param((0.5, 0.5, 0.5, 0.5), ['mut_a', 'mut_b'], id='lexical_tiebreak'),
        ],
    )
    def test_multi_branch_unconfirmed_or_deterministic_ranking(
        self, afs: tuple[float, float, float, float], expected_winner: list[str],
    ) -> None:
        rules = [
            _formula_rule('mut_a', 'E', rule_id=1, position=1),
            _formula_rule('mut_b', 'V', rule_id=2, position=5),
            _formula_rule('mut_c', 'I', rule_id=3, position=9),
            _formula_rule('mut_d', 'Q', rule_id=4, position=13),
        ]
        anns = [_matched_ann(r.position, 'K', r.mutation, r, effect_lower=af) for r, af in zip(rules, afs, strict=True)]
        formula = _formula_set('(mut_a AND mut_b) OR (mut_c AND mut_d)', rules)
        _, unconf = evaluate_formula_rules(anns, [formula], min_fraction=self.MIN_FRACTION)
        assert unconf[0].matched_member_ids == expected_winner

    def test_combined_codon_member_uses_aa_frequency_not_nt_af(self) -> None:
        ma = _formula_rule('mut_a', 'E', rule_id=1, position=1)
        mb = _formula_rule('mut_b', 'V', rule_id=2, position=5)
        # Combined-codon member has nucleotide AF 0.90 but combined AA frequency 0.55.
        ann_a = _matched_ann(1, 'K', 'E', ma, effect_lower=0.55, allele_freq=0.90)
        ann_a.is_combined_codon_event = True
        ann_b = _matched_ann(5, 'A', 'V', mb, effect_lower=0.60, allele_freq=0.60)
        confirmed, unconfirmed = evaluate_formula_rules(
            [ann_a, ann_b], [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION,
        )
        assert confirmed == []
        assert len(unconfirmed) == 1
        hit = unconfirmed[0]
        assert hit.frechet_lower == pytest.approx(0.15)
        assert hit.frechet_upper == pytest.approx(0.55)
        assert hit.forced_fraction == pytest.approx(0.15 / 0.55)
        assert hit.member_frequencies == {'mut_a': pytest.approx(0.55), 'mut_b': pytest.approx(0.60)}

    def test_profiling_result_and_helpers_exclude_unconfirmed_hits(self) -> None:
        ma = _formula_rule('mut_a', 'E', rule_id=1, position=1)
        mb = _formula_rule('mut_b', 'V', rule_id=2, position=5)
        ann_a = _matched_ann(1, 'K', 'E', ma, effect_lower=0.5)
        ann_b = _matched_ann(5, 'A', 'V', mb, effect_lower=0.5)
        confirmed, unconfirmed = evaluate_formula_rules(
            [ann_a, ann_b], [_formula_set('(mut_a AND mut_b)', [ma, mb])], min_fraction=self.MIN_FRACTION,
        )
        result = ProfilingResult(
            annotations=[ann_a, ann_b],
            formula_hits=confirmed,
            unconfirmed_formula_hits=unconfirmed,
        )
        assert result.database_hit_annotations == []
        assert result.summary_dict()['formula_rule_hits'] == 0
        assert collect_formula_hit_annotation_ids(result) == set()

    @pytest.mark.parametrize(
        ('k', 'af', 'expected_confirmed'),
        [
            # Analytical boundary at mu=0.5: L/U >= 0.5 <=> L >= U - L <=> f >= 2(k-1)/(2k-1).
            pytest.param(2, 2 / 3, True, id='k2_exact_boundary_2_3'),
            pytest.param(2, 0.70, True, id='k2_above_boundary_0_70'),
            pytest.param(2, 0.60, False, id='k2_below_boundary_0_60'),
            pytest.param(2, 0.50, False, id='k2_zero_overlap_0_50'),
            pytest.param(3, 0.80, True, id='k3_exact_boundary_0_80'),
            pytest.param(3, 0.75, False, id='k3_below_boundary_0_75'),
            pytest.param(4, 6 / 7, True, id='k4_exact_boundary_6_7'),
            pytest.param(4, 0.85, False, id='k4_below_boundary_0_85'),
        ],
    )
    def test_analytical_equal_af_boundary_at_default_half_threshold(
        self, k: int, af: float, expected_confirmed: bool,
    ) -> None:
        """Validate closed-form equal-AF boundary f*(k) = 2(k-1)/(2k-1) for mu = 0.5."""
        from respro.config.cli_settings import CLI_CONFIG

        mu = CLI_CONFIG.matching.min_cooccurrence_combination_fraction
        assert mu == 0.5

        rules = [_formula_rule(f'm{i}', 'E', rule_id=i + 1, position=i + 1) for i in range(k)]
        anns = [_matched_ann(i + 1, 'K', 'E', rules[i], effect_lower=af) for i in range(k)]
        formula = _formula_set(' AND '.join(f'm{i}' for i in range(k)), rules)
        confirmed, unconfirmed = evaluate_formula_rules(anns, [formula], min_fraction=mu)

        # Independent closed-form Fréchet bounds for equal AFs: L = max(0, k*f - (k-1)), U = f, F = L/U.
        expected_lower = max(0.0, k * af - (k - 1))
        expected_upper = af
        expected_ff = expected_lower / expected_upper if expected_upper > 0 else 0.0

        assert len(confirmed) == (1 if expected_confirmed else 0)
        assert len(unconfirmed) == (0 if expected_confirmed else 1)
        assert len(match_formula_rules(anns, [formula], min_fraction=mu)) == len(confirmed)
        hit = confirmed[0] if expected_confirmed else unconfirmed[0]
        assert hit.confirmed is expected_confirmed
        assert hit.min_cooccurrence_threshold == pytest.approx(mu)
        assert hit.member_frequencies == {f'm{i}': pytest.approx(af) for i in range(k)}
        assert hit.frechet_lower == pytest.approx(expected_lower, abs=1e-12)
        assert hit.frechet_upper == pytest.approx(expected_upper, abs=1e-12)
        assert hit.forced_fraction == pytest.approx(expected_ff, abs=1e-12)


class TestRulesCliEndToEnd:
    """End-to-end INS_any import/VCF/HTML flow and `respro add --validate` dry-run."""

    def test_ins_any_import_vcf_match_and_html_report(self, tmp_path: Path) -> None:
        gb = tmp_path / 'tiny.gb'
        write_genbank(gb, [{'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ, 'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}]}])
        rules_tsv = tmp_path / 'rules.tsv'
        rules_tsv.write_text('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t2\tK\tins_any\tDrugA\tresistant\n')
        db = tmp_path / 'project.db'
        init_project(db_path=db, name='test_ins_any', genbank_paths=[gb], rules_tsv=rules_tsv, additional_info=False)

        conn = open_project_db(db)
        try:
            assert conn.execute('SELECT mutation FROM resistance_rule WHERE position = 1').fetchone()['mutation'] == 'INS_any'
        finally:
            conn.close()

        ref_fa = tmp_path / 'ref.fasta'
        ref_fa.write_text(f'>tiny_ref\n{TINY_REF_SEQ}\n')
        vcf = tmp_path / 'ins.vcf'
        vcf.write_text(textwrap.dedent("""\
            ##fileformat=VCFv4.2
            ##INFO=<ID=AF,Number=A,Type=Float,Description="Allele Frequency">
            ##INFO=<ID=DP,Number=1,Type=Integer,Description="Read Depth">
            #CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
            tiny_ref\t4\t.\tA\tAAAA\t100\tPASS\tAF=0.95;DP=500
        """))
        out = tmp_path / 'output'
        res = CliRunner().invoke(app, ['vcf', '--project', str(db), '--vcf', str(vcf), '--ref-fasta', str(ref_fa), '--output', str(out), '--min-af', '0.01', '--min-depth', '0'])
        assert res.exit_code == 0, res.output
        assert '1 total database hits' in res.output
        assert 'INS_any' in (out / 'ins.report.html').read_text()

    def test_add_validate_checks_rules_without_writing(self, tmp_path: Path) -> None:
        gb = tmp_path / 'tiny.gb'
        write_genbank(gb, [{'id': 'tiny_ref', 'accession': 'tiny_ref', 'sequence': TINY_REF_SEQ, 'features': [{'feature': 'gag', 'protein': 'Gag', 'start': 1, 'end': 87, 'strand': '+'}]}])
        base_tsv = tmp_path / 'base.tsv'
        base_tsv.write_text('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t2\tK\tE\tDrugA\tresistant\n')
        db = tmp_path / 'project.db'
        init_project(db_path=db, name='test', genbank_paths=[gb], rules_tsv=base_tsv, additional_info=False)

        add_tsv = tmp_path / 'add.tsv'
        add_tsv.write_text('feature\treference_identifier\tposition\treference\tmutation\tantiviral\tphenotype\ngag\ttiny_ref\t6\tP\tV\tDrugA\tresistant\n')
        res = CliRunner().invoke(app, ['add', '--project', str(db), '--rules', str(add_tsv), '--validate', '--no-additional-info'])
        assert res.exit_code == 0 and 'Rules validation passed' in res.output
        conn = open_project_db(db)
        try:
            assert conn.execute('SELECT COUNT(*) FROM resistance_rule').fetchone()[0] == 1
        finally:
            conn.close()
