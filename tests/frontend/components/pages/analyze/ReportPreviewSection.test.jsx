import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';

import { ReportPreviewSection, isAllowedReportAssetSrc } from '@/components/pages/analyze/ReportPreviewSection';
import { ThemeContext } from '@/hooks/useTheme';

const buildReportUrl = (id) => `/api/report?artifact_id=${id}`;
const PUBCHEM_PNG = 'https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/1/PNG';
const PLOT_MSG = { type: 'respro:open-plot', src: 'blob:plot', alt: 'Plot' };
const STRUCT_MSG = { type: 'respro:open-structure', src: PUBCHEM_PNG, title: 'Acyclovir' };
const SEQ_MSG = { type: 'respro:open-sequence', title: 'UL23', ntSequence: 'ACGT', aaSequence: 'MV' };

function previewElement(props = {}, theme = 'light', withMain = false) {
  const section = <ReportPreviewSection showFrame inlineReportPath="rep-1" buildReportUrl={buildReportUrl} {...props} />;
  return (
    <ThemeContext.Provider value={theme}>
      {withMain ? (
        <main id="main-content" tabIndex={-1}>
          <button type="button">Parent action</button>
          {section}
        </main>
      ) : section}
    </ThemeContext.Provider>
  );
}

function dispatchMessage({ data, origin = 'null', source }) {
  act(() => {
    window.dispatchEvent(new MessageEvent('message', { data, origin, source }));
  });
}

function dispatchKey(key, init = {}, target = window) {
  const ev = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...init });
  act(() => {
    target.dispatchEvent(ev);
  });
  return ev;
}

