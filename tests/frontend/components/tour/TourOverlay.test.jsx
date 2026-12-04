import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { useState } from 'react';
import { act, render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router';

import { TourProvider, useTour, TOUR_VERSION, TOUR_STORAGE_KEY } from '@/components/tour/TourContext';
import { TourOverlay } from '@/components/tour/TourOverlay';

const stepsWithTargets = [
  { id: 'a', targetSelector: '#target-a', title: 'Step A', body: 'Body A' },
  { id: 'b', targetSelector: '#target-b', title: 'Step B', body: 'Body B' },
];

function AppWithTarget({ steps = stepsWithTargets, children = null }) {
  return (
    <MemoryRouter initialEntries={['/analysis']}>
      <TourProvider steps={steps}>
        <div data-testid="target-a" id="target-a">Target A</div>
        <div data-testid="target-b" id="target-b">Target B</div>
        {children}
        <TourOverlay />
      </TourProvider>
    </MemoryRouter>
  );
}

function renderAndAcceptTour(steps = stepsWithTargets) {
  const utils = render(<AppWithTarget steps={steps} />);
  fireEvent.click(screen.getByRole('button', { name: /start tour/i }));
  return utils;
}

function mockRafQueue() {
  const queue = [];
  vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => {
    queue.push(cb);
    return queue.length;
  });
  vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {});
  return {
    queue,
    flush: () => act(() => {
      while (queue.length > 0) queue.shift()(0);
    }),
  };
}

