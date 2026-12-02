// What others have shared with the account: the connector's listing, the
// account's responses to it, and the account's own entries (the verdict of
// each share's last open, and the links the user pasted by hand), which are
// documents of the account's at the connector (sharedWithMeEntries.ts). It is
// the same code on every platform, over a fetcher that reaches the connector
// as the account.

import type { SharedOpenPlan, SharedVerdict } from "../../models/sharedWithMe";
import type { UiWorkspaceEntry } from "../feed/messages";
import type {
  ClientResult,
  Fetcher,
  RequestOutcome,
  RequestResult,
} from "../result";
import { connectorResult, createConnectorApi } from "./api";
import { connectorFailureOf } from "./failure";
import {
  createSharedWithMeEntries,
  manualLinkId,
  normalizeManualLink,
} from "./sharedWithMeEntries";
import type { SharedWithMeEntry } from "./sharedWithMeEntries";
import {
  isListingRereadNeeded,
  parseSharedWithMeListing,
  parseSharedWithMeMatches,
} from "./sharedWithMeListing";
import type {
  ReadListing,
  ShareResponseKind,
  SharedWithMeListing,
} from "./sharedWithMeListing";
import {
  isLinkUnder,
  linkForApp,
  manualRow,
  mergeSharedRows,
  sharedWorkspaceEntry,
} from "./sharedWithMeRows";
import type { SharedRow } from "./sharedWithMeRows";

/** What others have shared with the account. */
export interface ConnectorSharedWithMe {
  /** Fetch the listing afresh, and answer its rows. */
  refresh(): Promise<RequestResult>;
  /** Where to load the share's target, the shell when `app` is null, and how
   * to sign the window in to it first. */
  open(shareKey: string, app: string | null): Promise<RequestResult>;
  decline(shareKey: string): Promise<RequestResult>;
  undoDecline(shareKey: string): Promise<RequestResult>;
  /** Report the share as unwanted, which cannot be undone. */
  report(shareKey: string): Promise<RequestResult>;
  /** Forget the verdict of the share's last open. */
  retry(shareKey: string): Promise<RequestResult>;
  /** Remove a pasted link outright, and decline a listed share. */
  remove(shareKey: string): Promise<RequestResult>;
  /** Record how the share's last open ended. */
  recordVerdict(
    shareKey: string,
    verdict: SharedVerdict,
  ): Promise<RequestResult>;
  /** Add a pasted link to the account's listing. */
  addLink(link: string, label: string): Promise<RequestResult>;
}

export interface SharedWithMe extends ConnectorSharedWithMe {
  /** The rows the home page lists under "Shared with me", for a platform
   * whose feed composes them itself. It asks the connector whether the
   * listing moved, and reads the listing again only when it did. A failure
   * is the connector's own answer, unchanged. The rows are listed under the
   * account, which the caller names the email of. */
  rows(
    accountEmail: string,
  ): Promise<ClientResult<readonly UiWorkspaceEntry[]>>;
}

export interface SharedWithMeOptions {
  readonly now?: () => number;
  /** Called after every action that changed what `rows` would answer. An
   * action whose row the page is looking at waits for what it answers. */
  readonly onChanged?: () => void | Promise<void>;
  /** The address a frame loads first to be signed in on its way to `link`,
   * or null when none could be had. A platform whose browser already holds
   * the account's session with the connector gives no such function, and
   * the share's own sign-in runs in the frame. */
  readonly redeemUrlFor?: (link: string) => Promise<string | null>;
  /** Tell the connector that the page's own account is the one the share at
   * `link` opens as, so the share's sign-in does not ask the frame's visitor
   * which account to go on as. Given by a platform that gives no
   * `redeemUrlFor`, whose frame the same answer is otherwise asked of. */
  readonly confirmAccountFor?: (link: string) => Promise<void>;
  /** Whether the address of a pasted link is a shared workspace that answers
   * now. Left out, the page asks the address itself, which the share's
   * gateway admits from a page the connector serves. */
  readonly isShareOrigin?: (link: string) => Promise<boolean>;
  /** Sends the page's own request to the address of a pasted link. The
   * running app's is the global `fetch`, read when a request is sent. */
  readonly fetchShareOrigin?: (
    url: string,
    init: RequestInit,
  ) => Promise<Response>;
  /** A signal that ends a request after `milliseconds`. The running app's
   * is the browser's own timer. */
  readonly askLimit?: (milliseconds: number) => AbortSignal;
}

