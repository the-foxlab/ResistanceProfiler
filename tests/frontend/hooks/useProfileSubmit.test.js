import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { useProfileSubmit } from '@/hooks/useProfileSubmit';
import { FRONTEND_CONFIG } from '@/config';
import { createControllableXhr, installXhrQueue } from '../helpers/xhr';
import { abortablePendingPromise, jsonResponse } from '../helpers/mocks';

function makeStubs(overrides = {}) {
  return {
    setStatusError: vi.fn(),
    addUploadedPath: vi.fn(),
    addResultArtifactPaths: vi.fn(),
    setSessionResults: vi.fn(),
    setSelectedProfileReportPath: vi.fn(),
    setInlineReportPath: vi.fn(),
    databases: [{ id: 'db1', display_name: 'Test DB' }],
    selectedDatabaseId: 'db1',
    activeProfileMode: 'fasta',
    setUploadProgress: vi.fn(),
    beginUpload: vi.fn(),
    endUpload: vi.fn(),
    ...overrides,
  };
}

function makeSuccessResult(sampleName = 'sample-1') {
  return {
    sample_name: sampleName,
    reference_name: 'HSV-1',
    database_id: 'db1',
    report_html_path: `/data/results/${sampleName}.html`,
    created_at: '2026-05-12T10:00:00',
    resistance_hits: 1,
    mode: 'fasta',
  };
}

