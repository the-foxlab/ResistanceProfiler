import { describe, it, expect } from 'vitest';
import { buildSummaryPies } from '@/components/database-plots/pie-builders';

describe('buildSummaryPies', () => {
  it('returns null when both rule lists are empty', () => {
    expect(buildSummaryPies([], [], {})).toBeNull();
  });

  it('builds rule-type, drug, deduplicated publication, gene, and organism pies', () => {
    const plotMeta = {
      references: [{ reference_name: 'ref1', reference_organism: 'HSV-1' }],
      drug_aliases: { acyclovir: 'ACV' },
    };
    const rules = [
      { reference_name: 'ref1', feature: 'UL23', drug: 'Acyclovir', publication: '10.1/a; 10.1/b' },
      { reference_name: 'ref1', feature: 'UL23', drug: 'Acyclovir', publication: '10.1/a' },
      { reference_name: 'ref1', feature: 'UL30', drug: 'Foscarnet', publication: '' },
    ];
    const formulaRules = [
      { reference_name: 'ref1', drug: 'Acyclovir', publication: '10.1/b; 10.1/c' },
    ];

    const summary = buildSummaryPies(rules, formulaRules, plotMeta);
    expect(summary.key).toBe('database-summary-pies');
    const byKey = Object.fromEntries(summary.pies.map((pie) => [pie.key, pie]));

    expect(byKey['mutations-per-rule-type'].slices.map((s) => [s.label, s.count])).toEqual([
      ['Single', 3],
      ['Combinatorial', 1],
    ]);
    expect(byKey['rules-per-drug'].total).toBe(2);
    expect(byKey['rules-per-drug'].slices.map((s) => [s.label, s.count])).toEqual([
      ['Acyclovir (ACV)', 2],
      ['Foscarnet', 1],
    ]);
    expect(byKey['dois-per-drug'].total).toBe(3);
    expect(byKey['dois-per-drug'].slices.map((s) => [s.label, s.count])).toEqual([
      ['Acyclovir (ACV)', 3],
    ]);
    expect(byKey['mutations-per-gene'].slices.map((s) => [s.label, s.count])).toEqual([
      ['UL23', 2],
      ['UL30', 1],
    ]);
    expect(byKey['entries-per-organism'].slices.map((s) => [s.label, s.count])).toEqual([
      ['HSV-1', 3],
    ]);
    expect(byKey['rules-per-drug'].title).toBe('Mutations per Drug');
    expect(byKey['rules-per-drug'].centerLabel).toBe('drugs');
    expect(byKey['dois-per-drug'].title).toBe('Publications per Drug');
  });

  it('uses resolved drug_kind_label and drug_kind_plural from plotMeta while keeping keys stable', () => {
    const rules = [
      { reference_name: 'ref1', feature: 'F', drug: 'Nirsevimab', publication: '10.1/a' },
    ];
    const abSummary = buildSummaryPies(rules, [], {
      references: [{ reference_name: 'ref1', reference_organism: 'RSV' }],
      drug_kind_label: 'Antibody',
      drug_kind_plural: 'Antibodies',
    });
    const abByKey = Object.fromEntries(abSummary.pies.map((pie) => [pie.key, pie]));
    expect(abByKey['rules-per-drug'].title).toBe('Mutations per Antibody');
    expect(abByKey['rules-per-drug'].centerLabel).toBe('antibodies');
    expect(abByKey['dois-per-drug'].title).toBe('Publications per Antibody');

    const avSummary = buildSummaryPies(rules, [], {
      references: [{ reference_name: 'ref1', reference_organism: 'HSV-1' }],
      drug_kind_label: 'Antiviral',
      drug_kind_plural: 'Antivirals',
    });
    const avByKey = Object.fromEntries(avSummary.pies.map((pie) => [pie.key, pie]));
    expect(avByKey['rules-per-drug'].title).toBe('Mutations per Antiviral');
    expect(avByKey['rules-per-drug'].centerLabel).toBe('antivirals');
    expect(avByKey['dois-per-drug'].title).toBe('Publications per Antiviral');
  });
});