type Failure = { ok: false } & RequestOutcome;
type ListingRead = ClientResult<SharedWithMeListing>;

const SHARE_HEALTH_PATH = "_health";
/** How long the check of a pasted link's address may take, which is what
 * the desktop's backend gives the same ask
 * (`SHARE_READINESS_PROBE_TIMEOUT_SECONDS`). An address that takes the
 * request and never answers it would otherwise hold the paste for as long
 * as the browser waits. */
export const SHARE_ORIGIN_ASK_LIMIT_MS = 4000;
// A share's gateway answers its health route 204 to a browser with no
// session there, and 200 to one with a session.
const SHARE_ALIVE_STATUSES: ReadonlySet<number> = new Set([200, 204]);

/** How long what is held goes unchecked before an action asks the connector
 * whether it still stands: a window whose rows come from elsewhere never
 * polls here, and would otherwise act on the listing of its first action. */
export const RECHECK_AFTER_MS = 60 * 1000;

const REFUSED_STATUS = 409;
const NOT_FOUND_STATUS = 404;
// A failure whose cause is the connector's answer, where no status of the
// connector's own says so.
const BAD_ANSWER_STATUS = 502;

function succeeded<T>(body: T): { ok: true; status: number; body: T } {
  return { ok: true, status: 200, body };
}

/** A refusal in the shape the pages read one in: a sentence under `error`,
 * and the code a page words its own sentence from. */
function refusal(
  status: number,
  error: string,
  code: string | null = null,
  answeredBy?: RequestOutcome["answeredBy"],
): Failure {
  return {
    ok: false,
    status,
    body: code === null ? { error } : { error, code },
    ...(answeredBy === undefined ? {} : { answeredBy }),
  };
}

function notShared(): Failure {
  return refusal(
    NOT_FOUND_STATUS,
    "Nothing with that key is shared with this account",
    "not_shared",
  );
}

function unreadableListing(): Failure {
  return refusal(
    BAD_ANSWER_STATUS,
    "Imbue Cloud answered what is shared with you in a form this page cannot read. Reload the page.",
    null,
    "upstream",
  );
}

/** A listing that could not be read, as the refresh says it. A request
 * nothing answered stays as it is, which the pages already word. */
function listingFailure(outcome: RequestOutcome): Failure {
  if (outcome.status === 0) return { ok: false, ...outcome };
  return refusal(
    outcome.status,
    "Could not fetch what is shared with you; the last listing is kept",
    connectorFailureOf(outcome).code,
    outcome.answeredBy,
  );
}

function globalShareOriginFetch(
  url: string,
  init: RequestInit,
): Promise<Response> {
  return fetch(url, init);
}

function browserAskLimit(milliseconds: number): AbortSignal {
  return AbortSignal.timeout(milliseconds);
}

/** What others have shared with the account `accountId`, over a fetcher that
 * reaches the connector as that account. */
