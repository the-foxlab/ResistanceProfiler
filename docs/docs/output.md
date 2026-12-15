---
title: Output Interpretation
description: Understanding HTML, JSON, and TSV outputs
---

# Output Interpretation

Every profiling run produces an HTML report. You can also request structured exports (JSON, PDF, TSV) with `--export` for automation and downstream processing.

!!! tip "Start with the HTML report"
    Use the HTML report first for interpretation context, then use JSON/TSV for automation and downstream processing.

## HTML report (`*.report.html`)

The HTML report is a single, portable file you can open in any browser. It is always generated.

**What to inspect first:**

- sample and project identity
- total hits and matched rules
- per-feature mutation details and consequences
- phenotype and clinical phenotype context
- optional manual classifications

**Best for:**

- review by analysts and clinicians
- sharing a portable report artifact

### Detailed examples of important report tabs

<figure markdown>
![Summary tab](../assets/1_summary.png){: loading=lazy}
<figcaption>Primary summary that condenses findings.</figcaption>
</figure>

<figure markdown>
![Database tab](../assets/2_database_hits.png){: loading=lazy}
<figcaption>Detailed overview of all mutations that have rule hits in the selected database.</figcaption>
</figure>

<figure markdown>
![Mutation tab](../assets/3_all_mutations.png){: loading=lazy}
<figcaption>Detailed overview of all mutations, regardless of whether they have database hits.</figcaption>
</figure>

In VCF mode the All Mutations table carries a **Variant source** column:
`VCF derived` means the variant was called in the VCF (and mapped onto the stored
reference); `Reference derived` means the variant is a mismatch between the
supplied reference FASTA and the stored database reference (assumed frequency
`1.0`, or the remaining uncalled fraction `1 − VCF AF` when a sub-1.0 VCF call
overlaps that position). The column is omitted in FASTA mode.

### Unconfirmed combinatorial candidates in Mutations in Database

When one or more combinatorial (formula) rules have all required mutations present individually but fail the Fréchet co-occurrence threshold (default `0.5`, i.e. $L \ge U - L$) or have unknown phase ($L = 0$), the **Mutations in Database** table adds a sortable **Status** column (`Confirmed` / `Unconfirmed`) and a matching **Status** filter preset:

- **Hidden by default:** `Confirmed` is checked and `Unconfirmed` is unchecked on load and after **Reset filters**. Enable **Unconfirmed** in the **Status** filter to inspect candidates (displaying per-member amino-acid frequencies, a co-occurrence range chip `0–U%` or `L–U%`, and hover details explaining why co-occurrence was not confirmed).
- **Strictly isolated (informational only):** Unconfirmed candidates never enter drug interpretation, `Summary` counts, the header hit badge, `All Mutations` `In database` flags, lollipop plots, `*.results.tsv`, PDF summary reports, or multi-sample comparison heatmaps. When no unconfirmed candidates exist, the **Status** column and filter are omitted completely.

### Terminology in HTML and PDF reports

HTML and PDF reports automatically adapt their agent terminology (narrative text, table headers, filter labels, empty states, and the `{Label} Information` tab / `{Label} Summary` section) from the database's `drug.kind` provenance:

- Uniform `antiviral` databases render **Antiviral** / **Antivirals**.
- Uniform `antibody` databases render **Antibody** / **Antibodies**.
- `drug`-headed, empty, or mixed-kind databases render **Drug** / **Drugs**.

Regenerated reports (`respro regenerate`) resolve the same labels from the project database. Structured JSON and TSV exports always retain the canonical `drug` column and key names for downstream compatibility.



## JSON export (`*.results.json`)

A structured, machine-readable, path-free export for automation and reproducibility.

**Top-level sections:**

- `format_version` — integer format version (currently `2`). `respro regenerate --json` and web uploads enforce strict exact-version matching: missing, malformed, older, or newer versions are rejected immediately with a versioned error (no silent legacy fallback).
- `provenance` — compact deterministic provenance object recording:
  - `respro_version`: ResistanceProfiler version that produced the original run
  - `project_content_hash`: SHA-256 hex digest of the canonical scientific tables in the project database (excluding the query-mapping cache and timestamps)
  - `config_digest`: SHA-256 hex digest of scientific configuration parameters (`matching`, `similarity`, `codon`, `af_bins`, `af_bins_fasta`, `alignment`) plus CLI cutoffs (`mode`, `min_af`, `min_depth`)
  - `inputs`: role-keyed input file digests (`consensus_fasta` in FASTA mode; `vcf`, `ref_fasta`, and optional `bam` in VCF mode), storing only `filename` (basename only) and `sha256`
- `run` — run metadata and summary counts (`project_db_path` stores the database filename only; no absolute local filesystem paths are exported; `formula_hits` counts confirmed formula hits only)
- `variant_result` — lossless per-variant rows (internal and user-supplied coordinates, amino-acid consequences, `drug_hits` including rule `position` and `comment`, combined-codon states, `haplotype_links`, and `variant_source` in VCF mode)
- `coverage_gap` — non-covered codon intervals
- `formula_rule_hit` — persisted combination rules (including formula `comment`, member `reference_identifier`, contig-disambiguated `matched_variants`, `frechet_upper`, `min_cooccurrence_threshold`, `member_frequencies`, and a boolean `confirmed` flag: `true` for confirmed hits and `false` for presence-matched unconfirmed candidates; omitted `confirmed` in older v2 files defaults to `true`)
- `sample_classification` — optional manual classifications
- `references` — ordered per-contig reference groups (`reference_name`, `query_name`, and `profiled_feature_names`)

