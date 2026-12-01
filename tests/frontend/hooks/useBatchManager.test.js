import { StrictMode } from 'react';
import { describe, it, expect, beforeEach, vi, afterEach } from 'vitest';
import { renderHook, act, waitFor } from '@testing-library/react';
import { useBatchManager } from '@/hooks/useBatchManager';
import { installMockXhr } from '../helpers/xhr';
import { abortablePendingPromise, flushMacrotask, jsonResponse, mockBlobDownload } from '../helpers/mocks';

vi.stubGlobal('fetch', vi.fn());

vi.mock('@/config.js', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    FRONTEND_CONFIG: {
      ...actual.FRONTEND_CONFIG,
      profile: { ...actual.FRONTEND_CONFIG.profile, jobPollIntervalMs: 10 },
      batch: { ...actual.FRONTEND_CONFIG.batch, minPollIntervalMs: 10 },
    },
  };
});

let xhrCtl;

function makeStubs() {
  return {
    selectedDatabaseId: 'db1',
    addUploadedPath: vi.fn(),
    addResultArtifactPaths: vi.fn(),
    setSessionResults: vi.fn(),
    setUploadProgress: vi.fn(),
  };
}

async function uploadSingle(fn, fileName, uploadId, fileType, content = 'DATA') {
  const file = new File([content], fileName, { type: 'application/octet-stream' });
  let ret;
  await act(async () => {
    const p = fn([file]);
    xhrCtl.latest().triggerSuccess({ upload_id: uploadId, file_type: fileType, size_bytes: content.length });
    ret = await p;
  });
  return ret;
}

async function uploadRef(result, fileName = 'ref.fasta', uploadId = 'up-ref-1') {
  await act(async () => {
    const p = result.current.uploadBatchReferenceFasta(new File(['>r\nACGT'], fileName));
    xhrCtl.latest().triggerSuccess({ upload_id: uploadId, file_type: 'fasta', size_bytes: 8 });
    await p;
  });
}

async function resolveXhrSequence(promiseFactory, responses) {
  const start = xhrCtl.instances.length;
  let ret;
  await act(async () => {
    const p = promiseFactory();
    for (let i = 0; i < responses.length; i += 1) {
      await flushMacrotask();
      xhrCtl.instances[start + i].triggerSuccess(responses[i]);
    }
    ret = await p;
  });
  return ret;
}

