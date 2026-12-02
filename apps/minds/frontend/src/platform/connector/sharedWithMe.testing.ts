// The connector as it answers about what is shared with one account, and the
// connector and the local backend as a desktop window reaches them about it,
// for a test of a page or a model that acts on a shared row.

import type { UiSharedWorkspace } from "../../generated/ui";
import { forwardedResponse, jsonResponse } from "../../testing";
import type { Fetcher, JsonObject } from "../result";

const PASSTHROUGH_PREFIX = "/ui/api/passthrough/connector/";
const BACKEND_PREFIX = "/ui/api/shared-with-me/";
const ENTRIES_PATH = "/sync/documents/shared_with_me";
const LISTING_PATH = "/shares/shared-with-me";
const RESPONSE_RE = /^\/shares\/shared-with-me\/([^/]+)\/response$/;

/** The backend being asked for the address that signs a frame in. */
export const HANDOFF = "POST /ui/api/shared-with-me/handoff";
/** The backend being told to read the listing and the entries again. */
export const BACKEND_REFRESH = "POST /ui/api/shared-with-me/refresh";
/** The backend being asked whether a pasted link's address is a share. */
export const LINK_CHECK = "POST /ui/api/shared-with-me/link-check";

/** The write of the account's entry under `key`. */
export function entryWrite(key: string): string {
  return `PUT ${ENTRIES_PATH}/${key}`;
}

/** The account's response to the share of `hostId` being recorded (`PUT`) or
 * cleared (`DELETE`). */
export function responseTo(hostId: string, method = "PUT"): string {
  return `${method} ${LISTING_PATH}/${hostId}/response`;
}

/** A share as the connector lists it for the account it is shared with. */
export interface ListedShare {
  host_id: string;
  share_key: string;
  status: string;
  [field: string]: unknown;
}

/** One of the account's documents as the connector stores it. */
export interface StoredDocument {
  kind: string;
  doc_id: string;
  metadata: unknown;
  state: string;
  revision: number;
  document_format: number;
  [field: string]: unknown;
}

/** A connector that lists what is shared with the account and takes its
 * responses as the real one does: a response sets the share's status, a
 * report takes the share off the listing, and each moves the match set. It
 * keeps the account's documents by the real one's rules too: a write lands
 * only at the revision after the stored one, and never below the stored
 * document's format. */
export class FakeSharingConnector {
  /** What was sent about the listing and the responses to it. */
  readonly sent: { line: string; body: unknown }[] = [];
  /** What was sent about the account's documents. */
  readonly documentsSent: { line: string; body: unknown }[] = [];
  readonly documents = new Map<string, StoredDocument>();
  shares: ListedShare[];
  /** Answers a request in place of the rules above; null lets them answer. */
  intercept: (line: string) => Response | Promise<Response> | null = () => null;
  private version = 1;

  constructor(...shares: ListedShare[]) {
    this.shares = shares;
  }

  readonly fetcher: Fetcher = async (path, init) => {
    const method = init?.method ?? "GET";
    const line = `${method} ${path}`;
    const body =
      typeof init?.body === "string" && init.body !== ""
        ? (JSON.parse(init.body) as unknown)
        : null;
    const isAboutDocuments = path.startsWith("/sync/documents/");
    (isAboutDocuments ? this.documentsSent : this.sent).push({ line, body });
    const intercepted = this.intercept(line);
    if (intercepted !== null) return intercepted;
    return this.answer(method, path, body);
  };

  /** What the rules above answer a request for one of the connector's own
   * paths. */
  answer(method: string, path: string, body: unknown): Response {
    if (method === "GET" && path === ENTRIES_PATH)
      return forwardedResponse({ documents: [...this.documents.values()] });
    if (path.startsWith(`${ENTRIES_PATH}/`) && body !== null)
      return this.putDocument(body as StoredDocument);
    if (method === "GET" && path === `${LISTING_PATH}/matches`)
      return forwardedResponse({ matches: this.matches() });
    if (method === "GET" && path === LISTING_PATH)
      return forwardedResponse({
        matches: this.matches(),
        shares: this.shares,
      });
    const named = RESPONSE_RE.exec(path);
    if (named === null || (method !== "PUT" && method !== "DELETE"))
      return forwardedResponse({ detail: "Not Found" }, 404);
    const share = this.shares.find((each) => each.host_id === named[1]);
    if (share === undefined)
      return forwardedResponse(
        { detail: `No share found for host '${named[1]}'` },
        404,
      );
    const response =
      method === "PUT"
        ? (((body as JsonObject | null)?.["response"] as string | undefined) ??
          null)
        : null;
    this.version += 1;
    if (response === "reported")
      this.shares = this.shares.filter((each) => each !== share);
    else share.status = response ?? "invited";
    return forwardedResponse({
      host_id: share.host_id,
      share_key: share.share_key,
      response,
    });
  }

  lines(): string[] {
    return this.sent.map((each) => each.line);
  }

  documentLines(): string[] {
    return this.documentsSent.map((each) => each.line);
  }

  /** A document as another client of the account stored it. */
  store(
    key: string,
    metadata: unknown,
    fields: Partial<StoredDocument> = {},
  ): void {
    const stored = this.documents.get(key);
    this.documents.set(key, {
      kind: "shared_with_me",
      doc_id: key,
      metadata,
      encrypted_payload: null,
      state: "active",
      revision: (stored?.revision ?? 0) + 1,
      document_format: 1,
      created_at: "2026-11-01T00:00:00+00:00",
      updated_at: "2026-11-01T00:00:00+00:00",
      deleted_at: null,
      ...fields,
    });
  }

  /** The share's standing changed at the connector, as when its owner
   * revoked or granted something. */
  move(): void {
    this.version += 1;
  }