describe('useProfileSubmit — upload lifecycle (W9)', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('cancels in-flight uploads, no-ops when idle, and supports targeted vs global cancelUpload', async () => {
    const stubs = makeStubs({ activeProfileMode: 'vcf' });
    const { result } = renderHook(() => useProfileSubmit(stubs));

    // No-op when idle.
    act(() => {
      result.current.cancelUpload();
      result.current.cancelUpload('vcf');
    });
    expect(stubs.beginUpload).not.toHaveBeenCalled();

    // Targeted cancelUpload('vcf') aborts only VCF while Reference FASTA completes normally.
    const vcfXhr = createControllableXhr();
    const refXhr = createControllableXhr();
    installXhrQueue([vcfXhr, refXhr]);
    let pVcf;
    let pRef;
    act(() => {
      pVcf = result.current.uploadVcfFile(new File(['##VCF'], 's.vcf'));
      pRef = result.current.uploadReferenceFile(new File(['>ref'], 'ref.fasta'));
    });
    expect(stubs.beginUpload).toHaveBeenCalledTimes(2);
    act(() => result.current.cancelUpload('vcf'));
    await act(async () => { await pVcf; });
    expect(vcfXhr.abortedCount).toBeGreaterThanOrEqual(1);
    expect(refXhr.abortedCount).toBe(0);
    expect(result.current.vcfInput.vcf_id).toBe('');

    await act(async () => {
      refXhr.complete('up-ref-1');
      await pRef;
    });
    expect(result.current.vcfInput.reference_id).toBe('up-ref-1');
    expect(stubs.endUpload).toHaveBeenCalledTimes(2);

    // Global cancelUpload() cancels all concurrent uploads without surfacing statusError.
    const vcf2 = createControllableXhr();
    const bam2 = createControllableXhr();
    installXhrQueue([vcf2, bam2]);
    let pV2;
    let pB2;
    act(() => {
      pV2 = result.current.uploadVcfFile(new File(['##VCF'], 's2.vcf'));
      pB2 = result.current.uploadBamFile(new File(['bam'], 's2.bam'));
      result.current.cancelUpload();
    });
    await act(async () => { await Promise.all([pV2, pB2]); });
    expect(vcf2.abortedCount).toBeGreaterThanOrEqual(1);
    expect(bam2.abortedCount).toBeGreaterThanOrEqual(1);
    expect(stubs.setStatusError).not.toHaveBeenCalled();
  });

  it('handles rapid A -> B re-selection, ignores stale A, and clears prior ID on B failure or cancel across all inputs', async () => {
    const fastaA = createControllableXhr({ ignoreAbort: true });
    const fastaB = createControllableXhr();
    const vcfA = createControllableXhr();
    const vcfB = createControllableXhr();
    const refA = createControllableXhr();
    const refB = createControllableXhr();
    const bamA = createControllableXhr();
    const bamB = createControllableXhr();
    const jsonA = createControllableXhr();
    const jsonB = createControllableXhr();
    installXhrQueue([fastaA, fastaB, vcfA, vcfB, refA, refB, bamA, bamB, jsonA, jsonB]);

    const stubs = makeStubs();
    const { result } = renderHook(() => useProfileSubmit(stubs));

    // 1. FASTA: B aborts A, B wins, late A completion is ignored.
    act(() => result.current.setFastaInput((prev) => ({ ...prev, sample: 'KeepSample' })));
    let pA;
    let pB;
    act(() => {
      pA = result.current.uploadFastaFile(new File(['A'], 'a.fasta'));
      pB = result.current.uploadFastaFile(new File(['B'], 'b.fasta'));
    });
    expect(fastaA.abortedCount).toBeGreaterThanOrEqual(1);
    await act(async () => {
      fastaB.complete('up-fasta-B');
      await pB;
    });
    await act(async () => {
      fastaA.complete('up-fasta-A');
      await pA;
    });
    expect(stubs.addUploadedPath).toHaveBeenCalledTimes(1);
    expect(result.current.fastaInput).toMatchObject({ fasta_id: 'up-fasta-B', input_display_name: 'b.fasta', sample: 'KeepSample' });
    expect(stubs.setStatusError).not.toHaveBeenCalled();

    // 2. VCF: A succeeded -> B fails -> clears vcf_id while preserving sample & cutoffs.
    act(() => result.current.setVcfInput((prev) => ({ ...prev, sample: 'VcfSample', min_af: 0.25, min_depth: 20 })));
    let okA;
    await act(async () => {
      const p = result.current.uploadVcfFile(new File(['##VCF'], 'a.vcf'));
      vcfA.complete('up-vcf-A');
      okA = await p;
    });
    expect(okA).toBe(true);
    let pVcfB;
    act(() => { pVcfB = result.current.uploadVcfFile(new File(['BAD'], 'b.vcf')); });
    expect(result.current.vcfInput.vcf_id).toBe('');
    let okB;
    await act(async () => {
      vcfB.failStatus(400, 'Unsupported VCF format');
      okB = await pVcfB;
    });
    expect(okB).toBe(false);
    expect(result.current.vcfInput).toMatchObject({ vcf_id: '', sample: 'VcfSample', min_af: 0.25, min_depth: 20 });
    expect(stubs.setStatusError).toHaveBeenLastCalledWith(
      'Unsupported VCF format. Upload a VCF with standard headers such as ##fileformat and #CHROM.',
    );

    // 3. Reference, BAM, and JSON: A succeeded -> B canceled -> prior ID cleared.
    for (const [uploadFn, key, xhr1, xhr2, id1, readId, expectedCleared] of [
      ['uploadReferenceFile', 'reference', refA, refB, 'up-ref-A', () => result.current.vcfInput.reference_id, ''],
      ['uploadBamFile', 'bam', bamA, bamB, 'up-bam-A', () => result.current.vcfInput.bam_id, null],
      ['uploadJsonFile', 'json', jsonA, jsonB, 'up-json-A', () => result.current.jsonInputId, ''],
    ]) {
      await act(async () => {
        const p = result.current[uploadFn](new File(['DATA'], `a.${key}`));
        xhr1.complete(id1);
        await p;
      });
      expect(readId()).toBe(id1);
      let pCancel;
      act(() => {
        pCancel = result.current[uploadFn](new File(['DATA2'], `b.${key}`));
        result.current.cancelUpload(key);
      });
      await act(async () => { await pCancel; });
      expect(readId()).toBe(expectedCleared);
    }
  });

  it('aborts in-flight uploads and stops job polling on unmount', async () => {
    vi.useFakeTimers();
    const xhr = createControllableXhr();
    installXhrQueue([xhr]);
    const pollSignals = [];
    vi.stubGlobal('fetch', vi.fn((url, options = {}) => {
      const u = String(url);
      if (u.includes('/api/profile/fasta')) return Promise.resolve(jsonResponse({ job_id: 'job-unmount' }));
      if (u.includes('/api/jobs/job-unmount')) {
        pollSignals.push(options.signal);
        return Promise.resolve(jsonResponse({ status: 'running' }));
      }
      return Promise.resolve(jsonResponse({}));
    }));

    const stubs = makeStubs();
    const { result, unmount } = renderHook(() => useProfileSubmit(stubs));
    let upP;
    let jobP;
    act(() => {
      upP = result.current.uploadFastaFile(new File(['ATCG'], 'u.fasta'));
      jobP = result.current.runExampleProfile();
    });
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(FRONTEND_CONFIG.profile.jobPollIntervalMs);
    });
    expect(pollSignals.length).toBeGreaterThanOrEqual(1);

    unmount();
    await act(async () => { await Promise.all([upP, jobP]); });
    expect(xhr.abortedCount).toBeGreaterThanOrEqual(1);
    expect(pollSignals[0].aborted).toBe(true);
    expect(stubs.endUpload).toHaveBeenCalledTimes(1);
    expect(stubs.setSessionResults).not.toHaveBeenCalled();
  });
});