describe('useBatchManager', () => {
  beforeEach(() => {
    xhrCtl = installMockXhr();
    vi.clearAllMocks();
    global.fetch.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
  });

  it('auto-pairs BAMs by stem (including .vcf.gz), reports unmatched/collisions via batchError, supports manual override & row removal, and aligns bam_ids', async () => {
    const { result } = renderHook(() => useBatchManager(makeStubs()));

    await uploadSingle(result.current.addBatchVcfFiles, 'sample1.vcf', 'up-vcf-1', 'vcf', '##VCF');
    await uploadSingle(result.current.addBatchVcfFiles, 'sample2.vcf.gz', 'up-vcf-2', 'vcf', '##VCF');

    // Clean match on sample1.bam -> no batchError; orphan + duplicate sample1.bam in one multi-select -> batchError lists both.
    const cleanPair = await uploadSingle(result.current.addBatchBamFiles, 'sample1.bam', 'up-bam-1', 'bam', 'BAM');
    expect(cleanPair).toEqual({ paired: ['sample1.bam'], unmatched: [], collisions: [] });
    expect(result.current.batchError).toBeNull();
    expect(result.current.batchVcfFiles[0]).toMatchObject({ bamId: 'up-bam-1', bamName: 'sample1.bam' });

    const multiPair = await resolveXhrSequence(
      () => result.current.addBatchBamFiles([
        new File(['BAM'], 'orphan.bam'),
        new File(['BAM'], 'sample2.bam'),
        new File(['BAM'], 'sample2.bam'),
        new File(['BAM'], 'sample1.bam'),
      ]),
      [
        { upload_id: 'up-bam-orphan', file_type: 'bam', size_bytes: 3 },
        { upload_id: 'up-bam-2', file_type: 'bam', size_bytes: 3 },
        { upload_id: 'up-bam-2-dup', file_type: 'bam', size_bytes: 3 },
        { upload_id: 'up-bam-1-dup', file_type: 'bam', size_bytes: 3 },
      ],
    );
    expect(multiPair).toEqual({
      paired: ['sample2.bam'],
      unmatched: ['orphan.bam'],
      collisions: ['sample2.bam', 'sample1.bam'],
    });
    expect(result.current.batchVcfFiles[0].bamId).toBe('up-bam-1');
    expect(result.current.batchVcfFiles[1].bamId).toBe('up-bam-2');
    expect(result.current.batchError).toContain('orphan.bam');
    expect(result.current.batchError).toMatch(/matched no VCF row/);
    expect(result.current.batchError).toMatch(/already paired/);

    // Manual override replaces prior BAM on row 0; removing row 0 drops it together with its BAM.
    const row0Id = result.current.batchVcfFiles[0].rowId;
    await act(async () => {
      const p = result.current.attachBatchBam(row0Id, new File(['BAM'], 'manual.bam'));
      xhrCtl.latest().triggerSuccess({ upload_id: 'up-bam-manual', file_type: 'bam', size_bytes: 3 });
      await p;
    });
    expect(result.current.batchVcfFiles[0]).toMatchObject({ bamId: 'up-bam-manual', bamName: 'manual.bam' });

    act(() => result.current.removeBatchFile(row0Id));
    expect(result.current.batchVcfFiles).toHaveLength(1);
    expect(result.current.batchVcfFiles[0].name).toBe('sample2.vcf.gz');

    // Add unpaired sample3.vcf and submit: bam_ids aligns with vcf_ids, .vcf.gz stripped from sample_names, files cleared post-submit.
    await uploadSingle(result.current.addBatchVcfFiles, 'sample3.vcf', 'up-vcf-3', 'vcf', '##VCF');

    // Without reference FASTA -> clean error.
    await act(async () => {
      await result.current.submitBatch();
    });
    expect(result.current.batchError).toMatch(/reference FASTA/i);
    expect(result.current.batchSubmitting).toBe(false);

    await uploadRef(result);
    let submittedBody;
    global.fetch.mockImplementation(async (_url, options) => {
      if (options?.body) submittedBody = JSON.parse(options.body);
      return jsonResponse({
        samples: [
          { job_id: 'j1', sample_name: 'sample2', status: 'succeeded' },
          { job_id: 'j2', sample_name: 'sample3', status: 'succeeded' },
        ],
        total: 2,
      });
    });

    await act(async () => {
      await result.current.submitBatch();
    });
    expect(submittedBody.bam_ids).toEqual(['up-bam-2', null]);
    expect(submittedBody.sample_names).toEqual(['sample2', 'sample3']);
    expect(submittedBody.input_display_names).toEqual(['sample2.vcf.gz', 'sample3.vcf']);
    expect(result.current.batchVcfFiles).toHaveLength(0);
    expect(result.current.batchSamples).toHaveLength(2);
    expect(result.current.batchSamples[0]).not.toHaveProperty('report_url');
  });

  it('handles JSON regenerate batch: upload, row removal, payload contract, artifact bundle download, 429 cooldown, and reset', async () => {
    const stubs = makeStubs();
    const { result } = renderHook(() => useBatchManager(stubs));

    await uploadSingle(result.current.addBatchJsonFiles, 'sample1.results.json', 'up-json-1', 'json', '{"run":{}}');
    await uploadSingle(result.current.addBatchJsonFiles, 'sample2.results.json', 'up-json-2', 'json', '{"run":{}}');
    await uploadSingle(result.current.addBatchJsonFiles, 'sample3.results.json', 'up-json-3', 'json', '{"run":{}}');
    expect(stubs.addUploadedPath).toHaveBeenCalledWith('up-json-1');

    act(() => result.current.setBatchMode('json'));
    act(() => result.current.removeBatchFile(result.current.batchJsonFiles[2].rowId));
    expect(result.current.batchJsonFiles.map((f) => f.name)).toEqual(['sample1.results.json', 'sample2.results.json']);

    // 429 without Retry-After falls back to 60s cooldown.
    global.fetch.mockResolvedValueOnce(jsonResponse({ detail: 'rate limited' }, { ok: false, status: 429 }));
    await act(async () => {
      await result.current.submitBatch();
    });
    expect(result.current.batchError).toMatch(/Rate limit/);
    expect(result.current.batchRateLimitCooldown).toBe(60);

    // Successful submit + poll + downloadAllBatchArtifacts.
    let submittedBody;
    global.fetch.mockImplementation(async (url, options) => {
      if (String(url).includes('/api/regenerate/batch')) {
        submittedBody = JSON.parse(options.body);
        return jsonResponse({ samples: [{ job_id: 'j1', sample_name: 'sample1', status: 'queued' }], total: 1 });
      }
      return jsonResponse({ status: 'succeeded', result: { artifact_ids: ['id-html', 'id-json', 'id-pdf', 'id-tsv'] } });
    });

    await act(async () => {
      await result.current.submitBatch();
    });
    expect(submittedBody).toMatchObject({
      json_ids: ['up-json-1', 'up-json-2'],
      sample_names: ['sample1.results', 'sample2.results'],
      input_display_names: ['sample1.results.json', 'sample2.results.json'],
      database_id: 'db1',
    });
    expect(submittedBody.reference_id).toBeUndefined();
    expect(submittedBody.db_path).toBeUndefined();
    expect(submittedBody.min_af).toBeUndefined();

    await waitFor(() => {
      expect(result.current.batchSamples[0]?.artifactIds).toEqual(['id-html', 'id-json', 'id-pdf', 'id-tsv']);
    });

    const dl = mockBlobDownload();
    try {
      await act(async () => {
        await result.current.downloadAllBatchArtifacts();
      });
    } finally {
      dl.restore();
    }
    const bundleCall = global.fetch.mock.calls.find(([u]) => String(u).includes('/api/artifact-bundle'));
    expect(JSON.parse(bundleCall[1].body)).toEqual({ artifact_ids: ['id-html', 'id-json', 'id-pdf', 'id-tsv'] });

    // resetBatch clears JSON files.
    await uploadSingle(result.current.addBatchJsonFiles, 'extra.results.json', 'up-json-4', 'json', '{}');
    act(() => result.current.resetBatch());
    expect(result.current.batchJsonFiles).toHaveLength(0);
  });

  it('tracks isBatchUploading, cancels multi-file/concurrent uploads cleanly, and does not suppress subsequent real upload errors', async () => {
    const { result } = renderHook(() => useBatchManager(makeStubs()));
    expect(result.current.isBatchUploading).toBe(false);

    // Multi-file loop completes and clears isBatchUploading.
    await resolveXhrSequence(
      () => result.current.addBatchVcfFiles([new File(['##VCF'], 's1.vcf'), new File(['##VCF'], 's2.vcf')]),
      [
        { upload_id: 'up-vcf-1', file_type: 'vcf', size_bytes: 5 },
        { upload_id: 'up-vcf-2', file_type: 'vcf', size_bytes: 5 },
      ],
    );
    expect(result.current.isBatchUploading).toBe(false);
    expect(result.current.batchVcfFiles).toHaveLength(2);

    // Canceling a multi-file loop stops before file2 and clears error/busy flags.
    const beforeCount = xhrCtl.instances.length;
    let loopPromise;
    act(() => {
      loopPromise = result.current.addBatchVcfFiles([new File(['##VCF'], 's3.vcf'), new File(['##VCF'], 's4.vcf')]);
    });
    expect(result.current.isBatchUploading).toBe(true);
    expect(xhrCtl.instances).toHaveLength(beforeCount + 1);
    await act(async () => {
      result.current.cancelBatchUpload();
      await loopPromise;
    });
    expect(xhrCtl.instances).toHaveLength(beforeCount + 1);
    expect(result.current.isBatchUploading).toBe(false);
    expect(result.current.batchError).toBeNull();

    // Concurrent VCF + reference FASTA cancel aborts both XHRs.
    let pVcf;
    let pRef;
    act(() => {
      pVcf = result.current.addBatchVcfFiles([new File(['##VCF'], 'c.vcf')]);
      pRef = result.current.uploadBatchReferenceFasta(new File(['>r\nACGT'], 'ref.fasta'));
    });
    const [xhrVcf, xhrRef] = xhrCtl.instances.slice(-2);
    await act(async () => {
      result.current.cancelBatchUpload();
      await Promise.all([pVcf, pRef]);
    });
    expect(xhrVcf.abortedCount).toBe(1);
    expect(xhrRef.abortedCount).toBe(1);
    expect(result.current.isBatchUploading).toBe(false);
    expect(result.current.batchError).toBeNull();

    // Canceled BAM & ref uploads do not suppress subsequent 500 upload errors.
    for (const startFn of [
      (hook) => hook.current.attachBatchBam('batch-row-1', new File(['BAM'], 'a.bam')),
      (hook) => hook.current.uploadBatchReferenceFasta(new File(['>r'], 'a.fasta')),
    ]) {
      const { result: hook } = renderHook(() => useBatchManager(makeStubs()));
      let canceledP;
      act(() => {
        canceledP = startFn(hook);
      });
      await act(async () => {
        hook.current.cancelBatchUpload();
        await canceledP;
      });
      expect(hook.current.batchError).toBeNull();

      await act(async () => {
        const failP = startFn(hook);
        xhrCtl.latest().failStatus(500, 'Upload failed: 500');
        await failP;
      });
      expect(hook.current.batchError).not.toBeNull();
    }
  });

  it('W1/WA-007 & WA-048: targets immutable rowId across deletions, enforces batchMaxSamples capacity, and preserves rowId parity under StrictMode', async () => {
    const { result } = renderHook(() => useBatchManager(makeStubs()));
    await uploadSingle(result.current.addBatchVcfFiles, 'sample1.vcf', 'up-vcf-1', 'vcf');
    await uploadSingle(result.current.addBatchVcfFiles, 'sample2.vcf', 'up-vcf-2', 'vcf');
    const [row1Id, row2Id] = result.current.batchVcfFiles.map((r) => r.rowId);

    // attachBatchBam targets row2Id even after row1 is deleted mid-upload.
    let bamPromise;
    act(() => {
      bamPromise = result.current.attachBatchBam(row2Id, new File(['BAM'], 'override.bam'));
      result.current.removeBatchFile(row1Id);
    });
    await act(async () => {
      xhrCtl.latest().triggerSuccess({ upload_id: 'up-bam-2', file_type: 'bam', size_bytes: 3 });
      await bamPromise;
    });
    expect(result.current.batchVcfFiles).toHaveLength(1);
    expect(result.current.batchVcfFiles[0]).toMatchObject({ rowId: row2Id, bamId: 'up-bam-2' });

    // addBatchBamFiles skips a row deleted mid-batch while still pairing surviving row2.
    act(() => result.current.resetBatch());
    await uploadSingle(result.current.addBatchVcfFiles, 'sample1.vcf', 'up-vcf-1', 'vcf');
    await uploadSingle(result.current.addBatchVcfFiles, 'sample2.vcf', 'up-vcf-2', 'vcf');
    const [r1, r2] = result.current.batchVcfFiles.map((r) => r.rowId);
    const start = xhrCtl.instances.length;
    let pairing;
    await act(async () => {
      const p = result.current.addBatchBamFiles([new File(['BAM'], 'sample1.bam'), new File(['BAM'], 'sample2.bam')]);
      await flushMacrotask();
      result.current.removeBatchFile(r1);
      xhrCtl.instances[start].triggerSuccess({ upload_id: 'up-b1', file_type: 'bam', size_bytes: 3 });
      await flushMacrotask();
      xhrCtl.instances[start + 1].triggerSuccess({ upload_id: 'up-b2', file_type: 'bam', size_bytes: 3 });
      pairing = await p;
    });
    expect(pairing).toEqual({ paired: ['sample2.bam'], unmatched: ['sample1.bam'], collisions: [] });
    expect(result.current.batchVcfFiles[0]).toMatchObject({ rowId: r2, bamId: 'up-b2' });

    // Capacity guard: 0 uploads when existing files >= batchMaxSamples.
    act(() => result.current.setBatchMaxSamples(1));
    const beforeCap = xhrCtl.instances.length;
    await act(async () => {
      await result.current.addBatchVcfFiles([new File(['##VCF'], 'extra.vcf')]);
    });
    expect(xhrCtl.instances).toHaveLength(beforeCap);

    // FASTA row removal + setBatchMode no-op on same mode & abort on real mode change.
    act(() => result.current.setBatchMaxSamples(25));
    act(() => result.current.setBatchMode('fasta'));
    await resolveXhrSequence(
      () => result.current.addBatchFastaFiles([new File(['>a\nACGT'], 'a.fasta'), new File(['>b\nACGT'], 'b.fasta')]),
      [
        { upload_id: 'up-fa-1', file_type: 'fasta', size_bytes: 8 },
        { upload_id: 'up-fa-2', file_type: 'fasta', size_bytes: 8 },
      ],
    );
    act(() => result.current.removeBatchFile(result.current.batchFastaFiles[0].rowId));
    expect(result.current.batchFastaFiles.map((f) => f.name)).toEqual(['b.fasta']);

    act(() => result.current.setBatchMode('fasta'));
    expect(result.current.batchFastaFiles).toHaveLength(1);
    let lateFa;
    act(() => {
      lateFa = result.current.addBatchFastaFiles([new File(['>c\nACGT'], 'late.fasta')]);
    });
    await act(async () => {
      result.current.setBatchMode('vcf');
      await lateFa;
    });
    expect(result.current.batchMode).toBe('vcf');
    expect(result.current.isBatchUploading).toBe(false);

    // StrictMode same-tick pre-commit VCF + BAM pairing & clean sequential rowIds across modes.
    const { result: strict } = renderHook(() => useBatchManager(makeStubs()), { wrapper: StrictMode });
    let strictPair;
    await act(async () => {
      const pVcf = strict.current.addBatchVcfFiles([new File(['##VCF'], 'sample1.vcf')]);
      xhrCtl.latest().triggerSuccess({ upload_id: 'up-s-vcf1', file_type: 'vcf', size_bytes: 5 });
      await pVcf;
      const pBam = strict.current.addBatchBamFiles([new File(['BAM'], 'sample1.bam')]);
      xhrCtl.latest().triggerSuccess({ upload_id: 'up-s-bam1', file_type: 'bam', size_bytes: 3 });
      strictPair = await pBam;
    });
    expect(strictPair.paired).toEqual(['sample1.bam']);
    expect(strict.current.batchVcfFiles[0]).toMatchObject({ rowId: 'batch-row-1', bamId: 'up-s-bam1' });
    await uploadSingle(strict.current.addBatchVcfFiles, 'sample2.vcf', 'up-s-vcf2', 'vcf');
    expect(strict.current.batchVcfFiles[1].rowId).toBe('batch-row-2');
    act(() => strict.current.setBatchMode('fasta'));
    await uploadSingle(strict.current.addBatchFastaFiles, 'a.fasta', 'up-s-fa1', 'fasta');
    expect(strict.current.batchFastaFiles[0].rowId).toBe('batch-row-3');
    act(() => strict.current.setBatchMode('json'));
    await uploadSingle(strict.current.addBatchJsonFiles, 'a.json', 'up-s-j1', 'json');
    expect(strict.current.batchJsonFiles[0].rowId).toBe('batch-row-4');
  });

  it('W2 & W4: handles polling abort on reset/stop/unmount, Retry-After single-interval countdown, late 429 suppression, and rapid double submit', async () => {
    const { result, unmount } = renderHook(() => useBatchManager(makeStubs()));
    act(() => result.current.setBatchMode('fasta'));
    await uploadSingle(result.current.addBatchFastaFiles, 'batchA.fasta', 'up-a', 'fasta');

    // 1. resetBatch during polling aborts poll signal and clears batchSamples.
    let pollSignal;
    global.fetch.mockImplementation(async (url, options) => {
      if (String(url).includes('/api/profile/batch/fasta')) {
        return jsonResponse({ samples: [{ job_id: 'job-a', sample_name: 'batchA', status: 'running' }] });
      }
      pollSignal = options?.signal;
      return abortablePendingPromise(options?.signal);
    });

    let pReset;
    act(() => {
      pReset = result.current.submitBatch();
    });
    await waitFor(() => expect(result.current.isBatchPolling).toBe(true));
    await waitFor(() => expect(pollSignal).toBeDefined());
    await act(async () => {
      result.current.resetBatch();
      await pReset;
    });
    expect(pollSignal.aborted).toBe(true);
    expect(result.current.batchSubmitted).toBe(false);
    expect(result.current.batchSamples).toEqual([]);

    // 2. stopBatchPolling halts polling while keeping batchSamples visible.
    await uploadSingle(result.current.addBatchFastaFiles, 's1.fasta', 'up-f1', 'fasta');
    let pStop;
    act(() => {
      pStop = result.current.submitBatch();
    });
    await waitFor(() => expect(result.current.isBatchPolling).toBe(true));
    await act(async () => {
      result.current.stopBatchPolling();
      await pStop;
    });
    expect(result.current.isBatchPolling).toBe(false);
    expect(result.current.batchSubmitted).toBe(true);
    expect(result.current.batchSamples[0].status).toBe('running');

    // 3. Rapid double submitBatch keeps batchSubmitting true until second completes.
    act(() => result.current.resetBatch());
    await uploadSingle(result.current.addBatchFastaFiles, 's2.fasta', 'up-f2', 'fasta');
    let resolveSecond;
    let calls = 0;
    global.fetch.mockImplementation((_url, options) => {
      calls += 1;
      if (calls === 1) return abortablePendingPromise(options?.signal);
      return new Promise((resolve) => {
        resolveSecond = resolve;
      });
    });
    let sub1;
    let sub2;
    act(() => {
      sub1 = result.current.submitBatch();
      sub2 = result.current.submitBatch();
    });
    await act(async () => {
      await sub1;
    });
    expect(result.current.batchSubmitting).toBe(true);
    await act(async () => {
      resolveSecond(jsonResponse({ samples: [{ job_id: 'j2', sample_name: 's2', status: 'succeeded' }] }));
      await sub2;
    });
    expect(result.current.batchSubmitting).toBe(false);
    expect(result.current.batchSubmitted).toBe(true);

    // 4. Late 429 response after resetBatch does not leak cooldown or error.
    act(() => result.current.resetBatch());
    act(() => result.current.setBatchMode('json'));
    await uploadSingle(result.current.addBatchJsonFiles, 's1.json', 'up-j1', 'json');
    let resolveLate429;
    global.fetch.mockImplementationOnce(() => new Promise((r) => { resolveLate429 = r; }));
    let pLate;
    act(() => {
      pLate = result.current.submitBatch();
    });
    await waitFor(() => expect(resolveLate429).toBeDefined());
    await act(async () => {
      result.current.resetBatch();
      resolveLate429(jsonResponse({ detail: 'rate limited' }, { ok: false, status: 429, headers: { 'Retry-After': '45' } }));
      await pLate;
    });
    expect(result.current.batchRateLimitCooldown).toBe(0);
    expect(result.current.batchError).toBeNull();

    // 5. Retry-After header counts down on a single interval.
    await uploadSingle(result.current.addBatchJsonFiles, 's2.json', 'up-j2', 'json');
    global.fetch.mockResolvedValueOnce(
      jsonResponse({ detail: 'rate limited' }, { ok: false, status: 429, headers: { 'Retry-After': '17' } }),
    );
    vi.useFakeTimers();
    const intervalSpy = vi.spyOn(globalThis, 'setInterval');
    await act(async () => {
      await result.current.submitBatch();
    });
    expect(result.current.batchRateLimitCooldown).toBe(17);
    expect(intervalSpy).toHaveBeenCalledTimes(1);
    await act(async () => {
      vi.advanceTimersByTime(3000);
    });
    expect(result.current.batchRateLimitCooldown).toBe(14);
    expect(intervalSpy).toHaveBeenCalledTimes(1);
    vi.useRealTimers();

    // 6. Unmount aborts active polling.
    act(() => result.current.resetBatch());
    act(() => result.current.setBatchMode('fasta'));
    await uploadSingle(result.current.addBatchFastaFiles, 'u.fasta', 'up-u', 'fasta');
    let unmountSignal;
    global.fetch.mockImplementation(async (url, options) => {
      if (String(url).includes('/api/profile/batch/fasta')) {
        return jsonResponse({ samples: [{ job_id: 'job-u', sample_name: 'u', status: 'queued' }] });
      }
      unmountSignal = options?.signal;
      return abortablePendingPromise(options?.signal);
    });
    let pUnmount;
    act(() => {
      pUnmount = result.current.submitBatch();
    });
    await waitFor(() => expect(unmountSignal).toBeDefined());
    unmount();
    expect(unmountSignal.aborted).toBe(true);
    await pUnmount;
  });

  it('aborts downloadAllBatchArtifacts on resetBatch/setBatchMode, enforces re-entrancy, and suppresses stale errors', async () => {
    const { result } = renderHook(() => useBatchManager(makeStubs()));

    async function runSucceededVcfBatch(idSuffix) {
      await uploadSingle(result.current.addBatchVcfFiles, `sample${idSuffix}.vcf`, `up-vcf-${idSuffix}`, 'vcf');
      await uploadRef(result, `ref${idSuffix}.fasta`, `up-ref-${idSuffix}`);
      global.fetch.mockImplementation(async (url) => (
        String(url).includes('/api/profile/batch/vcf')
          ? jsonResponse({ samples: [{ job_id: `j${idSuffix}`, sample_name: `s${idSuffix}`, status: 'queued' }], total: 1 })
          : jsonResponse({ status: 'succeeded', result: { artifact_ids: [`art-${idSuffix}`] } })
      ));
      await act(async () => {
        await result.current.submitBatch();
      });
      await waitFor(() => expect(result.current.batchSamples[0]?.artifactIds).toEqual([`art-${idSuffix}`]));
    }

    await runSucceededVcfBatch('1');
    const signals = [];
    let rejectBundle;
    global.fetch.mockImplementation((_url, options = {}) => {
      signals.push(options.signal);
      return new Promise((_res, rej) => { rejectBundle = rej; });
    });

    let dl1;
    let dl2;
    act(() => {
      dl1 = result.current.downloadAllBatchArtifacts();
      dl2 = result.current.downloadAllBatchArtifacts(); // re-entrancy guard
    });
    expect(signals).toHaveLength(1);
    expect(result.current.isBatchDownloadBusy).toBe(true);

    act(() => result.current.resetBatch());
    expect(signals[0].aborted).toBe(true);
    expect(result.current.isBatchDownloadBusy).toBe(false);
    await act(async () => {
      rejectBundle(new Error('Old batch failure'));
      await Promise.all([dl1, dl2]);
    });
    expect(result.current.batchError).toBeNull();

    // setBatchMode also aborts active download and suppresses stale error.
    await runSucceededVcfBatch('2');
    let modeSignal;
    let rejectMode;
    global.fetch.mockImplementation((_url, options = {}) => {
      modeSignal = options.signal;
      return new Promise((_res, rej) => { rejectMode = rej; });
    });
    let dlMode;
    act(() => {
      dlMode = result.current.downloadAllBatchArtifacts();
    });
    act(() => result.current.setBatchMode('fasta'));
    expect(modeSignal.aborted).toBe(true);
    expect(result.current.isBatchDownloadBusy).toBe(false);
    await act(async () => {
      rejectMode(new Error('Mode switch stale error'));
      await dlMode;
    });
    expect(result.current.batchError).toBeNull();
  });
});