export function createSharedWithMe(
  fetcher: Fetcher,
  accountId: string,
  options: SharedWithMeOptions = {},
): SharedWithMe {
  const api = createConnectorApi(fetcher);
  const now = options.now ?? (() => Date.now());
  const entries = createSharedWithMeEntries(fetcher, now);
  const fetchShareOrigin = options.fetchShareOrigin ?? globalShareOriginFetch;
  const askLimit = options.askLimit ?? browserAskLimit;
  const changed = async (): Promise<void> => {
    await options.onChanged?.();
  };

  let held: ReadListing | null = null;
  // When the connector last said that the listing held is the current one.
  let checkedAtMs = 0;
  // One read at a time, so that an older answer never replaces a newer one.
  let reading: Promise<ListingRead> | null = null;
  let queued: Promise<ListingRead> | null = null;

  async function readListingOnce(): Promise<ListingRead> {
    const result = await connectorResult(api.GET("/shares/shared-with-me"));
    if (!result.ok) return result;
    const listing = parseSharedWithMeListing(result.body);
    if (listing === null) return unreadableListing();
    held = { listing, readAtMs: now() };
    checkedAtMs = held.readAtMs;
    return succeeded(listing);
  }

  function startRead(): Promise<ListingRead> {
    const read = readListingOnce().finally(() => {
      reading = null;
    });
    reading = read;
    return read;
  }

  /** Read the listing as it is from now on. A read already running may
   * predate what the caller just changed, so this one follows it. */
  function readListing(): Promise<ListingRead> {
    if (reading === null) return startRead();
    queued ??= reading.then(() => {
      // The queue empties as the queued read starts: a read asked for while
      // it runs follows it in turn.
      queued = null;
      return startRead();
    });
    return queued;
  }

  /** A listing that is recent enough for a caller that changed nothing: the
   * read already running, else a new one. */
  function joinRead(): Promise<ListingRead> {
    return reading ?? startRead();
  }

  /** Ask the connector whether the listing held still stands, read it again
   * when it does not, and read the entries again when they are
   * `RECHECK_AFTER_MS` old. Null when everything held is current. */
  async function check(): Promise<Failure | null> {
    const [asked, entriesFailure] = await Promise.all([
      connectorResult(api.GET("/shares/shared-with-me/matches")),
      entries.read(RECHECK_AFTER_MS),
    ]);
    if (!asked.ok) return asked;
    const answer: { matches?: unknown } | null | undefined = asked.body;
    const matches = parseSharedWithMeMatches(answer?.matches);
    if (matches === null) return unreadableListing();
    if (isListingRereadNeeded(held, matches, now())) {
      const read = await joinRead();
      if (!read.ok) return read;
    } else checkedAtMs = now();
    return entriesFailure;
  }

  function mergedRows(): SharedRow[] {
    return mergeSharedRows(held?.listing ?? null, entries.held());
  }

  function rowUnder(shareKey: string): SharedRow | null {
    return mergedRows().find((row) => row.share_key === shareKey) ?? null;
  }

  /** The row `shareKey` names. A window that has read nothing yet reads it
   * first, as an action may be the first thing a page asks. What is held is
   * checked when it has gone `RECHECK_AFTER_MS` without, and read again when
   * it does not name the key: the row may be newer than it. */
  async function findRow(
    shareKey: string,
  ): Promise<{ row: SharedRow } | { failure: Failure }> {
    const wasListingHeld = held !== null;
    const isListingCurrent =
      wasListingHeld && now() - checkedAtMs < RECHECK_AFTER_MS;
    let failure: Failure | null = null;
    if (!wasListingHeld) {
      // The entries are read whatever their age: an earlier read of them
      // whose listing failed may predate the key.
      const [read, entriesFailure] = await Promise.all([
        joinRead(),
        entries.read(),
      ]);
      failure = read.ok ? entriesFailure : read;
    } else if (!isListingCurrent) failure = await check();
    else if (!entries.isRead()) failure = await entries.read(RECHECK_AFTER_MS);
    let row = rowUnder(shareKey);
    // A check reads neither the listing nor the entries when it finds them
    // recent enough, so only the first read above vouches for a missing key.
    if (row === null && wasListingHeld) {
      const [read, entriesFailure] = await Promise.all([
        readListing(),
        entries.read(),
      ]);
      failure = read.ok ? entriesFailure : read;
      row = rowUnder(shareKey);
    }
    if (row !== null) return { row };
    // What could not be read cannot say the key names nothing: the row may
    // be newer than what is held.
    if (failure !== null) return { failure: listingFailure(failure) };
    return { failure: notShared() };
  }

  /** A response the connector refused, in the pages' shape. A share that no
   * longer names the account means the listing held is stale, so it is read
   * again. */
  async function responseRefusal(
    what: string,
    outcome: RequestOutcome,
  ): Promise<Failure> {
    if (outcome.status === 0) return { ok: false, ...outcome };
    const said = connectorFailureOf(outcome);
    if (outcome.status === NOT_FOUND_STATUS) {
      await readListing();
      await changed();
      return refusal(
        NOT_FOUND_STATUS,
        said.message || "The share does not name this account",
        "share_not_found",
        outcome.answeredBy,
      );
    }
    if (said.code !== null)
      return refusal(
        outcome.status,
        said.message || `Could not ${what}`,
        said.code,
        outcome.answeredBy,
      );
    return refusal(
      outcome.status,
      `Could not ${what}: ${said.message || `HTTP ${outcome.status}`}`,
      null,
      outcome.answeredBy,
    );
  }

  /** The row after the connector took a response to it (null: the response
   * was cleared). When the listing cannot be read again, the one held says
   * what was recorded; its match set is left as it was, so the next check
   * still reads the listing. */
  async function rowAfterResponse(
    row: SharedRow,
    response: ShareResponseKind | null,
  ): Promise<SharedRow> {
    const read = await readListing();
    if (!read.ok && held !== null) {
      const shares =
        response === "reported"
          ? held.listing.shares.filter(
              (share) => share.share_key !== row.share_key,
            )
          : held.listing.shares.map((share) =>
              share.share_key === row.share_key
                ? { ...share, status: response ?? ("invited" as const) }
                : share,
            );
      held = { ...held, listing: { ...held.listing, shares } };
    }
    return rowUnder(row.share_key) ?? row;
  }

  async function respond(
    row: SharedRow,
    response: ShareResponseKind,
  ): Promise<SharedRow | Failure> {
    const result = await connectorResult(
      api.PUT("/shares/shared-with-me/{host_id}/response", {
        params: { path: { host_id: row.host_id } },
        body: { response },
      }),
    );
    if (!result.ok)
      return responseRefusal(`record the response to ${row.share_key}`, result);
    return rowAfterResponse(row, response);
  }

  async function respondRoute(
    shareKey: string,
    response: ShareResponseKind,
  ): Promise<RequestResult> {
    const found = await findRow(shareKey);
    if ("failure" in found) return found.failure;
    if (found.row.is_manual)
      return refusal(
        REFUSED_STATUS,
        "A pasted link has no owner to respond to; remove it instead",
        "manual",
      );
    const row = await respond(found.row, response);
    if ("ok" in row) return row;
    await changed();
    // A reported share is never listed again, so there is no row to answer.
    return succeeded({
      share_key: shareKey,
      response,
      row: response === "reported" ? null : row,
    });
  }

  async function askShareOrigin(link: string): Promise<boolean> {
    try {
      // The check needs no session, and a pasted address is sent no cookie.
      const response = await fetchShareOrigin(`${link}${SHARE_HEALTH_PATH}`, {
        credentials: "omit",
        mode: "cors",
        signal: askLimit(SHARE_ORIGIN_ASK_LIMIT_MS),
      });
      return SHARE_ALIVE_STATUSES.has(response.status);
    } catch {
      return false;
    }
  }
  const isShareOrigin = options.isShareOrigin ?? askShareOrigin;

  return {
    rows: async (accountEmail) => {
      const failure = await check();
      if (failure !== null) return failure;
      const account = { userId: accountId, email: accountEmail };
      return succeeded(
        mergedRows().map((row) => sharedWorkspaceEntry(row, account)),
      );
    },

    refresh: async () => {
      const [read, entriesFailure] = await Promise.all([
        readListing(),
        entries.read(),
      ]);
      if (!read.ok) return listingFailure(read);
      if (entriesFailure !== null) return listingFailure(entriesFailure);
      await changed();
      return succeeded({
        account_id: accountId,
        fetched_at:
          held === null ? null : new Date(held.readAtMs).toISOString(),
        shares: mergedRows(),
      });
    },

    open: async (shareKey, app) => {
      const found = await findRow(shareKey);
      if ("failure" in found) return found.failure;
      const link = linkForApp(found.row, app);
      if (link === null)
        return refusal(
          REFUSED_STATUS,
          "The workspace has not registered that address yet",
          "no_link",
        );
      // Opening accepts an invitation; a share already accepted or declined
      // keeps its status.
      const isAccepting =
        !found.row.is_manual && found.row.status === "invited";
      // The frame cannot load before it can be signed in, so the sign-in is
      // asked for at once, beside the acceptance and not after it.
      const [redeemUrl, opened] = await Promise.all([
        options.redeemUrlFor?.(link) ?? null,
        isAccepting ? respond(found.row, "accepted") : found.row,
        options.confirmAccountFor?.(link),
      ]);
      if ("ok" in opened) return opened;
      // The frame is about to load, and waits for nobody to be told.
      if (isAccepting) void changed();
      const plan: SharedOpenPlan = {
        share_key: opened.share_key,
        host_id: opened.host_id,
        link,
        redeem_url: redeemUrl,
        status: opened.status,
        // Where the platform signs the frame in on the way, the share's own
        // sign-in has nothing to ask its visitor.
        ...(options.redeemUrlFor === undefined
          ? { is_confirmed_in_frame: true }
          : {}),
      };
      return succeeded(plan);
    },

    decline: (shareKey) => respondRoute(shareKey, "declined"),

    report: (shareKey) => respondRoute(shareKey, "reported"),

    undoDecline: async (shareKey) => {
      const found = await findRow(shareKey);
      if ("failure" in found) return found.failure;
      if (found.row.is_manual)
        return refusal(
          REFUSED_STATUS,
          "A pasted link has no response to clear",
          "manual",
        );
      const result = await connectorResult(
        api.DELETE("/shares/shared-with-me/{host_id}/response", {
          params: { path: { host_id: found.row.host_id } },
        }),
      );
      if (!result.ok)
        return responseRefusal(`clear the response to ${shareKey}`, result);
      const row = await rowAfterResponse(found.row, null);
      await changed();
      return succeeded({ share_key: shareKey, response: null, row });
    },

    retry: async (shareKey) => {
      const found = await findRow(shareKey);
      if ("failure" in found) return found.failure;
      const written = await entries.write(shareKey, (stored) =>
        stored === null || stored.last_verdict === null
          ? "LEAVE"
          : { put: { ...stored, last_verdict: null, last_verdict_at: null } },
      );
      if (!written.ok) return written;
      // An open follows a retry, and does not wait for anybody to be told.
      if (written.body.isWritten) void changed();
      return succeeded({
        share_key: shareKey,
        row: rowUnder(shareKey) ?? found.row,
      });
    },

    remove: async (shareKey) => {
      const found = await findRow(shareKey);
      if ("failure" in found) return found.failure;
      if (found.row.is_manual) {
        const written = await entries.write(shareKey, () => "REMOVE");
        if (!written.ok) return written;
        await changed();
        return succeeded({
          share_key: shareKey,
          outcome: "removed",
          row: null,
        });
      }
      const row = await respond(found.row, "declined");
      if ("ok" in row) return row;
      await changed();
      return succeeded({ share_key: shareKey, outcome: "declined", row });
    },

    recordVerdict: async (shareKey, verdict: SharedVerdict) => {
      const found = await findRow(shareKey);
      if ("failure" in found) return found.failure;
      const recordedAt = new Date(now()).toISOString();
      const written = await entries.write(
        shareKey,
        (stored): { put: SharedWithMeEntry } | "LEAVE" => {
          // The same verdict comes in on every page the frame loads, and is
          // written once. A pasted link whose entry is gone was removed
          // elsewhere, and is not put back by a verdict.
          if (stored?.last_verdict === verdict) return "LEAVE";
          if (stored === null && found.row.is_manual) return "LEAVE";
          return {
            put: {
              kind: stored?.kind ?? "listed",
              link: stored?.link ?? linkForApp(found.row, null) ?? "",
              last_verdict: verdict,
              last_verdict_at: recordedAt,
              label: stored?.label ?? "",
            },
          };
        },
      );
      if (!written.ok) return written;
      // The frame reports as it loads, and nothing waits on the report.
      if (written.body.isWritten) void changed();
      return succeeded({
        share_key: shareKey,
        row: rowUnder(shareKey) ?? found.row,
      });
    },

    addLink: async (link, label) => {
      const normalized = normalizeManualLink(link);
      if (normalized === null)
        return refusal(
          400,
          "Paste the https link of a shared workspace",
          "not_a_link",
        );
      if (!(await isShareOrigin(normalized)))
        return refusal(
          REFUSED_STATUS,
          "That address is not a shared workspace, or it is not reachable right now",
          "not_a_share",
        );
      // A link under the domain of a row the account already has is that
      // row's. A listing that cannot be read covers nothing.
      await Promise.all([
        held === null ? joinRead() : null,
        entries.read(RECHECK_AFTER_MS),
      ]);
      const covering = mergedRows().find((row) =>
        isLinkUnder(normalized, row.workspace_domain),
      );
      if (covering !== undefined) return succeeded({ row: covering });
      const key = await manualLinkId(normalized);
      const entry: SharedWithMeEntry = {
        kind: "manual",
        link: normalized,
        last_verdict: null,
        last_verdict_at: null,
        label: label.trim(),
      };
      const written = await entries.write(key, () => ({ put: entry }));
      if (!written.ok) return written;
      await changed();
      return succeeded({ row: manualRow(key, entry) });
    },
  };
}
