import { vi } from 'vitest';

export function makeDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

export function makeAbortError(message = 'The operation was aborted.') {
  const err = new Error(message);
  err.name = 'AbortError';
  return err;
}

export function jsonResponse(body, { ok = true, status = 200, headers = {} } = {}) {
  return {
    ok,
    status,
    headers: new Headers(headers),
    json: async () => body,
  };
}

export function abortablePendingPromise(signal) {
  return new Promise((_, reject) => {
    signal?.addEventListener('abort', () => reject(makeAbortError('aborted')), { once: true });
  });
}

export function flushMacrotask() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

/**
 * Intercept blob downloads via URL.createObjectURL + anchor.click().
 * Returns ``{ blobs, restore }`` where ``blobs`` collects every created Blob.
 */
export function mockBlobDownload() {
  const blobs = [];
  const originalCreate = URL.createObjectURL;
  const originalRevoke = URL.revokeObjectURL;
  const anchorClickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  URL.createObjectURL = vi.fn((blob) => {
    blobs.push(blob);
    return 'blob:mock';
  });
  URL.revokeObjectURL = vi.fn();
  return {
    blobs,
    restore() {
      anchorClickSpy.mockRestore();
      URL.createObjectURL = originalCreate;
      URL.revokeObjectURL = originalRevoke;
    },
  };
}
