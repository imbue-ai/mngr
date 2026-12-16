'use strict';

// Client permissions (specs/workspace-microphone-permission/spec.md): whether
// a workspace's pages may use a capability of this computer, the microphone
// first, decided per workspace by this install. The backend holds the
// decisions; this module owns everything the gate in main.js decides without
// Electron: which permission requests are client permissions, whose request
// one is, the short-lived cache in front of the backend, the session grants,
// the prompt and its coalescing, and the toast shown when a stored denial
// refuses a page. A workspace someone else shared with the user is asked about
// every time and nothing is stored for it (section 5.4). Kept free of any
// `electron` import so it can be unit-tested under plain node; main.js
// supplies the backend call, the mount lookup, the shared workspaces and the
// sends.

const { isHostUnderSharedDomain } = require('./account-partitions');
const { isAliasOfMount, workspaceIdOfUrl } = require('./link-routing');

// Permission names are the W3C Permissions Policy feature names (D2);
// Electron's own (`media` with media types) are mapped to them here and
// appear nowhere else.
const CLIENT_PERMISSIONS = Object.freeze({ MICROPHONE: 'microphone' });

const DECISIONS = Object.freeze({ GRANTED: 'granted', DENIED: 'denied', ASK: 'ask' });
const DECISION_VALUES = Object.freeze(Object.values(DECISIONS));

// Where a stored decision came from: this workspace's own entry, or the Imbue
// default. A denial from either is one the user can change in the Permissions
// tab, which is what the toast tells them.
const STORED_SOURCES = Object.freeze(['workspace', 'default']);

/**
 * The client permission an Electron permission request or check is for, or
 * null for one that is none (which keeps its current treatment). A `media`
 * request names its devices in `details.mediaTypes`; a `media` check names
 * the one device in `details.mediaType`. Only an audio input maps to
 * anything in phase 1 (D13): a video-only request is not a client permission.
 *
 * @param {string} permission  Electron's permission name.
 * @param {object|null|undefined} details  The request's or check's details.
 * @returns {string|null}
 */
function clientPermissionNameOf(permission, details) {
  if (permission !== 'media' || details === null || typeof details !== 'object') return null;
  const isAudio =
    (Array.isArray(details.mediaTypes) && details.mediaTypes.includes('audio')) || details.mediaType === 'audio';
  return isAudio ? CLIENT_PERMISSIONS.MICROPHONE : null;
}

/**
 * The workspace a requesting frame's URL names (`[<app>.]agent-<hex>.localhost`,
 * or the legacy `host-<hex>` form), lowercased, or null for any other URL:
 * the chrome's own page, a popup on some other origin, the loading document.
 *
 * @param {string|null|undefined} url
 * @returns {string|null}
 */
function workspaceIdOfRequestingUrl(url) {
  return workspaceIdOfUrl(url);
}

/**
 * The shared workspaces whose share domain a requesting frame's URL is on (the
 * domain itself or a label under it). A host can be under two: a listed share
 * and a link pasted into one of its apps. A share's gateway serves its frames
 * over TLS, so only an https URL can be one: a pasted link may name any host,
 * `localhost` included, and the chrome's own page, on plain http, must still
 * never pass for a share.
 *
 * @param {string|null|undefined} url
 * @param {Iterable<{workspaceId: string, domain: string, name: string}>} sharedWorkspaces
 * @returns {{workspaceId: string, domain: string, name: string}[]}
 */
function sharedWorkspacesOfUrl(url, sharedWorkspaces) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return [];
  }
  if (parsed.protocol !== 'https:') return [];
  return [...sharedWorkspaces].filter((shared) => isHostUnderSharedDomain(parsed.hostname, [shared.domain]));
}

/**
 * Whether a request is the mounted workspace's: the id its frame's URL names
 * is one the mounted workspace goes by (D8). False with no mount at all.
 *
 * @param {string|null} requestingWorkspaceId  As workspaceIdOfRequestingUrl spells it.
 * @param {{workspaceId: string, workspaceIds: string[]} | null} mount  The window's mount (link-routing.js).
 * @returns {boolean}
 */
function isRequestOfMountedWorkspace(requestingWorkspaceId, mount) {
  return isAliasOfMount(requestingWorkspaceId, mount);
}

/** The key the cache, the session grants and the prompts share. */
function decisionKey(workspaceId, permission) {
  return `${workspaceId}\n${permission}`;
}

