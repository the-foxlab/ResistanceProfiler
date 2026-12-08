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

  it.each([
    ['Antibody', 'Antibodies', 'antibodies', 'RSV'],
    ['Antiviral', 'Antivirals', 'antivirals', 'HSV-1'],
  ])(
    'uses resolved %s labels from plotMeta while keeping keys stable',
    (singular, plural, expectedCenter, organism) => {
      const rules = [
        { reference_name: 'ref1', feature: 'F', drug: 'AgentA', publication: '10.1/a' },
      ];
      const summary = buildSummaryPies(rules, [], {
        references: [{ reference_name: 'ref1', reference_organism: organism }],
        drug_kind_label: singular,
        drug_kind_plural: plural,
      });
      const byKey = Object.fromEntries(summary.pies.map((pie) => [pie.key, pie]));
      expect(byKey['rules-per-drug'].title).toBe(`Mutations per ${singular}`);
      expect(byKey['rules-per-drug'].centerLabel).toBe(expectedCenter);
      expect(byKey['dois-per-drug'].title).toBe(`Publications per ${singular}`);
    },
  );
});