  private putDocument(pushed: StoredDocument): Response {
    const stored = this.documents.get(pushed.doc_id) ?? null;
    const refusal = (code: string): Response =>
      forwardedResponse({ detail: { code, message: code, stored } }, 409);
    if (stored !== null && pushed.document_format < stored.document_format)
      return refusal("document_format_too_new");
    if (pushed.revision !== (stored?.revision ?? 0) + 1)
      return refusal("revision_conflict");
    const written = { ...stored, ...pushed };
    this.documents.set(pushed.doc_id, written);
    return forwardedResponse(written);
  }

  private matches(): unknown[] {
    return this.shares.map((share) => ({
      share_key: share.share_key,
      version: this.version,
      response: share.status === "invited" ? null : share.status,
      is_visited: false,
    }));
  }
}

export interface SharedWithMeServersOptions {
  /** The account the window acts as. */
  accountId: string;
  /** The shared rows the test's stores hold. */
  shares: readonly UiSharedWorkspace[];
  /** What the backend answers a hand-off with: the address that signs the
   * frame in, or null when it could mint none. */
  redeemUrl?: string | null;
  /** Whether the backend finds a pasted link's address to be a share. */
  isShareOrigin?: boolean;
}

/** What a desktop window reaches about what is shared with one account: the
 * backend's own routes, and a `FakeSharingConnector` behind the backend's
 * pass-through, seeded from the rows the test's stores hold. */
export class SharedWithMeServers {
  /** Every request, in the order sent: `METHOD path` for the connector's own
   * path and for the backend's. */
  readonly sent: string[] = [];
  /** The link of each hand-off the backend was asked for: one for each open. */
  readonly handoffLinks: string[] = [];
  /** Answers a request in place of the rules; null lets them answer. */
  intercept: (line: string, body: JsonObject | null) => Response | null = () =>
    null;
  private readonly connector: FakeSharingConnector;
  private readonly options: SharedWithMeServersOptions;

  constructor(options: SharedWithMeServersOptions) {
    this.options = options;
    this.connector = new FakeSharingConnector(
      ...options.shares
        .filter((share) => !share.is_manual)
        .map((share) => ({
          host_id: share.host_id,
          share_key: share.share_key,
          workspace_domain: share.workspace_domain,
          workspace_name: null,
          owner: share.owner,
          status: share.status,
          granted_via: share.granted_via,
          last_seen_at: share.last_seen_at ?? null,
          latest_grant_at: share.latest_grant_at ?? "",
          targets: share.targets,
        })),
    );
    for (const share of options.shares) {
      const link = share.targets.find((target) => target.link)?.link ?? "";
      if (share.is_manual)
        this.connector.store(share.share_key, {
          kind: "manual",
          link,
          last_verdict: share.verdict ?? null,
          last_verdict_at: share.verdict_at ?? null,
          label: "",
        });
      else if (share.verdict !== null && share.verdict !== undefined)
        this.connector.store(share.share_key, {
          kind: "listed",
          link,
          last_verdict: share.verdict,
          last_verdict_at: share.verdict_at ?? null,
          label: "",
        });
    }
  }

  /** The account's entries as the connector holds them, by key. */
  entries(): Record<string, JsonObject> {
    return Object.fromEntries(
      [...this.connector.documents.values()]
        .filter((document) => document.state === "active")
        .map((document) => [document.doc_id, document.metadata as JsonObject]),
    );
  }

  /** The share's status as the connector lists it; null for a share it
   * lists no more. */
  statusOf(shareKey: string): string | null {
    return (
      this.connector.shares.find((share) => share.share_key === shareKey)
        ?.status ?? null
    );
  }

  /** The requests that changed something at the connector. */
  changes(): string[] {
    return this.sent.filter(
      (line) => !line.startsWith("GET ") && !line.includes(BACKEND_PREFIX),
    );
  }

  /** How many of the requests were `line`. */
  count(line: string): number {
    return this.sent.filter((each) => each === line).length;
  }

  /** The answer to a request the window sent, or null for one that is not
   * about what is shared with the account. */
  answer(url: string, init?: RequestInit): Response | null {
    const method = init?.method ?? "GET";
    const body =
      typeof init?.body === "string" && init.body !== ""
        ? (JSON.parse(init.body) as JsonObject)
        : null;
    const connectorPrefix = `${PASSTHROUGH_PREFIX}${this.options.accountId}`;
    if (url.startsWith(BACKEND_PREFIX)) {
      const [path, query] = url.split("?");
      const account = new URLSearchParams(query ?? "").get("account");
      if (account !== this.options.accountId) return null;
      const line = `${method} ${path}`;
      this.sent.push(line);
      if (line === HANDOFF) this.handoffLinks.push(String(body?.["link"]));
      return this.intercept(line, body) ?? this.backendAnswer(path);
    }
    if (!url.startsWith(connectorPrefix)) return null;
    const path = url.slice(connectorPrefix.length);
    if (!path.startsWith(LISTING_PATH) && !path.startsWith(ENTRIES_PATH))
      return null;
    const line = `${method} ${path}`;
    this.sent.push(line);
    return (
      this.intercept(line, body) ?? this.connector.answer(method, path, body)
    );
  }

  private backendAnswer(path: string): Response {
    if (path.endsWith("/refresh"))
      return jsonResponse({
        account_id: this.options.accountId,
        fetched_at: "2026-11-04T12:00:00+00:00",
      });
    if (path.endsWith("/handoff"))
      return jsonResponse({ redeem_url: this.options.redeemUrl ?? null });
    if (path.endsWith("/link-check"))
      return jsonResponse({ is_share: this.options.isShareOrigin ?? true });
    return jsonResponse({ error: "Not Found" }, 404);
  }
}
