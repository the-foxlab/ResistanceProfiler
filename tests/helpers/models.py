"""Compact dataclass factories for respro domain models used across tests."""

from __future__ import annotations

from typing import Any

from respro.db.models import (
    AnnotatedVariant,
    FeatureMatch,
    FeatureRecord,
    ResistanceRule,
    VariantCall,
)


def make_feature(
    *,
    id: int = 1,
    reference_id: int = 1,
    name: str = 'gag',
    protein: str | None = None,
    start: int = 0,
    end: int | None = None,
    strand: str = '+',
    codon_start: int = 0,
    nt_sequence: str = 'ATGAAAGCTTAA',
    **kwargs: Any,
) -> FeatureRecord:
    """Build a ``FeatureRecord`` with sensible defaults; ``end`` defaults to ``start + len(nt_sequence)``."""
    resolved_end = start + len(nt_sequence) if end is None else end
    return FeatureRecord(
        id=id,
        reference_id=reference_id,
        name=name,
        protein=name.capitalize() if protein is None else protein,
        start=start,
        end=resolved_end,
        strand=strand,
        codon_start=codon_start,
        nt_sequence=nt_sequence,
        **kwargs,
    )


def make_match(
    feature: FeatureRecord,
    *,
    identity: float = 1.0,
    cds_coverage: float = 1.0,
    query_coverage: float = 1.0,
    query_start: int = 0,
    query_end: int | None = None,
    strand: str = '+',
    cigar: str | None = None,
    **kwargs: Any,
) -> FeatureMatch:
    """Build a ``FeatureMatch`` for *feature* with length-derived defaults."""
    length = len(feature.nt_sequence) or feature.length_nt
    resolved_end = query_start + length if query_end is None else query_end
    resolved_cigar = f'{length}M' if cigar is None else cigar
    return FeatureMatch(
        feature=feature,
        identity=identity,
        cds_coverage=cds_coverage,
        query_coverage=query_coverage,
        query_start=query_start,
        query_end=resolved_end,
        strand=strand,
        cigar=resolved_cigar,
        **kwargs,
    )


def make_variant(
    *,
    chrom: str = 'tiny_ref',
    pos: int = 3,
    ref: str = 'A',
    alt: str = 'G',
    allele_freq: float = 0.95,
    depth: int = 500,
    **kwargs: Any,
) -> VariantCall:
    """Build a ``VariantCall`` with sensible defaults."""
    return VariantCall(
        chrom=chrom,
        pos=pos,
        ref=ref,
        alt=alt,
        allele_freq=allele_freq,
        depth=depth,
        **kwargs,
    )


def make_rule(
    *,
    id: int = 1,
    feature_name: str = 'gag',
    feature_id: int = 1,
    drug_name: str = 'DrugA',
    drug_id: int = 1,
    reference_identifier: str = 'tiny_ref',
    position: int = 1,
    reference: str = 'K',
    mutation: str = 'E',
    phenotype: str = 'resistant',
    **kwargs: Any,
) -> ResistanceRule:
    """Build a ``ResistanceRule`` with sensible defaults."""
    return ResistanceRule(
        id=id,
        feature_name=feature_name,
        feature_id=feature_id,
        drug_name=drug_name,
        drug_id=drug_id,
        reference_identifier=reference_identifier,
        position=position,
        reference=reference,
        mutation=mutation,
        phenotype=phenotype,
        **kwargs,
    )


def make_annotation(
    variant: VariantCall | None = None,
    *,
    feature_name: str = 'gag',
    codon_pos: int = 1,
    ref_codon: str = 'AAA',
    alt_codon: str = 'GAA',
    ref_aa: str = 'K',
    alt_aa: str = 'E',
    consequence: str = 'missense',
    rule_matches: list[ResistanceRule] | None = None,
    **kwargs: Any,
) -> AnnotatedVariant:
    """Build an ``AnnotatedVariant`` with sensible defaults."""
    return AnnotatedVariant(
        variant=make_variant() if variant is None else variant,
        feature_name=feature_name,
        codon_pos=codon_pos,
        ref_codon=ref_codon,
        alt_codon=alt_codon,
        ref_aa=ref_aa,
        alt_aa=alt_aa,
        consequence=consequence,
        rule_matches=[] if rule_matches is None else rule_matches,
        **kwargs,
    )