describe('TourOverlay', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('shows coach card on first visit, declines on Escape, and renders nothing once dismissed', () => {
    const first = render(<AppWithTarget />);
    expect(first.container.querySelector('.tour-coach-card')).not.toBeNull();
    expect(first.container.querySelector('.tour-tooltip')).toBeNull();
    expect(screen.getByRole('button', { name: /start tour/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /no thanks/i })).toBeInTheDocument();

    const dialog = screen.getByRole('dialog', { name: 'Take a quick tour?' });
    const heading = screen.getByRole('heading', { level: 3, name: 'Take a quick tour?' });
    expect(dialog.getAttribute('aria-labelledby')).toBe(heading.id);
    expect(heading.id).not.toBe('tour-prompt');

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(first.container.querySelector('.tour-coach-card')).toBeNull();
    expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBe(TOUR_VERSION);
    first.unmount();

    const second = render(<AppWithTarget />);
    expect(second.container.querySelector('.tour-overlay')).toBeNull();
    expect(second.container.querySelector('.tour-coach-card')).toBeNull();
  });

  it('navigates steps via buttons and arrow keys, sets ARIA linkage, and dismisses via Skip/Escape/Finish', () => {
    const first = renderAndAcceptTour();
    expect(screen.getByText('Step A')).toBeInTheDocument();
    expect(screen.getByText('Body A')).toBeInTheDocument();
    expect(screen.getByText(/1\s*\/\s*2/)).toBeInTheDocument();

    const dialog = screen.getByRole('dialog', { name: 'Step A' });
    const heading = screen.getByRole('heading', { level: 3, name: 'Step A' });
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(dialog.getAttribute('aria-labelledby')).toBe(heading.id);
    expect(heading.id).not.toBe('tour-tooltip');

    const spotlight = first.container.querySelector('.tour-spotlight');
    expect(spotlight.getAttribute('aria-describedby')).toBe('tour-tooltip');
    expect(first.container.querySelector('#tour-tooltip')).not.toBeNull();

    // Next / Prev buttons and ArrowRight / ArrowLeft keys.
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    expect(screen.getByText('Step B')).toBeInTheDocument();
    expect(screen.getByText(/2\s*\/\s*2/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /prev|back/i }));
    expect(screen.getByText('Step A')).toBeInTheDocument();
    fireEvent.keyDown(document, { key: 'ArrowRight' });
    expect(screen.getByText('Step B')).toBeInTheDocument();
    fireEvent.keyDown(document, { key: 'ArrowLeft' });
    expect(screen.getByText('Step A')).toBeInTheDocument();

    // Finish on last step persists version token.
    fireEvent.click(screen.getByRole('button', { name: /next/i }));
    fireEvent.click(screen.getByRole('button', { name: /finish|done|complete/i }));
    expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBe(TOUR_VERSION);
    first.unmount();

    // Skip and Escape both dismiss and persist.
    for (const action of [
      () => fireEvent.click(screen.getByRole('button', { name: /skip/i })),
      () => fireEvent.keyDown(document, { key: 'Escape' }),
    ]) {
      localStorage.clear();
      const run = renderAndAcceptTour();
      action();
      expect(run.container.querySelector('.tour-overlay')).toBeNull();
      expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBe(TOUR_VERSION);
      run.unmount();
    }
  });

  it('handles missing target, padded non-zero spotlight without focus theft, and 0x0 zero-area fallback', () => {
    // Missing target does not crash.
    const missing = renderAndAcceptTour([{ id: 'missing', targetSelector: '#nope', title: 'X', body: 'Y' }]);
    expect(screen.getByText('X')).toBeInTheDocument();
    missing.unmount();

    // Non-zero rect produces padded spotlight and preserves focus on unchanged geometry.
    localStorage.clear();
    const raf = mockRafQueue();
    const getRectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
      return this.id === 'target-a'
        ? { top: 40, left: 60, width: 120, height: 30, right: 180, bottom: 70 }
        : { top: 0, left: 0, width: 0, height: 0, right: 0, bottom: 0 };
    });
    const padded = renderAndAcceptTour();
    raf.flush();
    const spotlight = padded.container.querySelector('.tour-spotlight');
    expect([spotlight.style.left, spotlight.style.top, spotlight.style.width, spotlight.style.height]).toEqual([
      '52px', '32px', '136px', '46px',
    ]);

    const nextBtn = screen.getByRole('button', { name: /next/i });
    nextBtn.focus();
    const callsAfterInit = getRectSpy.mock.calls.length;
    act(() => {
      window.dispatchEvent(new Event('resize'));
      window.dispatchEvent(new Event('scroll'));
    });
    raf.flush();
    expect(document.activeElement).toBe(nextBtn);
    expect(getRectSpy.mock.calls.length - callsAfterInit).toBeLessThanOrEqual(2);
    padded.unmount();
    vi.restoreAllMocks();

    // Zero-area rect falls back to centered 0x0 spotlight.
    localStorage.clear();
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({
      top: 0, left: 0, width: 0, height: 0, right: 0, bottom: 0,
    });
    const zero = renderAndAcceptTour();
    const zeroSpot = zero.container.querySelector('.tour-spotlight');
    expect([zeroSpot.style.left, zeroSpot.style.top, zeroSpot.style.width, zeroSpot.style.height]).toEqual([
      '50%', '50%', '0px', '0px',
    ]);
  });

  it('WA-053: traps Tab/Shift+Tab, ignores modified keys & empty steps, and does not steal focus on initial coach rAF', () => {
    const stepsWithLink = [
      { id: 'a', targetSelector: '#target-a', title: 'Step A', body: 'Body A', link: { href: 'https://example.org/docs', label: 'Read docs' } },
      stepsWithTargets[1],
    ];
    const { container, unmount } = render(<AppWithTarget steps={stepsWithLink} />);

    // Coach card ignores modified Escape.
    for (const mod of ['altKey', 'ctrlKey', 'metaKey', 'shiftKey']) {
      const ev = new KeyboardEvent('keydown', { key: 'Escape', [mod]: true, bubbles: true, cancelable: true });
      document.dispatchEvent(ev);
      expect(ev.defaultPrevented).toBe(false);
      expect(container.querySelector('.tour-coach-card')).not.toBeNull();
    }

    fireEvent.click(screen.getByRole('button', { name: /start tour/i }));
    const docsLink = screen.getByRole('link', { name: 'Read docs' });
    const skipBtn = screen.getByRole('button', { name: /skip/i });
    const nextBtn = screen.getByRole('button', { name: /next/i });
    expect(screen.getByRole('button', { name: /back/i })).toBeDisabled();

    // Pull escaped body focus back, wrap Shift+Tab & Tab, pass through middle Tab and modified keys.
    document.body.focus();
    const bodyTab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.dispatchEvent(bodyTab);
    expect(bodyTab.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(docsLink);

    const shiftTab = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true });
    document.dispatchEvent(shiftTab);
    expect(shiftTab.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(nextBtn);

    const forwardTab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.dispatchEvent(forwardTab);
    expect(forwardTab.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(docsLink);

    skipBtn.focus();
    const middleTab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.dispatchEvent(middleTab);
    expect(middleTab.defaultPrevented).toBe(false);

    for (const mod of ['altKey', 'ctrlKey', 'metaKey', 'shiftKey']) {
      for (const key of ['ArrowRight', 'ArrowLeft', 'Escape']) {
        const ev = new KeyboardEvent('keydown', { key, [mod]: true, bubbles: true, cancelable: true });
        document.dispatchEvent(ev);
        expect(ev.defaultPrevented).toBe(false);
        expect(screen.getByText('Step A')).toBeInTheDocument();
      }
      if (mod !== 'shiftKey') {
        nextBtn.focus();
        const modTab = new KeyboardEvent('keydown', { key: 'Tab', [mod]: true, bubbles: true, cancelable: true });
        document.dispatchEvent(modTab);
        expect(modTab.defaultPrevented).toBe(false);
      }
    }
    unmount();

    // Empty steps do not intercept ArrowLeft/ArrowRight.
    localStorage.setItem(TOUR_STORAGE_KEY, TOUR_VERSION);
    function EmptyHarness() {
      const tour = useTour();
      return <><button type="button" onClick={tour.startTour}>Start empty</button><TourOverlay /></>;
    }
    const empty = render(<MemoryRouter initialEntries={['/analysis']}><TourProvider steps={[]}><EmptyHarness /></TourProvider></MemoryRouter>);
    fireEvent.click(screen.getByRole('button', { name: 'Start empty' }));
    expect(empty.container.querySelector('.tour-overlay')).toBeNull();
    for (const key of ['ArrowRight', 'ArrowLeft']) {
      const ev = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
      document.dispatchEvent(ev);
      expect(ev.defaultPrevented).toBe(false);
    }
    empty.unmount();

    // Coach-card rAF does not steal focus if user already focused a page control.
    localStorage.clear();
    const raf = mockRafQueue();
    render(<AppWithTarget><button type="button">Page control</button></AppWithTarget>);
    const pageControl = screen.getByRole('button', { name: 'Page control' });
    pageControl.focus();
    raf.flush();
    expect(document.activeElement).toBe(pageControl);
  });

  it('WA-053: restores focus to trigger or pre-prompt element and falls back to #main-content or no-ops when detached', () => {
    function Harness({ withMain = false, detachOnStart = false, delayedOverlay = false }) {
      const tour = useTour();
      const [mounted, setMounted] = useState(true);
      const [showOverlay, setShowOverlay] = useState(!delayedOverlay);
      const content = (
        <>
          {mounted ? (
            <button
              type="button"
              onClick={() => {
                if (delayedOverlay) {
                  setShowOverlay(true);
                } else {
                  if (detachOnStart) setMounted(false);
                  tour.startTour();
                }
              }}
            >
              Launch
            </button>
          ) : null}
          {showOverlay ? <TourOverlay /> : null}
        </>
      );
      return withMain ? <main id="main-content" tabIndex={-1}>{content}</main> : <div>{content}</div>;
    }

    const mount = (props) => render(
      <MemoryRouter initialEntries={['/analysis']}><TourProvider steps={stepsWithTargets}><Harness {...props} /></TourProvider></MemoryRouter>,
    );

    // 1. Direct startTour -> Skip restores trigger focus.
    localStorage.setItem(TOUR_STORAGE_KEY, TOUR_VERSION);
    const direct = mount({});
    const launchBtn = screen.getByRole('button', { name: 'Launch' });
    launchBtn.focus();
    fireEvent.click(launchBtn);
    fireEvent.click(screen.getByRole('button', { name: /skip/i }));
    expect(document.activeElement).toBe(launchBtn);
    direct.unmount();

    // 2. Prompt -> Start tour -> Skip AND Prompt -> No thanks both restore pre-prompt trigger.
    for (const action of [
      () => {
        fireEvent.click(screen.getByRole('button', { name: /start tour/i }));
        fireEvent.click(screen.getByRole('button', { name: /skip/i }));
      },
      () => {
        const noBtn = screen.getByRole('button', { name: /no thanks/i });
        noBtn.focus();
        fireEvent.click(noBtn);
      },
    ]) {
      localStorage.clear();
      const prompted = mount({ delayedOverlay: true });
      const trigger = screen.getByRole('button', { name: 'Launch' });
      trigger.focus();
      fireEvent.click(trigger);
      action();
      expect(document.activeElement).toBe(trigger);
      prompted.unmount();
    }

    // 3. Detached trigger with #main-content restores #main-content; without #main-content no-ops cleanly.
    localStorage.setItem(TOUR_STORAGE_KEY, TOUR_VERSION);
    const withMain = mount({ withMain: true, detachOnStart: true });
    const detachTrigger = screen.getByRole('button', { name: 'Launch' });
    detachTrigger.focus();
    fireEvent.click(detachTrigger);
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(document.activeElement).toBe(document.getElementById('main-content'));
    withMain.unmount();

    const noMain = mount({ withMain: false, detachOnStart: true });
    const goBtn = screen.getByRole('button', { name: 'Launch' });
    goBtn.focus();
    fireEvent.click(goBtn);
    expect(() => fireEvent.keyDown(document, { key: 'Escape' })).not.toThrow();
  });
});