// A shared workspace's session grants and prompts are its own: a share's id
// is its owner's workspace id, which an account signed in here may own.
function sharedDecisionKey(workspaceId, permission) {
  return `shared\n${decisionKey(workspaceId, permission)}`;
}

/**
 * A cache of decisions that forgets each one `ttlMs` after it was set.
 *
 * @param {object} options
 * @param {number} options.ttlMs
 * @param {() => number} [options.now]
 */
function createDecisionCache({ ttlMs, now = Date.now }) {
  const entries = new Map();
  return {
    get(key) {
      const entry = entries.get(key);
      if (entry === undefined) return undefined;
      if (now() - entry.setAt >= ttlMs) {
        entries.delete(key);
        return undefined;
      }
      return entry.decision;
    },
    set(key, decision) {
      entries.set(key, { decision, setAt: now() });
    },
    delete(key) {
      entries.delete(key);
    },
    clear() {
      entries.clear();
    },
  };
}

/**
 * The unremembered Allows of this app run (D12): an "Allow for this session"
 * holds for its workspace and permission, in every window, until the app quits.
 */
function createSessionGrants() {
  const keys = new Set();
  return {
    has(key) {
      return keys.has(key);
    },
    add(key) {
      keys.add(key);
    },
  };
}

/**
 * The decision route's answer, or null when the body is not one. The decision
 * and its source must be what the route declares; the workspace's display
 * name is null when the body lacks one, and the caller names the workspace by
 * its id then.
 *
 * @param {string} body
 * @returns {{decision: string, source: string, workspaceName: string | null} | null}
 */
function parseDecisionBody(body) {
  let parsed;
  try {
    parsed = JSON.parse(body);
  } catch {
    return null;
  }
  if (parsed === null || typeof parsed !== 'object') return null;
  if (!DECISION_VALUES.includes(parsed.decision) || !STORED_SOURCES.includes(parsed.source)) return null;
  return {
    decision: parsed.decision,
    source: parsed.source,
    workspaceName: typeof parsed.workspace_name === 'string' ? parsed.workspace_name : null,
  };
}

/**
 * The toast shown in the asking window when a stored denial refuses the
 * microphone (D15): the page's own notice cannot tell a Studio refusal from
 * an OS or browser one, so Studio says where the answer is changed, and the
 * words saying so link there.
 *
 * @param {string} workspaceName
 * @param {string} workspaceId
 * @returns {{title: string, body: string, link: {kind: 'client-permissions', workspaceId: string, text: string}}}
 */
function describeDenialToast(workspaceName, workspaceId) {
  return {
    title: `Microphone blocked for "${workspaceName}"`,
    body: 'Blocked on this computer. Change it under Permissions > Client permissions.',
    link: { kind: 'client-permissions', workspaceId, text: 'Permissions > Client permissions' },
  };
}

/**
 * Whether a page's `client-permission-answer` payload is well-formed:
 * `{ promptId, decision: 'granted' | 'denied', isRemembered }`.
 *
 * @param {unknown} payload
 * @returns {boolean}
 */
function isClientPermissionAnswer(payload) {
  return (
    payload !== null &&
    typeof payload === 'object' &&
    typeof payload.promptId === 'string' &&
    payload.promptId !== '' &&
    (payload.decision === DECISIONS.GRANTED || payload.decision === DECISIONS.DENIED) &&
    typeof payload.isRemembered === 'boolean'
  );
}

/**
 * The id a mounted workspace is decided under: its `agent-<hex>` alias, which
 * is the only form the backend's decision route accepts, or the id the page
 * reported when no agent alias is known. A legacy `host-<hex>` frame origin
 * thereby needs no translation past the mount check.
 *
 * @param {{workspaceId: string, workspaceIds: string[]}} mount
 * @returns {string}
 */
function canonicalWorkspaceIdOf(mount) {
  const agentId = mount.workspaceIds.find((id) => /^agent-/i.test(id));
  return (agentId === undefined ? mount.workspaceId : agentId).toLowerCase();
}