**Best for:**

- downstream pipelines
- archival and deterministic regeneration
- data integration with external systems

!!! important "Reproducible artifacts"
    JSON exports are intended as portable, reproducible artifacts and can be used directly with `respro regenerate --json`. Re-exporting JSON during `respro regenerate` preserves the original `provenance` object unchanged.

Regenerate a report from JSON:

```bash
respro regenerate \
  --project myrespro.db \
  --json my_output/sample_variants.results.json \
  --output my_output
```

See [CLI Reference](cli-reference.md) for all regeneration options.

## TSV export (`*.results.tsv`)

A denormalized, tab-separated table of every annotated variant and its matched
resistance rules. One row is emitted per **(annotated variant × matched rule)**;
variants with no matching rule still appear with empty rule columns. This mirrors
the HTML *Mutations in Database* table but is flat and machine-readable.

Enable it with `--export tsv` (repeatable, combinable with `json`/`pdf`):

```bash
respro vcf \
  --project myrespro.db \
  --vcf sample.vcf \
  --ref-fasta reference.fa \
  --output my_output \
  --export tsv
```

### Columns

| Column | Description |
|---|---|
| `reference` | Matched internal reference name (VCF mode only; omitted in FASTA mode). |
| `gene` | Feature / gene name (display name applied when configured). |
| `nt_mut` | Nucleotide change on the internal reference, `ref{pos}alt` (1-based). Combined-codon outcomes are surfaced in `aa_effects`. |
| `nt_mut_user` | Nucleotide change on the user-supplied reference (VCF coords before remap). VCF mode only; omitted in FASTA mode. |
| `variant_source` | Provenance of the variant: `VCF derived` when the variant was called in the VCF (mapped onto the stored reference); `Reference derived` when the variant is a mismatch between the supplied reference FASTA and the stored database reference (assumed frequency `1.0`, or the remaining uncalled fraction `1 − VCF AF` when a sub-1.0 VCF call overlaps that position). VCF mode only; omitted in FASTA mode. |
| `strand` | Coding strand of the feature (`+`/`-`), sourced from the feature record. |
| `aa_frequency` | Variant allele frequency (rounded to 3 decimal places); for `formula` rows, reports the combination's Fréchet lower bound. |
| `depth` | Read depth at the variant (VCF mode only; omitted in FASTA mode). Empty for combined formula rows. |
| `consequence` | Consequence label (`missense`, `frameshift`, …). |
| `aa_effects` | All amino-acid effects for the variant, as `<ref><pos><alt> | <frequency> | <tag>` joined with `; `. The tag is `observed` or `lower bound`. The single-exchange effect is listed first (when its amino-acid frequency is > 0), followed by every accepted combined-codon outcome. Combined formula rows join member effects with `;`. |
| `in_database` | `yes` when at least one rule matched (single or formula member); otherwise `no`. |
| `rule_type` | `single`, `formula`, `formula-member`, or `n/a` for non-hits. |
| `drug` | Drug name for the matched rule. `n/a` for non-hits. |
| `phenotype` | Rule phenotype label, stored verbatim (lowercased + whitespace-stripped) and resolved to a [rank](rules-format.md#phenotype-normalization) (e.g. `susceptible` / `low-level resistance` / `resistant`). `n/a` for non-hits. |
| `clinical_phenotype` | Clinical phenotype label (same vocabulary as `phenotype`). `n/a` for non-hits. |
| `ic50` | Rule IC50 value (string, may carry qualifiers). Empty for non-hits. |
| `fold_ic50` | Rule fold-IC50 value. Empty for non-hits. |
| `score` | Rule score. Empty for non-hits. |
| `source` | Rule source. `n/a` for non-hits. |
| `publications` | `|`-joined publication identifiers (DOI, or PubMed ID as fallback). Empty for non-hits. |

### Row semantics

- **Single rules**: one row per matching rule. A variant conferring resistance to
  two drugs produces **two rows**, each carrying that rule's own
  phenotype/IC50/fold-IC50/score.
- **Formula (combinatorial) rules**: one **combined row** per **confirmed** formula rule (unconfirmed candidates are never written to `*.results.tsv`, PDF summaries, or multi-sample comparison).
  Member mutations are joined with `;` in `gene`, `nt_mut`, `nt_mut_user`,
  `variant_source`, `aa_effects`, and `strand` (`aa_frequency` reports the
  formula hit's Fréchet lower bound). The phenotype/IC50/fold-IC50/score
  come from the formula rule set (the combined call), not the individual members.
- **Formula-member-only variants**: a variant that is only a formula member (no
  single rule of its own) gets a `rule_type=formula-member` row with
  `in_database=yes` and empty rule metric columns.
- **Effect-as-resistant**: metadata-only synthetic hits (e.g. frameshifts
  classified as resistant by algorithm config) appear as `rule_type=single` rows
  with `source=Metadata algorithm`.

!!! note "Web download"
    In the webapp, the TSV is produced for every profile/regenerate run alongside
    the HTML, PDF, and JSON artifacts. Download it from the *Analyze* page
    (single-report action bar), the *Reports* page under Analysis (per-row TSV
    link), or the batch/session "Download all" zip bundles. Run the CLI with
    `--export tsv` for command-line use.