describe('useProfileSubmit — job polling & cancellation races (WA-025)', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('resets cancellation flag on failed DELETE and discards late succeeded payload when DELETE succeeds', async () => {
    vi.useFakeTimers();
    const baseMs = FRONTEND_CONFIG.profile.jobPollIntervalMs;

    // 1. DELETE fails -> job stays cancelable and next poll commits result.
    const recovered = makeSuccessResult('recovered');
    let polls1 = 0;
    vi.stubGlobal('fetch', vi.fn((url, opts = {}) => {
      const u = String(url);
      if (u.includes('/api/profile/fasta')) return Promise.resolve(jsonResponse({ job_id: 'job-del-fail' }));
      if (u.includes('/api/jobs/job-del-fail') && opts.method === 'DELETE') {
        return Promise.resolve(jsonResponse({ detail: 'Cancel failed' }, { ok: false, status: 500 }));
      }
      polls1 += 1;
      return Promise.resolve(jsonResponse(polls1 === 1 ? { status: 'running' } : { status: 'succeeded', result: recovered }));
    }));

    const stubs1 = makeStubs();
    const h1 = renderHook(() => useProfileSubmit(stubs1));
    let p1;
    act(() => { p1 = h1.result.current.runExampleProfile(); });
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(baseMs);
    });
    await act(async () => { await h1.result.current.cancelActiveJob(); });
    expect(stubs1.setStatusError).toHaveBeenCalledWith('Cancel failed');
    expect(h1.result.current.canCancelJob).toBe(true);
    expect(h1.result.current.isCancelingJob).toBe(false);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(baseMs);
      await p1;
    });
    expect(stubs1.setInlineReportPath).toHaveBeenCalledWith(recovered.report_html_path);
    h1.unmount();

    // 2. DELETE succeeds during 30s 429 backoff -> wakes poll immediately and rejects late 'succeeded'.
    let polls2 = 0;
    vi.stubGlobal('fetch', vi.fn((url, opts = {}) => {
      const u = String(url);
      if (u.includes('/api/profile/fasta')) return Promise.resolve(jsonResponse({ job_id: 'job-cancel-race' }));
      if (u.includes('/api/jobs/job-cancel-race') && opts.method === 'DELETE') return Promise.resolve(jsonResponse({}));
      polls2 += 1;
      if (polls2 === 1) {
        return Promise.resolve(jsonResponse({ detail: 'Too many requests' }, { ok: false, status: 429, headers: { 'Retry-After': '30' } }));
      }
      return Promise.resolve(jsonResponse({ status: 'succeeded', result: makeSuccessResult('ghost') }));
    }));

    const stubs2 = makeStubs();
    const h2 = renderHook(() => useProfileSubmit(stubs2));
    let p2;
    act(() => { p2 = h2.result.current.runExampleProfile(); });
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(baseMs);
    });
    await act(async () => {
      await h2.result.current.cancelActiveJob();
      await p2;
    });
    expect(polls2).toBe(2);
    expect(stubs2.setSessionResults).not.toHaveBeenCalled();
    expect(stubs2.setStatusError).toHaveBeenCalledWith('Job canceled by user.');
    expect(h2.result.current.isProfileBusy).toBe(false);
    expect(h2.result.current.canCancelJob).toBe(false);
  });

  it('prevents concurrent or double-submitted jobs from wiping busy flags or committing stale results', async () => {
    vi.useFakeTimers();
    const baseMs = FRONTEND_CONFIG.profile.jobPollIntervalMs;
    const exampleResult = makeSuccessResult('example');
    const vcfResult = makeSuccessResult('second');
    let vcfSubmits = 0;

    vi.stubGlobal('fetch', vi.fn((url, opts = {}) => {
      const u = String(url);
      if (u.includes('/api/regenerate/json')) return abortablePendingPromise(opts.signal);
      if (u.includes('/api/profile/fasta')) return Promise.resolve(jsonResponse({ job_id: 'job-example' }));
      if (u.includes('/api/jobs/job-example')) return Promise.resolve(jsonResponse({ status: 'succeeded', result: exampleResult }));
      if (u.includes('/api/profile/vcf')) {
        vcfSubmits += 1;
        return vcfSubmits === 1 ? abortablePendingPromise(opts.signal) : Promise.resolve(jsonResponse({ job_id: 'job-vcf-2' }));
      }
      if (u.includes('/api/jobs/job-vcf-2')) return Promise.resolve(jsonResponse({ status: 'succeeded', result: vcfResult }));
      return Promise.resolve(jsonResponse({}));
    }));

    // 1. Regenerate preempted by Example -> isRegenerateBusy clears, Example owns result.
    const stubs1 = makeStubs({ activeProfileMode: 'regenerate' });
    const h1 = renderHook(() => useProfileSubmit(stubs1));
    const jsonXhr = createControllableXhr();
    installXhrQueue([jsonXhr]);
    await act(async () => {
      const p = h1.result.current.uploadJsonFile(new File(['{}'], 'old.json'));
      jsonXhr.complete('up-json-1');
      await p;
    });
    let regenP;
    let exP;
    act(() => { regenP = h1.result.current.runRegenerateFromJson(); });
    expect(h1.result.current.isRegenerateBusy).toBe(true);
    act(() => { exP = h1.result.current.runExampleProfile(); });
    expect(h1.result.current.isRegenerateBusy).toBe(false);
    expect(h1.result.current.isProfileBusy).toBe(true);
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(baseMs);
      await Promise.all([regenP, exP]);
    });
    expect(stubs1.setInlineReportPath).toHaveBeenCalledWith(exampleResult.report_html_path);
    h1.unmount();

    // 2. Double submit of VCF keeps isProfileBusy true until second finishes.
    const stubs2 = makeStubs({ activeProfileMode: 'vcf' });
    const h2 = renderHook(() => useProfileSubmit(stubs2));
    let p1;
    let p2;
    act(() => {
      p1 = h2.result.current.runSelectedProfile();
      p2 = h2.result.current.runSelectedProfile();
    });
    await act(async () => { await p1; });
    expect(h2.result.current.isProfileBusy).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(baseMs);
      await p2;
    });
    expect(h2.result.current.isProfileBusy).toBe(false);
    expect(stubs2.setSessionResults).toHaveBeenCalledTimes(1);
  });

  it('handles 429 Retry-After, terminal 404/401/403, exponential 500 cap, and .vcf.gz sample name derivation', async () => {
    vi.useFakeTimers();
    const baseMs = FRONTEND_CONFIG.profile.jobPollIntervalMs;

    // 1. 429 Retry-After: 3 waits full 3000ms then succeeds.
    let attempt = 0;
    vi.stubGlobal('fetch', vi.fn((url) => {
      const u = String(url);
      if (u.includes('/api/profile/fasta')) return Promise.resolve(jsonResponse({ job_id: 'job-429' }));
      attempt += 1;
      if (attempt === 1) {
        return Promise.resolve(jsonResponse({ detail: 'Slow down' }, { ok: false, status: 429, headers: { 'Retry-After': '3' } }));
      }
      return Promise.resolve(jsonResponse({ status: 'succeeded', result: makeSuccessResult('after-429') }));
    }));
    const s429 = makeStubs();
    const h429 = renderHook(() => useProfileSubmit(s429));
    let p429;
    act(() => { p429 = h429.result.current.runExampleProfile(); });
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(baseMs);
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(2999); });
    expect(attempt).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
      await p429;
    });
    expect(attempt).toBe(2);
    expect(s429.setSessionResults).toHaveBeenCalledTimes(1);
    h429.unmount();

    // 2. Terminal 404/401/403 stop immediately without retry.
    for (const [status, detail] of [[404, 'Job not found'], [401, 'Session expired'], [403, 'Forbidden']]) {
      let calls = 0;
      vi.stubGlobal('fetch', vi.fn((url) => (
        String(url).includes('/api/profile/fasta')
          ? Promise.resolve(jsonResponse({ job_id: `job-${status}` }))
          : (calls += 1, Promise.resolve(jsonResponse({ detail }, { ok: false, status })))
      )));
      const sErr = makeStubs();
      const hErr = renderHook(() => useProfileSubmit(sErr));
      let pErr;
      act(() => { pErr = hErr.result.current.runExampleProfile(); });
      await act(async () => {
        await Promise.resolve();
        await vi.advanceTimersByTimeAsync(baseMs);
        await pErr;
      });
      expect(calls).toBe(1);
      expect(sErr.setStatusError).toHaveBeenCalledWith(detail);
      expect(hErr.result.current.isProfileBusy).toBe(false);
      hErr.unmount();
    }

    // 3. Transient 500s stop after maxConsecutiveErrors.
    let transientCalls = 0;
    vi.stubGlobal('fetch', vi.fn((url) => (
      String(url).includes('/api/profile/fasta')
        ? Promise.resolve(jsonResponse({ job_id: 'job-500' }))
        : (transientCalls += 1, Promise.resolve(jsonResponse({ detail: 'Backend error' }, { ok: false, status: 500 })))
    )));
    const s500 = makeStubs();
    const h500 = renderHook(() => useProfileSubmit(s500));
    let p500;
    act(() => { p500 = h500.result.current.runExampleProfile(); });
    await act(async () => {
      await vi.runAllTimersAsync();
      await p500;
    });
    expect(transientCalls).toBe(FRONTEND_CONFIG.batch.maxConsecutiveErrors);
    expect(s500.setStatusError).toHaveBeenCalledWith('Backend error');
    h500.unmount();

    // 4. .vcf.gz suffix stripped when deriving single VCF default sample name.
    const vcfXhr = createControllableXhr();
    const refXhr = createControllableXhr();
    installXhrQueue([vcfXhr, refXhr]);
    let submittedBody = null;
    vi.stubGlobal('fetch', vi.fn((url, opts = {}) => {
      if (String(url).includes('/api/profile/vcf')) {
        submittedBody = JSON.parse(opts.body);
        return Promise.resolve(jsonResponse({ job_id: 'job-vcf-gz' }));
      }
      return Promise.resolve(jsonResponse({ status: 'succeeded', result: makeSuccessResult('sample1') }));
    }));
    const hGz = renderHook(() => useProfileSubmit(makeStubs({ activeProfileMode: 'vcf' })));
    await act(async () => {
      const pV = hGz.result.current.uploadVcfFile(new File(['##VCF'], 'sample1.vcf.gz'));
      vcfXhr.complete('up-vcf-gz');
      await pV;
      const pR = hGz.result.current.uploadReferenceFile(new File(['>ref\nACGT'], 'ref.fasta'));
      refXhr.complete('up-ref');
      await pR;
    });
    let pGz;
    act(() => { pGz = hGz.result.current.runSelectedProfile(); });
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(baseMs);
      await pGz;
    });
    expect(submittedBody).toMatchObject({ sample: 'sample1', input_display_name: 'sample1.vcf.gz' });
  });
});
