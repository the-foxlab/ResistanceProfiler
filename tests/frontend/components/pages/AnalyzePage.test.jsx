import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, fireEvent, screen, act } from '@testing-library/react';

import { AnalyzePage } from '@/components/pages/AnalyzePage';
import { ThemeContext } from '@/hooks/useTheme';
import { useBatchManager } from '@/hooks/useBatchManager';
import { makeAnalyzeLogic } from '../../helpers/analyzeLogic';

function minimalLogic(overrides = {}) {
  return makeAnalyzeLogic({
    buildReportUrl: (path) => `http://127.0.0.1:8000/api/report?artifact_id=${path}`,
    buildArtifactUrl: (path) => `http://127.0.0.1:8000/api/artifact?artifact_id=${path}`,
    ...overrides,
  });
}

function dispatchReportMessage(type, payload, { origin = 'http://127.0.0.1:8000', source = null } = {}) {
  act(() => {
    window.dispatchEvent(new MessageEvent('message', { data: { type, ...payload }, origin, source }));
  });
}

describe('AnalyzePage', () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('hides report toolbar until a report exists and keeps VCF cutoffs collapsed in Advanced options', () => {
    const { rerender } = render(<AnalyzePage logic={minimalLogic()} />);
    expect(document.querySelector('.analyze-report-actions')).not.toBeInTheDocument();

    const advancedOptions = document.querySelector('.profile-upload-row-vcf .profile-advanced-options');
    expect(advancedOptions).not.toHaveAttribute('open');
    expect(advancedOptions).toContainElement(document.querySelector('[data-tour-target="vcf-frequency-cutoff"]'));
    expect(advancedOptions).toContainElement(document.querySelector('[data-tour-target="vcf-coverage-cutoff"]'));

    rerender(<AnalyzePage logic={minimalLogic({
      reportOptions: [{ path: 'report.html', label: 'sample (reference)', pdfPath: 'report.pdf' }],
      selectedProfileReportPath: 'report.html',
    })} />);
    expect(document.querySelector('.analyze-report-actions')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Download PDF' })).toBeInTheDocument();
  });

  it('handles embedded report postMessages (plot, structure, sequence, height), enforces origin, toggles DNA/Protein, and closes on Escape', () => {
    render(<AnalyzePage logic={minimalLogic({ inlineReportPath: 'r1' })} />);
    const frame = document.querySelector('.workspace-frame');
    const source = frame?.contentWindow ?? null;

    // Foreign origin messages are rejected across all message types.
    dispatchReportMessage('respro:open-plot', { src: 'blob:evil', alt: 'x' }, { origin: 'https://evil.example' });
    dispatchReportMessage('respro:open-structure', { src: 'blob:evil', title: 'Drug X' }, { origin: 'https://evil.example' });
    dispatchReportMessage('respro:open-sequence', { title: 'PR', ntSequence: 'ACGT', aaSequence: 'M' }, { origin: 'https://evil.example' });
    dispatchReportMessage('respro:report-height', { height: 9999 }, { origin: 'https://evil.example', source });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(frame.style.height).toBe('');

    // Valid height + plot modal + Escape.
    dispatchReportMessage('respro:report-height', { height: 1234 }, { source });
    expect(frame.style.height).toBe('1236px');

    dispatchReportMessage('respro:open-plot', { src: 'blob:plot', alt: 'Resistance plot' }, { source });
    const plotDialog = screen.getByRole('dialog', { name: /resistance plot/i });
    expect(plotDialog.querySelector('.report-preview-plot-image')).toHaveAttribute('src', 'blob:plot');
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Structure modal + Escape.
    dispatchReportMessage('respro:open-structure', { src: 'blob:struct', title: 'Zidovudine' }, { source });
    const structDialog = screen.getByRole('dialog', { name: /chemical structure of zidovudine/i });
    expect(structDialog.querySelector('.report-preview-plot-image')).toHaveAttribute('alt', 'Chemical structure of Zidovudine');
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    // Sequence modal + DNA/Protein toggle + Escape.
    dispatchReportMessage('respro:open-sequence', { title: 'Protease', ntSequence: 'ACGTACGT', aaSequence: 'TVTV' }, { source });
    const seqDialog = screen.getByRole('dialog', { name: /feature sequence/i });
    const block = seqDialog.querySelector('.report-preview-sequence-block');
    expect(seqDialog.querySelector('.report-preview-sequence-title')).toHaveTextContent('Protease');
    expect(block).toHaveTextContent('ACGTACGT');
    fireEvent.click(seqDialog.querySelector('.seq-toggle-btn:last-child'));
    expect(block).toHaveTextContent('TVTV');
    fireEvent.click(seqDialog.querySelector('.seq-toggle-btn:first-child'));
    expect(block).toHaveTextContent('ACGTACGT');
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('resolves relative reportOrigin across submode remounts and reposts theme on iframe load', () => {
    const relativeUrl = (path) => `/api/report?artifact_id=${path}`;
    const singleProps = minimalLogic({ inlineReportPath: 'r1', buildReportUrl: relativeUrl, analyzeSubMode: 'single' });
    const { rerender } = render(
      <ThemeContext.Provider value="dark">
        <AnalyzePage logic={singleProps} />
      </ThemeContext.Provider>,
    );

    const frame = document.querySelector('.workspace-frame');
    const postMessage = vi.spyOn(frame.contentWindow, 'postMessage').mockImplementation(() => {});
    fireEvent.load(frame);
    expect(postMessage).toHaveBeenCalledOnce();
    expect(postMessage).toHaveBeenCalledWith({ type: 'respro:report-theme', theme: 'dark' }, '*');

    function dispatchFromFrame(type, payload) {
      const f = document.querySelector('.workspace-frame');
      act(() => {
        window.dispatchEvent(new MessageEvent('message', {
          data: { type, ...payload },
          origin: new URL(f?.src, window.location.href).origin,
          source: f?.contentWindow ?? null,
        }));
      });
    }

    // Unmount iframe (single -> batch -> single) and verify relative reportOrigin still accepts messages.
    rerender(<ThemeContext.Provider value="dark"><AnalyzePage logic={{ ...singleProps, analyzeSubMode: 'batch' }} /></ThemeContext.Provider>);
    rerender(<ThemeContext.Provider value="dark"><AnalyzePage logic={singleProps} /></ThemeContext.Provider>);

    dispatchFromFrame('respro:open-plot', { src: 'blob:plot', alt: 'Resistance plot' });
    expect(screen.getByRole('dialog', { name: /resistance plot/i }).querySelector('.report-preview-plot-image')).toHaveAttribute('src', 'blob:plot');
    dispatchFromFrame('respro:open-structure', { src: 'blob:struct', title: 'Zidovudine' });
    expect(screen.getByRole('dialog', { name: /chemical structure of zidovudine/i })).toBeInTheDocument();
    dispatchFromFrame('respro:open-sequence', { title: 'PR', ntSequence: 'ACGT', aaSequence: 'M' });
    expect(screen.getByRole('dialog', { name: /feature sequence/i })).toBeInTheDocument();
  });

  it('gates submit/cancel/clear-all controls, preserves batch uploads on mode switch, and keeps Upload progress visible', () => {
    const cancelUpload = vi.fn();
    const cancelBatchUpload = vi.fn();
    const resetBatch = vi.fn();
    const setAnalyzeSubMode = vi.fn();

    // Single mode uploading -> Analyze disabled, Cancel visible, Clear all hidden, progress bar visible.
    const { rerender } = render(<AnalyzePage logic={minimalLogic({
      analyzeSubMode: 'single',
      activeProfileMode: 'fasta',
      fastaInput: { fasta_id: 'up-1', input_display_name: 'a.fasta', sample: '' },
      isUploading: true,
      cancelUpload,
      resetBatch,
      setAnalyzeSubMode,
    })} />);
    expect(screen.getByRole('button', { name: 'Analyze' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: /clear all/i })).not.toBeInTheDocument();
    expect(screen.getByLabelText('Upload progress')).toBeInTheDocument();

    const singleCancel = screen.getByRole('button', { name: 'Cancel' });
    expect(singleCancel).toHaveAttribute('title', 'Cancel');
    fireEvent.click(singleCancel);
    expect(cancelUpload).toHaveBeenCalledTimes(1);

    // Switching to batch mode preserves uploads (does not call resetBatch).
    fireEvent.click(screen.getByRole('button', { name: /multiple samples/i }));
    expect(resetBatch).not.toHaveBeenCalled();
    expect(setAnalyzeSubMode).toHaveBeenCalledWith('batch');

    // Single mode finished uploading + report shown -> Analyze enabled, Cancel hidden, progress bar visible.
    rerender(<AnalyzePage logic={minimalLogic({
      analyzeSubMode: 'single',
      activeProfileMode: 'fasta',
      fastaInput: { fasta_id: 'up-1', input_display_name: 'a.fasta', sample: '' },
      inlineReportPath: 'reports/r1.html',
      isUploading: false,
    })} />);
    expect(screen.getByRole('button', { name: 'Analyze' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument();
    expect(screen.getByLabelText('Upload progress')).toBeInTheDocument();

    // Batch mode uploading -> Submit disabled, Cancel calls cancelBatchUpload, Clear all calls resetBatch.
    rerender(<AnalyzePage logic={minimalLogic({
      analyzeSubMode: 'batch',
      batchSubmitted: false,
      batchMode: 'fasta',
      batchFastaFiles: [{ rowId: 'row-1', uploadId: 'up-1', name: 'a.fasta', size: 1 }],
      isBatchUploading: true,
      cancelBatchUpload,
      resetBatch,
    })} />);
    expect(screen.getByRole('button', { name: 'Submit batch' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(cancelBatchUpload).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: /clear all/i }));
    expect(resetBatch).toHaveBeenCalledTimes(1);

    // Batch idle with files -> Submit enabled; batch empty -> Clear all hidden; batch submitted -> progress bar visible.
    rerender(<AnalyzePage logic={minimalLogic({
      analyzeSubMode: 'batch',
      batchSubmitted: false,
      batchMode: 'fasta',
      batchFastaFiles: [{ rowId: 'row-1', uploadId: 'up-1', name: 'a.fasta', size: 1 }],
      isBatchUploading: false,
    })} />);
    expect(screen.getByRole('button', { name: 'Submit batch' })).toBeEnabled();

    rerender(<AnalyzePage logic={minimalLogic({ analyzeSubMode: 'batch', batchSubmitted: false, batchMode: 'fasta', batchFastaFiles: [] })} />);
    expect(screen.queryByRole('button', { name: /clear all/i })).not.toBeInTheDocument();

    rerender(<AnalyzePage logic={minimalLogic({
      analyzeSubMode: 'batch',
      batchSubmitted: true,
      batchSamples: [{ job_id: 'j1', sample_name: 's1', status: 'succeeded' }],
      uploadProgress: { percent: 100, fileName: 'a.fasta' },
    })} />);
    expect(screen.getByLabelText('Upload progress')).toBeInTheDocument();
  });

  it('WA-050: disables Submit batch on cooldown and keeps counting down on a single interval across route unmounts', () => {
    vi.useFakeTimers();
    const setIntervalSpy = vi.spyOn(globalThis, 'setInterval');

    function RouteHost({ showAnalyze }) {
      const batch = useBatchManager({
        selectedDatabaseId: 'db1',
        addUploadedPath: () => {},
        addResultArtifactPaths: () => {},
        setSessionResults: () => {},
        setUploadProgress: () => {},
      });
      return (
        <>
          <button type="button" onClick={() => batch.setBatchRateLimitCooldown(10)}>Trigger cooldown</button>
          {showAnalyze ? (
            <AnalyzePage logic={minimalLogic({
              analyzeSubMode: 'batch',
              batchMode: 'fasta',
              batchFastaFiles: [{ rowId: 'row-1', uploadId: 'up-1', name: 'a.fasta', size: 1 }],
              ...batch,
            })} />
          ) : <div>Other route</div>}
        </>
      );
    }

    const { rerender } = render(<RouteHost showAnalyze />);
    fireEvent.click(screen.getByRole('button', { name: 'Trigger cooldown' }));
    expect(screen.getByText('Rate limit reached. Try again in 10s.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Submit batch' })).toBeDisabled();
    expect(setIntervalSpy).toHaveBeenCalledTimes(1);

    rerender(<RouteHost showAnalyze={false} />);
    act(() => vi.advanceTimersByTime(4000));
    rerender(<RouteHost showAnalyze />);
    expect(screen.getByText('Rate limit reached. Try again in 6s.')).toBeInTheDocument();
    expect(setIntervalSpy).toHaveBeenCalledTimes(1);

    act(() => vi.advanceTimersByTime(6000));
    expect(screen.queryByText(/Rate limit reached/)).not.toBeInTheDocument();
  });
});
