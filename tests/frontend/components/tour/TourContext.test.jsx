import { describe, it, expect, beforeEach, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, act, renderHook } from '@testing-library/react';
import { useState } from 'react';
import { MemoryRouter, useNavigate } from 'react-router';

import { TourProvider, useTour, TOUR_VERSION, TOUR_STORAGE_KEY } from '@/components/tour/TourContext';

// Helper: render the provider and expose the hook state via a consumer.
function TourConsumer({ onState }) {
  const tour = useTour();
  const navigate = useNavigate();
  if (onState) {
    onState(tour);
  }
  return (
    <div>
      <span data-testid="is-active">{String(tour.isActive)}</span>
      <span data-testid="is-prompting">{String(tour.isPrompting)}</span>
      <span data-testid="step-index">{tour.stepIndex}</span>
      <button type="button" onClick={() => tour.startTour()}>start</button>
      <button type="button" onClick={() => tour.nextStep()}>next</button>
      <button type="button" onClick={() => tour.prevStep()}>prev</button>
      <button type="button" onClick={() => tour.dismissTour()}>dismiss</button>
      <button type="button" onClick={() => tour.declineTour()}>decline</button>
      <button type="button" onClick={() => navigate('/databases')}>go-databases</button>
      <button type="button" onClick={() => navigate('/analysis/reports')}>go-reports</button>
      <button type="button" onClick={() => navigate('/analysis')}>go-analysis</button>
    </div>
  );
}

function renderTour(steps, initialPath = '/analysis') {
  let captured;
  const utils = render(
    <MemoryRouter initialEntries={[initialPath]}>
      <TourProvider steps={steps}>
        <TourConsumer
          onState={(t) => {
            captured = t;
          }}
        />
      </TourProvider>
    </MemoryRouter>,
  );
  return { ...utils, getTour: () => captured };
}

