// The prototype's backend: a `fetch` that answers from a scenario's table of
// canned answers instead of reaching a server, so every page renders against
// state chosen to show it in one of its states.
//
// A route is written `"<METHOD> <path>"`, where `*` stands for one path
// segment and a trailing `**` for any rest of the path. A request no route
// answers is recorded, so the picker can say which state a page asked for that
// its scenario does not give.

import { UPSTREAM_MARK_HEADER } from "../result";
import type { Fetcher } from "../result";
import type { EventSourceLike } from "../streams";

/** What a route answers: a body (sent as JSON, with `status`, 200 unless
 * given), or no answer at all, for a page shown while it waits. */
export type CannedAnswer =
  | { status?: number; body: unknown; delayMs?: number }
  | "pending";

export type RouteTable = Record<string, CannedAnswer | ((request: Request) => CannedAnswer)>;

/** The events a stream pushes as soon as it is opened, keyed by its path
 * (with the same wildcards as a route, and no method). Each is one message's
 * data. A stream then stays open and quiet, as one does mid-operation. */
export type StreamTable = Record<string, string[]>;

export interface UnansweredRequest {
  method: string;
  path: string;
}

interface CompiledRoute {
  method: string;
  pattern: RegExp;
  answer: RouteTable[string];
}

function pathPattern(path: string): RegExp {
  const source = path
    .split("/")
    .map((segment) =>
      segment === "**" ? ".*" : segment === "*" ? "[^/]+" : segment.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"),
    )
    .join("/");
  return new RegExp(`^${source}$`);
}

function compile(key: string, answer: RouteTable[string]): CompiledRoute {
  const separator = key.indexOf(" ");
  if (separator < 0) throw new Error(`A prototype route needs a method and a path: ${key}`);
  return { method: key.slice(0, separator).toUpperCase(), pattern: pathPattern(key.slice(separator + 1)), answer };
}

export class FakeBackend {
  readonly unanswered: UnansweredRequest[] = [];
  private readonly routes: CompiledRoute[];
  private readonly streams: { pattern: RegExp; events: string[] }[];
  private readonly onUnanswered: () => void;

  /** Earlier tables win: a scenario's own answers are given before the defaults. */
  constructor(tables: RouteTable[], streams: StreamTable, onUnanswered: () => void) {
    this.routes = tables.flatMap((table) => Object.entries(table).map(([key, answer]) => compile(key, answer)));
    this.streams = Object.entries(streams).map(([path, events]) => ({ pattern: pathPattern(path), events }));
    this.onUnanswered = onUnanswered;
  }

  private recordUnanswered(method: string, path: string): void {
    console.warn(`[prototype] no canned answer for ${method} ${path}`);
    if (this.unanswered.some((seen) => seen.method === method && seen.path === path)) return;
    this.unanswered.push({ method, path });
    this.onUnanswered();
  }

  /** A stream that pushes the scenario's events for its path, or nothing. */
  readonly openEventSource = (path: string): EventSourceLike => {
    const pathname = new URL(path, window.location.origin).pathname;
    const stream = this.streams.find((candidate) => candidate.pattern.test(pathname));
    if (stream === undefined) this.recordUnanswered("STREAM", pathname);
    const source: EventSourceLike = { close: () => undefined, onmessage: null, onerror: null };
    // After the opener has set its handlers, as a real stream's first event would come.
    setTimeout(() => {
      for (const data of stream?.events ?? []) source.onmessage?.({ data });
    }, 0);
    return source;
  };

  readonly fetch: Fetcher = async (input, init) => {
    const request = new Request(new URL(String(input), window.location.origin), init);
    const path = new URL(request.url).pathname;
    const route = this.routes.find((candidate) => candidate.method === request.method && candidate.pattern.test(path));
    if (route === undefined) {
      this.recordUnanswered(request.method, path);
      return jsonAnswer({ error: `The prototype has no answer for ${request.method} ${path}.` }, 404);
    }
    const answer = typeof route.answer === "function" ? route.answer(request) : route.answer;
    if (answer === "pending") return new Promise<Response>(() => undefined);
    if (answer.delayMs !== undefined) await new Promise((resolve) => setTimeout(resolve, answer.delayMs));
    return jsonAnswer(answer.body, answer.status ?? 200, path.startsWith(PASSTHROUGH_PREFIX));
  };
}

const PASSTHROUGH_PREFIX = "/ui/api/passthrough/";

/** A pass-through's answer is marked as the upstream's, as the backend marks
 * what it forwards: the clients read an unmarked one as never passed on. */
function jsonAnswer(body: unknown, status: number, isForwarded = false): Response {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (isForwarded) headers[UPSTREAM_MARK_HEADER] = "1";
  return new Response(JSON.stringify(body), { status, headers });
}