/**
 * The gate: the client-permission half of the session's permission request
 * and check handlers.
 *
 * `decide` answers `granted`, `denied` or `ask` in the spec's order (section
 * 5.4): a request is the mounted workspace's or it is denied (D8); then the
 * stored decision, from the cache while fresh and from the backend otherwise,
 * a failure to get it counting as denied, uncached (D9); then, only when that
 * is `ask`, a session grant turns it into `granted`. The stored decision comes
 * first so an unremembered "Allow for this session" never outranks a "Don't
 * allow" the user sets in the Permissions tab later in the run. A request from
 * a frame on the share domain of the shared workspace the window shows reads
 * no store: it is `ask` until a session grant makes it `granted`, and its
 * prompt offers no remembering.
 *
 * `request` acts on it: `granted` grants, `denied` denies and, when the
 * denial is a stored or default one, shows the toast once per workspace and
 * permission per run, and `ask` opens the prompt. One prompt is open per
 * workspace and permission, in the window whose request came first; a
 * request arriving meanwhile, from any window showing that workspace, waits
 * for its answer. An answer is taken only from the window that was asked.
 * Every waiting request is denied when that window goes away or leaves the
 * workspace, and after `promptTimeoutMs` with no answer, so no callback is
 * left unanswered.
 *
 * @param {object} deps
 * @param {(webContents: object) => {workspaceId: string, workspaceIds: string[]} | null} deps.mountOf
 *   The workspace the window's page has mounted (link-routing.js), or null.
 * @param {(workspaceId: string) => {workspaceId: string, workspaceIds: string[]} | null} deps.mountShowing
 *   A mount of the workspace in any window, for a check Electron attributes to no webContents.
 * @param {(workspaceId: string, permission: string) => Promise<{decision: string, source: string, workspaceName: string | null} | null>} deps.fetchDecision
 *   The backend's stored decision (see parseDecisionBody), or null when it could not be had.
 * @param {(webContents: object | null) => Iterable<{workspaceId: string, domain: string, name: string}>} deps.sharedWorkspaces
 *   The workspaces shared with the account whose window `webContents` is, or, given none, with any
 *   account signed in here: each one's row id, the domain its share's frames are on, and the name
 *   its row shows. A workspace one account owns may be shared with another here, and its share's
 *   frames are the mounted workspace's only in a window of the account it is shared with.
 * @param {(webContents: object, prompt: {promptId: string, workspaceId: string, permission: string, workspaceName: string, isRememberable: boolean}) => boolean} deps.sendPrompt
 *   Ask the window's page to draw the prompt; false when the page is gone.
 * @param {(webContents: object, toast: ReturnType<typeof describeDenialToast>) => void} deps.showToast
 * @param {() => string} deps.newPromptId
 * @param {(message: string) => void} deps.warn
 * @param {number} deps.cacheTtlMs
 * @param {number} deps.promptTimeoutMs
 * @param {() => number} [deps.now]
 * @param {(fn: () => void, ms: number) => unknown} [deps.schedule]
 * @param {(handle: unknown) => void} [deps.cancel]
 */
