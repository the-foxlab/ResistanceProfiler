import { describe, it, expect, vi, beforeEach } from 'vitest';
import { useEffect } from 'react';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { resetCompareState } from '@/components/pages/compareSessionState';
import { mockBlobDownload } from '../../helpers/mocks';

vi.mock('@/api', () => ({
  fetchSharedReferences: vi.fn(),
  fetchReferenceAccessions: vi.fn(),
  compareDatabases: vi.fn(),
  isAbortError: (error) => Boolean(error && error.name === 'AbortError'),
}));

let vennEffectCount = 0;
let vennActiveRegionEffectCount = 0;
vi.mock('@/components/ComparisonVenn', () => ({
  ComparisonVenn: ({ data, activeRegion, onRegionClick }) => {
    useEffect(() => {
      vennEffectCount += 1;
    }, [data, onRegionClick]);
    useEffect(() => {
      vennActiveRegionEffectCount += 1;
    }, [data, activeRegion]);
    return (
      <div
        data-testid="venn-stub"
        data-active-region={activeRegion === null ? 'null' : activeRegion.join(',')}
      >
        {data.databases.map((db) => db.name).join(', ')}
      </div>
    );
  },
}));

import { fetchSharedReferences, fetchReferenceAccessions, compareDatabases } from '@/api';
import { ComparePage } from '@/components/pages/ComparePage';

const DATABASES = [
  { id: 'db1', display_name: 'Alpha' },
  { id: 'db2', display_name: 'Beta' },
  { id: 'db3', display_name: 'Gamma' },
  { id: 'db4', display_name: 'Delta' },
];

const ACCESSIONS = {
  db1: { ACC1: 'Ref A', ACC2: 'Ref B' },
  db2: { ACC1: 'Ref A' },
  db3: { ACC2: 'Ref B' },
  db4: { ACC9: 'Ref Z' },
};

const SHARED_REFS = [
  { accession: 'ACC1', name: 'Ref A', organism: 'Monkeypox virus', present_in: ['db1', 'db2'] },
];

const COMPARE_RESPONSE = {
  reference: { accession: 'ACC1', name: 'Ref A' },
  databases: ['db1', 'db2'],
  metadata_fields: ['drug', 'phenotype', 'ic50', 'fold_ic50', 'publication'],
  venn: [
    { region: ['db1'], count: 1 },
    { region: ['db2'], count: 1 },
    { region: ['db1', 'db2'], count: 1 },
  ],
  rows: [
    {
      feature: 'UL23',
      position: 50,
      reference: 'A',
      mutation: 'T',
      drug: 'DrugA',
      region: ['db1', 'db2'],
      per_db: {
        db1: { drug: 'DrugA', phenotype: 'Resistant', ic50: 1.5, fold_ic50: 2, score: 0.9, publication: 'PMID:1' },
        db2: { drug: 'DrugA', phenotype: 'Intermediate', ic50: 3, fold_ic50: 4, score: 0.7, publication: 'PMID:2' },
      },
    },
    {
      feature: 'UL24',
      position: 0,
      reference: 'G',
      mutation: 'C',
      drug: 'DrugC',
      region: ['db1'],
      per_db: {
        db1: { drug: 'DrugC', phenotype: 'Low', ic50: 0.5, fold_ic50: 1, score: 0.5, publication: 'PMID:3' },
        db2: null,
      },
    },
  ],
  counts: { total_unique: 3, intersection: 1, per_db: { db1: 2, db2: 1 } },
};

function selectDatabases(ids) {
  ids.forEach((id, idx) => fireEvent.change(screen.getByLabelText(`Database ${idx + 1}`), { target: { value: id } }));
}

function dropdownOptions(label) {
  return [...screen.getByLabelText(label).options].map((option) => option.value);
}

async function waitForReady() {
  await waitFor(() => expect(screen.getByRole('combobox', { name: /shared reference/i })).toHaveValue('ACC1'));
}

async function flushAccessionsFetch() {
  const last = fetchReferenceAccessions.mock.results.at(-1);
  if (last?.type === 'return' && last.value) {
    await act(async () => {
      await last.value;
    });
  }
}