describe('TourContext', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  const sampleSteps = [
    { id: 'a', title: 'A', body: 'aa' },
    { id: 'b', title: 'B', body: 'bb' },
    { id: 'c', title: 'C', body: 'cc' },
  ];

  describe('initial state', () => {
    it('exposes isActive=false and stepIndex=0 when the current version is dismissed', () => {
      localStorage.setItem(TOUR_STORAGE_KEY, TOUR_VERSION);
      renderTour(sampleSteps);
      expect(screen.getByTestId('is-active').textContent).toBe('false');
      expect(screen.getByTestId('step-index').textContent).toBe('0');
    });

    it('does not change consumer rendering when inactive (renders children)', () => {
      localStorage.setItem(TOUR_STORAGE_KEY, TOUR_VERSION);
      renderTour(sampleSteps);
      expect(screen.getByText('start')).toBeInTheDocument();
    });
  });

  describe('startTour', () => {
    it('sets isActive=true and resets stepIndex to 0', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('start'));
      expect(screen.getByTestId('is-active').textContent).toBe('true');
      expect(screen.getByTestId('step-index').textContent).toBe('0');
    });
  });

  describe('nextStep / prevStep', () => {
    it('advances the step index forward', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('start'));
      fireEvent.click(screen.getByText('next'));
      expect(screen.getByTestId('step-index').textContent).toBe('1');
      fireEvent.click(screen.getByText('next'));
      expect(screen.getByTestId('step-index').textContent).toBe('2');
    });

    it('clamps at the last step (does not overflow)', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('start'));
      fireEvent.click(screen.getByText('next'));
      fireEvent.click(screen.getByText('next'));
      fireEvent.click(screen.getByText('next'));
      expect(screen.getByTestId('step-index').textContent).toBe('2');
    });

    it('clamps at the first step (does not underflow)', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('start'));
      fireEvent.click(screen.getByText('prev'));
      expect(screen.getByTestId('step-index').textContent).toBe('0');
    });
  });

  describe('dismissTour', () => {
    it('sets isActive=false and writes the version token to localStorage', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('start'));
      fireEvent.click(screen.getByText('dismiss'));
      expect(screen.getByTestId('is-active').textContent).toBe('false');
      expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBe(TOUR_VERSION);
    });

    it('clamps stepIndex back to 0 after dismiss', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('start'));
      fireEvent.click(screen.getByText('next'));
      fireEvent.click(screen.getByText('dismiss'));
      expect(screen.getByTestId('step-index').textContent).toBe('0');
    });
  });

  describe('route-triggered coach card', () => {
    it('offers the coach card (isPrompting=true) on /analysis when the stored version does not match TOUR_VERSION', () => {
      localStorage.setItem(TOUR_STORAGE_KEY, 'v0');
      renderTour(sampleSteps);
      expect(screen.getByTestId('is-prompting').textContent).toBe('true');
      expect(screen.getByTestId('is-active').textContent).toBe('false');
    });

    it('does NOT offer the coach card on /analysis when the stored version matches TOUR_VERSION', () => {
      localStorage.setItem(TOUR_STORAGE_KEY, TOUR_VERSION);
      renderTour(sampleSteps);
      expect(screen.getByTestId('is-prompting').textContent).toBe('false');
      expect(screen.getByTestId('is-active').textContent).toBe('false');
    });

    it('offers the coach card when no version is stored yet (first /analysis visit)', () => {
      renderTour(sampleSteps);
      expect(screen.getByTestId('is-prompting').textContent).toBe('true');
    });

    it('accepting the coach card (startTour) activates the tour and clears the prompt', () => {
      renderTour(sampleSteps);
      expect(screen.getByTestId('is-prompting').textContent).toBe('true');
      fireEvent.click(screen.getByText('start'));
      expect(screen.getByTestId('is-active').textContent).toBe('true');
      expect(screen.getByTestId('is-prompting').textContent).toBe('false');
    });

    it('declining the coach card (declineTour) writes the token and clears the prompt', () => {
      renderTour(sampleSteps);
      fireEvent.click(screen.getByText('decline'));
      expect(screen.getByTestId('is-prompting').textContent).toBe('false');
      expect(screen.getByTestId('is-active').textContent).toBe('false');
      expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBe(TOUR_VERSION);
    });

    it('clears isPrompting when navigating away from /analysis without writing localStorage', () => {
      renderTour(sampleSteps, '/analysis');
      expect(screen.getByTestId('is-prompting').textContent).toBe('true');

      fireEvent.click(screen.getByText('go-databases'));
      expect(screen.getByTestId('is-prompting').textContent).toBe('false');
      expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBeNull();

      fireEvent.click(screen.getByText('go-analysis'));
      expect(screen.getByTestId('is-prompting').textContent).toBe('true');

      fireEvent.click(screen.getByText('go-reports'));
      expect(screen.getByTestId('is-prompting').textContent).toBe('false');
      expect(localStorage.getItem(TOUR_STORAGE_KEY)).toBeNull();
    });
  });

  describe('storage failure (fail-open)', () => {
    it('does not crash when localStorage.setItem throws and suppresses re-prompting for the session', () => {
      const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
        throw new Error('private mode');
      });
      expect(() => renderTour(sampleSteps)).not.toThrow();
      expect(screen.getByTestId('is-prompting').textContent).toBe('true');
      fireEvent.click(screen.getByText('start'));
      expect(screen.getByTestId('is-active').textContent).toBe('true');
      // dismiss must not throw even though storage write fails, and must not re-open prompt.
      expect(() => fireEvent.click(screen.getByText('dismiss'))).not.toThrow();
      expect(screen.getByTestId('is-active').textContent).toBe('false');
      expect(screen.getByTestId('is-prompting').textContent).toBe('false');
      setItemSpy.mockRestore();
    });

    it('does not crash when localStorage.getItem throws', () => {
      const getItemSpy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
        throw new Error('storage disabled');
      });
      expect(() => renderTour(sampleSteps)).not.toThrow();
      getItemSpy.mockRestore();
    });
  });

  describe('before hook ownership', () => {
    // The provider intentionally does NOT fire `before` hooks — TourOverlay owns that so
    // the real, navigation-bound steps (passed as a prop to the overlay) run exactly once.
    it('does not fire a step before hook (the overlay owns before-hook firing)', () => {
      const beforeA = vi.fn();
      const steps = [
        { id: 'a', title: 'A', body: 'aa', before: beforeA },
        { id: 'b', title: 'B', body: 'bb' },
      ];
      renderTour(steps);
      fireEvent.click(screen.getByText('start'));
      expect(beforeA).not.toHaveBeenCalled();
    });
  });

  describe('useTour outside provider', () => {
    it('throws a descriptive error when used without a TourProvider', () => {
      // Capture the error boundary manually.
      let caught = null;
      function Bad() {
        try {
          useTour();
        } catch (e) {
          caught = e;
        }
        return null;
      }
      render(<Bad />);
      expect(caught).not.toBeNull();
      expect(caught.message).toMatch(/TourProvider/i);
    });
  });
});
