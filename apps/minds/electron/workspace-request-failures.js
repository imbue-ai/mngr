'use strict';

// Records the network failures of requests to workspace origins (the forward
// proxy's https://*.localhost:<port>) in electron.log.
//
// A request the browser could not complete -- its connection dropped, reset or
// refused -- has no HTTP answer, so the forward has nothing to report about it
// when it never reached the handler, and the workspace never saw it. Chromium
// does not hand these failures to a webContents' `console-message` either, so
// the console capture misses them too: only the session's
// `webRequest.onErrorOccurred` sees them. A cancelled request
// (`net::ERR_ABORTED`: a page navigating away, an image replaced) says nothing
// about the connection and is left out. Repeats of one error on one origin get
// one line per interval, so an outage cannot flood the log.
//
// Kept free of any `electron` import so it can be unit-tested under plain node.

const REPORT_INTERVAL_MS = 10_000;
const CANCELLED_ERROR = 'net::ERR_ABORTED';

/** Whether `url` is on one of the forward proxy's workspace origins. */
function isForwardOriginUrl(url, forwardPort) {
  return url.protocol === 'https:' && url.hostname.endsWith('.localhost') && url.port === String(forwardPort);
}

/**
 * A recorder for the `onErrorOccurred` details of every session it is installed on, sharing one rate limit.
 *
 * @param {{ write: (line: string) => void, now?: () => number, intervalMs?: number }} options
 * @returns {(details: { url: string, method: string, resourceType: string, error: string }, forwardPort: number | null) => void}
 *   Records a failure given the forward's current port, null until the forward has reported it.
 */
function createWorkspaceRequestFailureRecorder({ write, now = () => performance.now(), intervalMs = REPORT_INTERVAL_MS }) {
  // Per error and origin: when it was last written, and how many repeats went unwritten since.
  const lastReportByKey = new Map();
  return (details, forwardPort) => {
    if (forwardPort === null || details.error === CANCELLED_ERROR) return;
    let url;
    try {
      url = new URL(details.url);
    } catch {
      return;
    }
    if (!isForwardOriginUrl(url, forwardPort)) return;
    const key = `${details.error} ${url.host}`;
    const at = now();
    const last = lastReportByKey.get(key);
    if (last !== undefined && at - last.at < intervalMs) {
      last.suppressedCount += 1;
      return;
    }
    lastReportByKey.set(key, { at, suppressedCount: 0 });
    const suffix =
      last !== undefined && last.suppressedCount > 0 ? ` (${last.suppressedCount} more since the last report)` : '';
    // The path names the resource without its query, which can carry what the user typed.
    write(
      `[workspace-request] ${details.method} ${url.host}${url.pathname} (${details.resourceType}) failed: ${details.error}${suffix}`,
    );
  };
}

module.exports = { createWorkspaceRequestFailureRecorder, REPORT_INTERVAL_MS };
