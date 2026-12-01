import { vi } from 'vitest';

/**
 * Controllable XMLHttpRequest double for upload lifecycle tests.
 * Supports both progress/success/abort/network triggers and queued XHR flows.
 */
export class MockXHR {
  constructor({ ignoreAbort = false } = {}) {
    this.open = vi.fn();
    this.send = vi.fn();
    this.setRequestHeader = vi.fn();
    this.getResponseHeader = vi.fn(() => null);
    this.upload = { onprogress: null };
    this.onload = null;
    this.onerror = null;
    this.onabort = null;
    this.readyState = 4;
    this.status = 200;
    this.responseText = '';
    this.abortedCount = 0;
    this._ignoreAbort = ignoreAbort;
  }

  abort() {
    this.abortedCount += 1;
    if (!this._ignoreAbort && this.onabort) {
      this.onabort({});
    }
  }

  triggerProgress(loaded, total) {
    this.upload.onprogress?.({ lengthComputable: true, loaded, total });
  }

  triggerSuccess(response) {
    this.status = 200;
    this.responseText = JSON.stringify(response);
    this.onload?.({});
  }

  complete(uploadId) {
    this.triggerSuccess({ upload_id: uploadId });
  }

  failStatus(status = 500, detail = 'Upload failed') {
    this.status = status;
    this.responseText = JSON.stringify({ detail });
    this.onload?.({});
  }

  failNetwork() {
    this.onerror?.({});
  }
}

export function createControllableXhr(options) {
  return new MockXHR(options);
}

/**
 * Stub global XMLHttpRequest with a plain class (safe across vi.clearAllMocks in Vitest 5).
 * Returns ``{ instances, latest }`` where ``instances`` records every created MockXHR.
 */
export function installMockXhr() {
  const instances = [];
  vi.stubGlobal('XMLHttpRequest', class {
    constructor() {
      const xhr = new MockXHR();
      instances.push(xhr);
      return xhr;
    }
  });
  return {
    instances,
    latest: () => instances[instances.length - 1] ?? null,
  };
}

/**
 * Stub global XMLHttpRequest to pop pre-built MockXHR instances from ``queue``.
 */
export function installXhrQueue(queue) {
  vi.stubGlobal('XMLHttpRequest', class {
    constructor() {
      return queue.shift() || new MockXHR();
    }
  });
}