async function renderCompared() {
  render(<ComparePage logic={{ databases: DATABASES }} />);
  selectDatabases(['db1', 'db2']);
  await waitForReady();
  fireEvent.click(screen.getByRole('button', { name: /compare/i }));
  await screen.findAllByText('UL23');
}

describe('ComparePage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetCompareState();
    fetchReferenceAccessions.mockResolvedValue({ items: ACCESSIONS, count: 4 });
    fetchSharedReferences.mockResolvedValue({ items: SHARED_REFS, count: 1 });
    compareDatabases.mockResolvedValue(COMPARE_RESPONSE);
  });

  it('loads accessions, filters downstream database dropdowns, formats shared refs, and resets on upstream change', async () => {
    render(<ComparePage logic={{ databases: DATABASES }} />);
    expect(fetchReferenceAccessions).toHaveBeenCalledWith(
      ['db1', 'db2', 'db3', 'db4'],
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(dropdownOptions('Database 1')).toEqual(['', 'db1', 'db2', 'db3', 'db4']);

    // Single selection restricts slot 2 without fetching shared references.
    selectDatabases(['db1']);
    expect(fetchSharedReferences).not.toHaveBeenCalled();
    await waitFor(() => expect(dropdownOptions('Database 2')).toEqual(['', 'db2', 'db3']));

    // Two selections fetch shared refs, auto-select ACC1, format "ID (Species)", and restrict slot 3.
    selectDatabases(['db1', 'db2']);
    await waitFor(() => expect(fetchSharedReferences).toHaveBeenCalledWith(
      ['db1', 'db2'],
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    ));
    await waitForReady();
    expect(dropdownOptions('Database 3')).toEqual(['']);
    const option = screen.getByRole('option', { name: 'ACC1 (Monkeypox virus)' });
    expect(option).not.toHaveTextContent('ACC1 (ACC1');
    expect(option).not.toHaveTextContent('Ref A (');

    // Run compare then change Database 1 -> clears downstream slots, result, and disables DB2/DB3 for db4 with 1 hint.
    fireEvent.click(screen.getByRole('button', { name: /compare/i }));
    expect(await screen.findByTestId('venn-stub')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Database 1'), { target: { value: 'db4' } });
    expect(screen.queryByTestId('venn-stub')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Database 2')).toHaveValue('');
    expect(screen.getByLabelText('Database 3')).toHaveValue('');
    await waitFor(() => expect(screen.getByLabelText('Database 2')).toBeDisabled());
    expect(screen.getByLabelText('Database 3')).toBeDisabled();
    expect(screen.getAllByText('No comparable databases')).toHaveLength(1);
  });

  it('auto-selects first shared reference across single and multi-ref responses and surfaces compare errors', async () => {
    fetchSharedReferences.mockResolvedValue({
      items: [SHARED_REFS[0], { accession: 'ACC2', name: 'Ref B', present_in: ['db1', 'db2'] }],
      count: 2,
    });
    render(<ComparePage logic={{ databases: DATABASES }} />);
    selectDatabases(['db1', 'db2']);
    await waitForReady();
    const compareBtn = screen.getByRole('button', { name: /compare/i });
    expect(compareBtn).toBeEnabled();

    compareDatabases.mockRejectedValueOnce(new Error('accession missing from one database'));
    fireEvent.click(compareBtn);
    expect(await screen.findByRole('alert')).toHaveTextContent(/accession missing/i);
  });

  it('renders union & same-position multi-drug rows, expands metadata without re-rendering Venn, filters by region/search, and exports TSV', async () => {
    // Separate drugs at same position render as separate rows.
    const secondDrugRow = {
      ...COMPARE_RESPONSE.rows[0],
      drug: 'DrugB',
      region: ['db1'],
      per_db: { db1: { ...COMPARE_RESPONSE.rows[0].per_db.db1, drug: 'DrugB' }, db2: null },
    };
    compareDatabases.mockResolvedValueOnce({ ...COMPARE_RESPONSE, rows: [COMPARE_RESPONSE.rows[0], secondDrugRow] });
    const first = render(<ComparePage logic={{ databases: DATABASES }} />);
    selectDatabases(['db1', 'db2']);
    await waitForReady();
    fireEvent.click(screen.getByRole('button', { name: /compare/i }));
    await screen.findAllByText('UL23');
    expect(screen.getAllByText('UL23').map((cell) => cell.closest('tr').cells[5].textContent)).toEqual(['DrugA', 'DrugB']);
    first.unmount();

    resetCompareState();
    await renderCompared();
    expect(screen.getByTestId('venn-stub')).toHaveTextContent('Alpha, Beta');
    expect(screen.getByText(/Alpha:/)).toBeInTheDocument();

    // Expand UL24 (absent in db2 -> '—') and UL23 (populated fields shown, empty Score omitted) without recreating Venn.
    vennEffectCount = 0;
    const ul24Row = screen.getByText('UL24').closest('tr');
    expect(ul24Row).toHaveTextContent('1');
    fireEvent.click(ul24Row.querySelector('.compare-expand-btn'));
    expect(screen.getAllByText('DrugC').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('—').length).toBeGreaterThanOrEqual(1);
    fireEvent.click(ul24Row.querySelector('.compare-expand-btn'));
    expect(vennEffectCount).toBe(0);

    const ul23Row = screen.getByText('UL23').closest('tr');
    fireEvent.click(ul23Row.querySelector('.compare-expand-btn'));
    expect(screen.getAllByText('Publication').length).toBeGreaterThan(0);
    expect(screen.queryByText('Score')).not.toBeInTheDocument();
    expect(screen.getByText('PMID:1')).toBeInTheDocument();

    // Search matches case-insensitively across feature, mutation, drug, 1-based position, ignores expanded metadata, and restores on clear.
    const searchInput = screen.getByPlaceholderText(/search/i);
    for (const [term, visible, hidden] of [
      ['ul24', 'UL24', 'UL23'],
      ['T', 'UL23', 'UL24'],
      ['drugc', 'UL24', 'UL23'],
      ['51', 'UL23', 'UL24'],
    ]) {
      fireEvent.change(searchInput, { target: { value: term } });
      expect(screen.getByText(visible)).toBeInTheDocument();
      expect(screen.queryByText(hidden)).not.toBeInTheDocument();
    }
    fireEvent.change(searchInput, { target: { value: 'Resistant' } });
    expect(screen.queryByText('UL23')).not.toBeInTheDocument();
    expect(screen.getByText(/no mutations/i)).toBeInTheDocument();
    fireEvent.change(searchInput, { target: { value: '' } });
    expect(screen.getByText('UL23')).toBeInTheDocument();
    expect(screen.getByText('UL24')).toBeInTheDocument();

    // Full and search-filtered TSV exports.
    const dl = mockBlobDownload();
    try {
      fireEvent.click(screen.getByRole('button', { name: /export tsv/i }));
      const fullLines = (await dl.blobs[0].text()).split('\n').filter(Boolean);
      expect(fullLines).toHaveLength(5);
      expect(fullLines[0]).toBe('feature\tref\tpos\tmut\tdatabase\tDrug\tPhenotype\tIC50\tFold-IC50\tPublication');
      expect(fullLines[1].startsWith('UL23\tA\t51\tT\tAlpha\t')).toBe(true);
      expect(fullLines.some((l) => l.startsWith('UL23\tA\t51\tT\tBeta\t'))).toBe(true);
      expect(fullLines).toContain('UL24\tG\t1\tC\tBeta\t\t\t\t\t');

      fireEvent.change(searchInput, { target: { value: 'UL24' } });
      fireEvent.click(screen.getByRole('button', { name: /export tsv/i }));
      const filteredLines = (await dl.blobs[1].text()).split('\n').filter(Boolean);
      expect(filteredLines).toHaveLength(3);
      expect(filteredLines[1].startsWith('UL24\tG\t1\tC\tAlpha\t')).toBe(true);
      expect(filteredLines[2]).toBe('UL24\tG\t1\tC\tBeta\t\t\t\t\t');
    } finally {
      dl.restore();
    }

    // Region filter narrows rows and memoizes activeRegion across expand/search.
    fireEvent.change(searchInput, { target: { value: '' } });
    const regionFilter = screen.getByRole('combobox', { name: /region/i });
    fireEvent.change(regionFilter, { target: { value: 'db1' } });
    expect(screen.getByText('UL24')).toBeInTheDocument();
    expect(screen.queryByText('UL23')).not.toBeInTheDocument();

    fireEvent.change(regionFilter, { target: { value: 'db1,db2' } });
    expect(screen.getByTestId('venn-stub')).toHaveAttribute('data-active-region', 'db1,db2');
    vennActiveRegionEffectCount = 0;
    fireEvent.click(screen.getByText('UL23').closest('tr').querySelector('.compare-expand-btn'));
    fireEvent.change(searchInput, { target: { value: 'UL23' } });
    expect(vennActiveRegionEffectCount).toBe(0);
  });

  it('persists selection, search, and result across remounts without refetching, and handles pending lifecycle races', async () => {
    // 1. Persisted state survives unmount/remount without refetching shared references.
    const { unmount } = render(<ComparePage logic={{ databases: DATABASES }} />);
    selectDatabases(['db1', 'db2']);
    await waitForReady();
    fireEvent.click(screen.getByRole('button', { name: /compare/i }));
    await screen.findByTestId('venn-stub');
    fireEvent.change(screen.getByPlaceholderText(/search/i), { target: { value: 'UL24' } });
    unmount();

    fetchSharedReferences.mockClear();
    const remount = render(<ComparePage logic={{ databases: DATABASES }} />);
    expect(screen.getByLabelText('Database 1')).toHaveValue('db1');
    expect(screen.getByLabelText('Database 2')).toHaveValue('db2');
    expect(screen.getByRole('combobox', { name: /shared reference/i })).toHaveValue('ACC1');
    expect(screen.getByPlaceholderText(/search/i)).toHaveValue('UL24');
    expect(screen.getByTestId('venn-stub')).toBeInTheDocument();
    expect(screen.getByText('UL24')).toBeInTheDocument();
    expect(screen.queryByText('UL23')).not.toBeInTheDocument();
    expect(fetchSharedReferences).not.toHaveBeenCalled();
    await flushAccessionsFetch();
    remount.unmount();

    // 2. Compare disabled while sharedRefsLoading; stale compare response discarded on slot change.
    resetCompareState();
    let resolveRefs;
    fetchSharedReferences.mockImplementationOnce(() => new Promise((r) => { resolveRefs = r; }));
    let resolveCompare;
    compareDatabases.mockImplementationOnce(() => new Promise((r) => { resolveCompare = r; }));

    const pending = render(<ComparePage logic={{ databases: DATABASES }} />);
    await waitFor(() => expect(fetchReferenceAccessions).toHaveBeenCalledTimes(3));
    selectDatabases(['db1', 'db2']);
    expect(screen.getByRole('button', { name: /compare/i })).toBeDisabled();

    resolveRefs({ items: SHARED_REFS, count: 1 });
    await waitForReady();
    fireEvent.click(screen.getByRole('button', { name: /compare/i }));
    await waitFor(() => expect(compareDatabases).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('button', { name: /comparing/i })).toBeDisabled();

    fireEvent.change(screen.getByLabelText('Database 2'), { target: { value: '' } });
    resolveCompare(COMPARE_RESPONSE);
    await waitFor(() => expect(screen.queryByTestId('venn-stub')).not.toBeInTheDocument());
    pending.unmount();

    // 3. Unmounting before fetchSharedReferences resolves triggers a refetch on remount.
    resetCompareState();
    let resolvePendingRefs;
    fetchSharedReferences.mockImplementationOnce(() => new Promise((r) => { resolvePendingRefs = r; }));
    const early = render(<ComparePage logic={{ databases: DATABASES }} />);
    await waitFor(() => expect(fetchReferenceAccessions).toHaveBeenCalledTimes(4));
    selectDatabases(['db1', 'db2']);
    await waitFor(() => expect(fetchSharedReferences).toHaveBeenCalledTimes(2));
    early.unmount();
    resolvePendingRefs({ items: SHARED_REFS, count: 1 });

    fetchSharedReferences.mockResolvedValueOnce({ items: SHARED_REFS, count: 1 });
    render(<ComparePage logic={{ databases: DATABASES }} />);
    await waitFor(() => expect(fetchSharedReferences).toHaveBeenCalledTimes(3));
    await waitForReady();
  });
});