function createClientPermissionGate({
  mountOf,
  mountShowing,
  fetchDecision,
  sharedWorkspaces,
  sendPrompt,
  showToast,
  newPromptId,
  warn,
  cacheTtlMs,
  promptTimeoutMs,
  now = Date.now,
  schedule = setTimeout,
  cancel = clearTimeout,
}) {
  const cache = createDecisionCache({ ttlMs: cacheTtlMs, now });
  const sessionGrants = createSessionGrants();
  const inFlight = new Map();
  const promptsByKey = new Map();
  const promptsById = new Map();
  const toastedKeys = new Set();

  // Whose request this is: `{ workspaceId, key, sharedName }`, where
  // `sharedName` is the shared row's name for a frame of the shared workspace
  // the window shows and null for one of an owned workspace, or null when the
  // request is neither. `webContents` is null for a check Electron attributes
  // to no window, and the workspace is then looked for among every window's
  // mounts.
  function requesterOf(webContents, permission, requestingUrl) {
    const mountFor = (workspaceId) => (webContents === null ? mountShowing(workspaceId) : mountOf(webContents));
    const ownedId = workspaceIdOfRequestingUrl(requestingUrl);
    if (ownedId !== null) {
      const mount = mountFor(ownedId);
      if (!isRequestOfMountedWorkspace(ownedId, mount)) return null;
      const workspaceId = canonicalWorkspaceIdOf(mount);
      return { workspaceId, key: decisionKey(workspaceId, permission), sharedName: null };
    }
    for (const shared of sharedWorkspacesOfUrl(requestingUrl, sharedWorkspaces(webContents))) {
      const mount = mountFor(shared.workspaceId);
      if (!isRequestOfMountedWorkspace(shared.workspaceId, mount)) continue;
      const workspaceId = canonicalWorkspaceIdOf(mount);
      return { workspaceId, key: sharedDecisionKey(workspaceId, permission), sharedName: shared.name };
    }
    return null;
  }

  // The stored decision, asked of the backend once however many requests
  // arrive while the answer is in flight. A backend that could not answer
  // reads as an uncached denial whose source is not a stored one.
  function readStoredDecision(workspaceId, permission) {
    const key = decisionKey(workspaceId, permission);
    const cached = cache.get(key);
    if (cached !== undefined) return Promise.resolve(cached);
    let pending = inFlight.get(key);
    if (pending === undefined) {
      const unavailable = { decision: DECISIONS.DENIED, source: null, workspaceName: workspaceId };
      pending = Promise.resolve()
        .then(() => fetchDecision(workspaceId, permission))
        .then(
          (answer) => {
            if (answer === null) return unavailable;
            const stored = {
              decision: answer.decision,
              source: answer.source,
              workspaceName: answer.workspaceName === null ? workspaceId : answer.workspaceName,
            };
            cache.set(key, stored);
            return stored;
          },
          (err) => {
            warn(`[client-permissions] denying ${permission} for ${workspaceId}: the decision request threw: ${err && err.message}`);
            return unavailable;
          },
        )
        .finally(() => inFlight.delete(key));
      inFlight.set(key, pending);
    }
    return pending;
  }

  async function decideFor(requester, permission) {
    if (requester === null) {
      return { decision: DECISIONS.DENIED, workspaceId: null, workspaceName: null, isStoredDenial: false };
    }
    const { workspaceId, key, sharedName } = requester;
    if (sharedName !== null) {
      return {
        decision: sessionGrants.has(key) ? DECISIONS.GRANTED : DECISIONS.ASK,
        workspaceId,
        workspaceName: sharedName,
        isStoredDenial: false,
      };
    }
    const stored = await readStoredDecision(workspaceId, permission);
    const isAsk = stored.decision === DECISIONS.ASK;
    return {
      // Read once the store has answered: the grant may be given meanwhile.
      decision: isAsk && sessionGrants.has(key) ? DECISIONS.GRANTED : stored.decision,
      workspaceId,
      workspaceName: stored.workspaceName,
      isStoredDenial: stored.decision === DECISIONS.DENIED && STORED_SOURCES.includes(stored.source),
    };
  }

  function closePrompt(prompt) {
    if (prompt.timer !== null) cancel(prompt.timer);
    promptsByKey.delete(prompt.key);
    promptsById.delete(prompt.promptId);
  }

  function settle(prompt, isGranted) {
    for (const callback of prompt.callbacks) callback(isGranted);
  }

  function dropPrompt(prompt, why) {
    closePrompt(prompt);
    warn(`[client-permissions] denying ${prompt.callbacks.length} waiting ${prompt.permission} request(s) of ${prompt.workspaceId}: ${why}`);
    settle(prompt, false);
  }

  function openPrompt(webContents, requester, permission, workspaceName, callback) {
    const { workspaceId, key } = requester;
    const pending = promptsByKey.get(key);
    if (pending !== undefined) {
      pending.callbacks.push(callback);
      return;
    }
    const isRememberable = requester.sharedName === null;
    const prompt = {
      promptId: newPromptId(),
      key,
      webContents,
      workspaceId,
      permission,
      isRememberable,
      callbacks: [callback],
      timer: null,
    };
    promptsByKey.set(key, prompt);
    promptsById.set(prompt.promptId, prompt);
    if (!sendPrompt(webContents, { promptId: prompt.promptId, workspaceId, permission, workspaceName, isRememberable })) {
      dropPrompt(prompt, 'its window is gone');
      return;
    }
    prompt.timer = schedule(() => dropPrompt(prompt, `no answer within ${promptTimeoutMs}ms`), promptTimeoutMs);
  }

  return {
    /**
     * The decision for a client-permission request: `{ decision, workspaceId,
     * workspaceName, isStoredDenial }`, where `decision` is `granted`,
     * `denied` or `ask`, `workspaceId` is null when the request is not the
     * mounted workspace's, and `isStoredDenial` says the denial is the
     * workspace's stored or default decision (not a mount or backend failure).
     */
    decide(webContents, permission, requestingUrl) {
      return decideFor(requesterOf(webContents, permission, requestingUrl), permission);
    },

    /**
     * The request handler's branch for a client permission: calls `callback`
     * exactly once, now or once the backend or the user has answered.
     * Resolves once that is arranged; never rejects.
     */
    async request(webContents, permission, requestingUrl, callback) {
      let isAnswered = false;
      const answer = (isGranted) => {
        if (isAnswered) return;
        isAnswered = true;
        callback(isGranted);
      };
      try {
        const requester = requesterOf(webContents, permission, requestingUrl);
        const verdict = await decideFor(requester, permission);
        if (verdict.decision === DECISIONS.GRANTED) {
          answer(true);
        } else if (verdict.decision === DECISIONS.DENIED) {
          answer(false);
          if (verdict.isStoredDenial && !toastedKeys.has(requester.key)) {
            toastedKeys.add(requester.key);
            showToast(webContents, describeDenialToast(verdict.workspaceName, verdict.workspaceId));
          }
        } else if (requesterOf(webContents, permission, requestingUrl)?.key !== requester.key) {
          // The window left the workspace while the backend was being asked.
          answer(false);
        } else {
          openPrompt(webContents, requester, permission, verdict.workspaceName, answer);
        }
      } catch (err) {
        warn(`[client-permissions] denying ${permission}: deciding it threw: ${err && err.message}`);
        answer(false);
      }
    },

    /**
     * The check handler's branch for a client permission. Electron's check
     * handler is synchronous, so this answers from the cache alone: a hit by
     * its decision (`ask` is true, so a page that asks before it requests
     * still requests and reaches the prompt), a miss true, warming the cache
     * so the next check is right. A shared workspace's frame is always asked
     * about, so its check is true.
     */
    check(webContents, permission, requestingUrl) {
      const requester = requesterOf(webContents, permission, requestingUrl);
      if (requester === null) return false;
      if (requester.sharedName !== null) return true;
      const cached = cache.get(requester.key);
      if (cached === undefined) {
        readStoredDecision(requester.workspaceId, permission);
        return true;
      }
      return cached.decision !== DECISIONS.DENIED;
    },

    /**
     * The page's answer to a prompt, from `sender`, which must be the window
     * that was asked. A remembered answer is already in the backend's store
     * (the page writes before it answers), so the cached decision is dropped
     * for the store to be read again; an unremembered Allow becomes a session
     * grant, and an unremembered Don't allow is one-shot. A prompt that
     * offered no remembering (a shared workspace's) takes every answer as an
     * unremembered one. Answers whether the answer was taken.
     */
    answer(payload, sender) {
      if (!isClientPermissionAnswer(payload)) {
        warn('[client-permissions] dropped a malformed prompt answer');
        return false;
      }
      const prompt = promptsById.get(payload.promptId);
      if (prompt === undefined) {
        warn(`[client-permissions] dropped an answer to no open prompt (${payload.promptId})`);
        return false;
      }
      if (sender !== prompt.webContents) {
        warn('[client-permissions] dropped a prompt answer from a window that was not asked');
        return false;
      }
      closePrompt(prompt);
      const isGranted = payload.decision === DECISIONS.GRANTED;
      if (payload.isRemembered && prompt.isRememberable) cache.delete(prompt.key);
      else if (isGranted) sessionGrants.add(prompt.key);
      settle(prompt, isGranted);
      return true;
    },

    /** The window's page is gone (closed, crashed): its prompt is dropped, denying every waiting request. */
    forgetWebContents(webContents) {
      for (const prompt of [...promptsById.values()]) {
        if (prompt.webContents === webContents) dropPrompt(prompt, 'its window went away');
      }
    },

    /**
     * The window's mount changed (a new report, or forgotten on navigation):
     * a prompt for a workspace it no longer shows is dropped.
     */
    mountChanged(webContents) {
      const mount = mountOf(webContents);
      for (const prompt of [...promptsById.values()]) {
        if (prompt.webContents !== webContents) continue;
        if (!isRequestOfMountedWorkspace(prompt.workspaceId, mount)) dropPrompt(prompt, 'its window left the workspace');
      }
    },
  };
}

module.exports = {
  CLIENT_PERMISSIONS,
  DECISIONS,
  clientPermissionNameOf,
  workspaceIdOfRequestingUrl,
  isRequestOfMountedWorkspace,
  canonicalWorkspaceIdOf,
  decisionKey,
  sharedWorkspacesOfUrl,
  createDecisionCache,
  createSessionGrants,
  parseDecisionBody,
  describeDenialToast,
  isClientPermissionAnswer,
  createClientPermissionGate,
};