describe('ReportPreviewSection security boundaries', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('sandboxes iframe without allow-same-origin, posts theme on load, and requires matching source + opaque origin', () => {
    render(previewElement({}, 'dark'));
    const frame = document.querySelector('iframe.workspace-frame');
    expect(frame.getAttribute('sandbox').split(/\s+/)).toEqual([
      'allow-scripts', 'allow-popups', 'allow-popups-to-escape-sandbox', 'allow-downloads',
    ]);

    const postMessage = vi.spyOn(frame.contentWindow, 'postMessage').mockImplementation(() => {});
    fireEvent.load(frame);
    expect(postMessage).toHaveBeenCalledWith({ type: 'respro:report-theme', theme: 'dark' }, '*');

    // Reject foreign source, missing source, and foreign origin; accept frame.contentWindow + origin='null'.
    for (const [origin, source] of [['null', window], ['null', null], ['https://evil.example', frame.contentWindow]]) {
      dispatchMessage({ data: PLOT_MSG, origin, source });
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    }
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    expect(screen.getByRole('dialog', { name: /resistance plot/i }).querySelector('img')).toHaveAttribute('src', 'blob:plot');
  });

  it('enforces asset src allowlist (rejecting dangerous schemes, foreign blobs, and HTTP userinfo)', () => {
    render(previewElement());
    const frame = document.querySelector('iframe.workspace-frame');

    for (const src of [
      'javascript:alert(1)', 'vbscript:msgbox(1)', 'data:text/html,<script>alert(1)</script>',
      'data:image/svg+xml,<svg onload=alert(1)>', 'file:///etc/passwd',
      '//evil.example/plot.png', 'https://evil.example/plot.png', '/api/jobs/123',
    ]) {
      dispatchMessage({ data: { type: 'respro:open-plot', src, alt: 'Bad' }, source: frame.contentWindow });
      dispatchMessage({ data: { type: 'respro:open-structure', src, title: 'Bad' }, source: frame.contentWindow });
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    }

    // PubChem allowed only for structures, not plots; base64 SVG allowed for plots.
    dispatchMessage({ data: { type: 'respro:open-plot', src: PUBCHEM_PNG, alt: 'Wrong' }, source: frame.contentWindow });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    dispatchMessage({ data: STRUCT_MSG, source: frame.contentWindow });
    expect(screen.getByRole('dialog', { name: /chemical structure of acyclovir/i }).querySelector('img')).toHaveAttribute('src', PUBCHEM_PNG);

    const dataSvg = 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=';
    dispatchMessage({ data: { type: 'respro:open-plot', src: dataSvg, alt: 'SVG' }, source: frame.contentWindow });
    expect(screen.getByRole('dialog', { name: /resistance plot/i }).querySelector('img')).toHaveAttribute('src', dataSvg);

    // Direct allowlist unit checks: safe blobs/artifacts vs foreign blobs & userinfo.
    const opts = { reportOrigin: 'http://127.0.0.1:8000' };
    for (const [src, o] of [
      ['/api/artifact?artifact_id=a1', undefined],
      ['http://127.0.0.1:8000/api/artifact?artifact_id=a1', opts],
      ['blob:null/550e8400-e29b-41d4-a716-446655440000', undefined],
      [`blob:${window.location.origin}/550e8400-e29b-41d4-a716-446655440000`, undefined],
      ['blob:http://127.0.0.1:8000/550e8400-e29b-41d4-a716-446655440000', opts],
      ['blob:plot', undefined],
    ]) {
      expect(isAllowedReportAssetSrc(src, o)).toBe(true);
    }
    for (const [src, o] of [
      ['blob:https://evil.example/abc', undefined],
      ['blob:http://evil.example/abc', undefined],
      [`blob:${window.location.origin.replace('://', '://user:pass@')}/abc`, undefined],
      ['blob:http://user:pass@127.0.0.1:8000/abc', opts],
      ['blob:javascript:alert(1)', undefined],
      ['blob:data:text/html,foo', undefined],
      ['blob:vbscript:msgbox(1)', undefined],
      ['blob://evil.example/abc', undefined],
      ['blob:null//evil.example/abc', undefined],
      ['https://user:pass@pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/1/PNG', { allowPubchem: true }],
      [`${window.location.origin.replace('://', '://user:pass@')}/api/artifact?id=1`, undefined],
      ['http://user:pass@127.0.0.1:8000/api/artifact?id=1', opts],
    ]) {
      expect(isAllowedReportAssetSrc(src, o)).toBe(false);
    }
  });

  it('validates/clamps report heights and guards non-string postMessage fields with safe fallbacks', () => {
    render(previewElement());
    const frame = document.querySelector('iframe.workspace-frame');

    for (const bad of [NaN, Infinity, -Infinity, 0, -50, '500', null]) {
      dispatchMessage({ data: { type: 'respro:report-height', height: bad }, source: frame.contentWindow });
      expect(frame.style.height).toBe('');
    }
    dispatchMessage({ data: { type: 'respro:report-height', height: 1500 }, source: frame.contentWindow });
    expect(frame.style.height).toBe('1502px');
    dispatchMessage({ data: { type: 'respro:report-height', height: 420.2 }, source: frame.contentWindow });
    expect(frame.style.height).toBe('423px');
    dispatchMessage({ data: { type: 'respro:report-height', height: 1e9 }, source: frame.contentWindow });
    expect(frame.style.height).toBe('100000px');

    dispatchMessage({ data: { type: 'respro:open-plot', src: '/api/artifact?id=1', alt: { bad: 1 } }, source: frame.contentWindow });
    expect(screen.getByRole('dialog', { name: /resistance plot/i }).querySelector('img')).toHaveAttribute('alt', 'Resistance plot');

    dispatchMessage({ data: { type: 'respro:open-structure', src: PUBCHEM_PNG, title: ['bad'] }, source: frame.contentWindow });
    expect(screen.getByRole('dialog', { name: /chemical structure of drug structure/i }).querySelector('.report-preview-structure-title'))
      .toHaveTextContent('Drug structure');

    dispatchMessage({
      data: { type: 'respro:open-sequence', title: { bad: 1 }, ntSequence: { bad: 2 }, aaSequence: ['M', 'A'] },
      source: frame.contentWindow,
    });
    const seqDialog = screen.getByRole('dialog', { name: /feature sequence/i });
    expect(seqDialog.querySelector('.report-preview-sequence-title')).toHaveTextContent('Feature sequence');
    expect(seqDialog.querySelector('.report-preview-sequence-block')).toHaveTextContent('');
    expect(seqDialog.querySelector('.seq-toggle-btn:first-child')).toBeDisabled();
    expect(seqDialog.querySelector('.seq-toggle-btn:last-child')).toBeDisabled();
  });

  it('clears modals, sequenceView, and frame height when inlineReportPath changes or showFrame toggles off', () => {
    const { rerender } = render(previewElement({ inlineReportPath: 'rep-1', showFrame: true }));
    const frame = document.querySelector('iframe.workspace-frame');

    dispatchMessage({ data: { type: 'respro:report-height', height: 500 }, source: frame.contentWindow });
    expect(frame.style.height).toBe('502px');
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    dispatchMessage({ data: STRUCT_MSG, source: frame.contentWindow });
    dispatchMessage({ data: SEQ_MSG, source: frame.contentWindow });
    fireEvent.click(screen.getByRole('dialog', { name: /feature sequence/i }).querySelector('.seq-toggle-btn:last-child'));
    expect(screen.getByRole('dialog').querySelector('.report-preview-sequence-block')).toHaveTextContent('MV');

    // Switching inlineReportPath resets dialog, height, and sequenceView back to DNA.
    rerender(previewElement({ inlineReportPath: 'rep-2', showFrame: true }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(document.querySelector('iframe.workspace-frame').style.height).toBe('');

    const nextFrame = document.querySelector('iframe.workspace-frame');
    dispatchMessage({ data: { type: 'respro:open-sequence', title: 'Gene 2', ntSequence: 'GGGG', aaSequence: 'GG' }, source: nextFrame.contentWindow });
    expect(screen.getByRole('dialog', { name: /feature sequence/i }).querySelector('.report-preview-sequence-block')).toHaveTextContent('GGGG');

    // Toggling showFrame off & back on clears modals and frame height.
    dispatchMessage({ data: { type: 'respro:report-height', height: 600 }, source: nextFrame.contentWindow });
    rerender(previewElement({ inlineReportPath: 'rep-2', showFrame: false }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    rerender(previewElement({ inlineReportPath: 'rep-2', showFrame: true }));
    expect(document.querySelector('iframe.workspace-frame').style.height).toBe('');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});

describe('ReportPreviewSection accessibility (WA-053)', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('synchronously focuses close button on open and traps Tab/Shift+Tab in single- and multi-control modals', () => {
    render(previewElement({}, 'light', true));
    const frame = document.querySelector('iframe.workspace-frame');

    for (const [msg, closeName] of [
      [PLOT_MSG, 'Close resistance plot'],
      [STRUCT_MSG, 'Close chemical structure'],
      [SEQ_MSG, 'Close feature sequence'],
    ]) {
      dispatchMessage({ data: msg, source: frame.contentWindow });
      const closeBtn = screen.getByRole('button', { name: closeName });
      expect(document.activeElement).toBe(closeBtn);
      fireEvent.click(closeBtn);
    }

    // Single-control modal (plot): Tab, Shift+Tab, and escaped document.body focus all stay on close button.
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    const plotClose = screen.getByRole('button', { name: 'Close resistance plot' });
    expect(dispatchKey('Tab').defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(plotClose);
    expect(dispatchKey('Tab', { shiftKey: true }).defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(plotClose);
    plotClose.blur();
    expect(dispatchKey('Tab').defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(plotClose);
    fireEvent.click(plotClose);

    // Multi-control modal (sequence): boundary wraps, middle Tab passes through, modified/composing ignored, disabled skipped.
    dispatchMessage({ data: SEQ_MSG, source: frame.contentWindow });
    const seqClose = screen.getByRole('button', { name: 'Close feature sequence' });
    const dnaBtn = screen.getByRole('button', { name: 'DNA' });
    const proteinBtn = screen.getByRole('button', { name: 'Protein' });

    expect(dispatchKey('Tab', { shiftKey: true }).defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(proteinBtn);
    expect(dispatchKey('Tab').defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(seqClose);

    dnaBtn.focus();
    expect(dispatchKey('Tab').defaultPrevented).toBe(false);
    proteinBtn.focus();
    expect(dispatchKey('Tab', { ctrlKey: true }).defaultPrevented).toBe(false);
    expect(dispatchKey('Tab', { isComposing: true }).defaultPrevented).toBe(false);
    fireEvent.click(seqClose);

    // Disabled Protein button is skipped when wrapping.
    dispatchMessage({ data: { ...SEQ_MSG, aaSequence: '' }, source: frame.contentWindow });
    expect(screen.getByRole('button', { name: 'Protein' })).toBeDisabled();
    dispatchKey('Tab', { shiftKey: true });
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'DNA' }));
    dispatchKey('Tab');
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close feature sequence' }));
  });

  it('closes on unmodified Escape only and restores focus to parent trigger or #main-content fallback', () => {
    const { rerender } = render(previewElement({}, 'light', true));
    const frame = document.querySelector('iframe.workspace-frame');
    const parentBtn = screen.getByRole('button', { name: 'Parent action' });
    const mainEl = document.getElementById('main-content');

    // Escape ignores modifiers, composing, and already-prevented events; unmodified document Escape closes.
    parentBtn.focus();
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    for (const mod of [{ shiftKey: true }, { ctrlKey: true }, { altKey: true }, { metaKey: true }, { isComposing: true }]) {
      expect(dispatchKey('Escape', mod).defaultPrevented).toBe(false);
      expect(screen.getByRole('dialog')).toBeInTheDocument();
    }
    const prevEsc = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    prevEsc.preventDefault();
    act(() => window.dispatchEvent(prevEsc));
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    expect(dispatchKey('Escape', {}, document).defaultPrevented).toBe(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(parentBtn);

    // Backdrop click & switching active modal restore focus to parentBtn.
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    fireEvent.click(document.querySelector('.report-preview-plot-backdrop'));
    expect(document.activeElement).toBe(parentBtn);

    dispatchMessage({ data: STRUCT_MSG, source: frame.contentWindow });
    dispatchMessage({ data: SEQ_MSG, source: frame.contentWindow });
    fireEvent.click(screen.getByRole('button', { name: 'Close feature sequence' }));
    expect(document.activeElement).toBe(parentBtn);

    // Trigger is iframe -> falls back to #main-content with preventScroll: true.
    const mainFocusSpy = vi.spyOn(mainEl, 'focus');
    frame.focus();
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    dispatchKey('Escape');
    expect(document.activeElement).toBe(mainEl);
    expect(mainFocusSpy).toHaveBeenCalledWith({ preventScroll: true });
    mainFocusSpy.mockRestore();

    // Detached trigger + inlineReportPath reset falls back to #main-content.
    const tempTrigger = document.createElement('button');
    tempTrigger.type = 'button';
    mainEl.appendChild(tempTrigger);
    tempTrigger.focus();
    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    tempTrigger.remove();
    rerender(previewElement({ inlineReportPath: 'rep-2' }, 'light', true));
    expect(document.activeElement).toBe(mainEl);
  });

  it('exposes role="group" + aria-pressed on Sequence view toggle and handles missing #main-content / unmount cleanly', () => {
    const { unmount } = render(previewElement());
    const frame = document.querySelector('iframe.workspace-frame');
    dispatchMessage({ data: SEQ_MSG, source: frame.contentWindow });

    const group = screen.getByRole('group', { name: 'Sequence view' });
    const dnaBtn = within(group).getByRole('button', { name: 'DNA' });
    const proteinBtn = within(group).getByRole('button', { name: 'Protein' });
    expect(dnaBtn).toHaveAttribute('aria-pressed', 'true');
    expect(proteinBtn).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(proteinBtn);
    expect(dnaBtn).toHaveAttribute('aria-pressed', 'false');
    expect(proteinBtn).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(screen.getByRole('button', { name: 'Close feature sequence' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    dispatchMessage({ data: PLOT_MSG, source: frame.contentWindow });
    expect(() => unmount()).not.toThrow();
  });
});
