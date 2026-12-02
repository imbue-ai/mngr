// A local backend for the desktop adapter's own tests: it records every
// request the adapter sends, every stream it opens and every wait it arms,
// and the test decides what each request is answered with and when a wait ends.

import { jsonResponse, settle } from "../../testing";
import type { Schedule } from "../lifecycle/operation";
import type { EventSourceLike } from "../streams";
import { desktopTransportOverFetch } from "./transport";
import type { DesktopTransport } from "./transport";

/** One request as the backend received it. */
export interface SentRequest {
  method: string;
  path: string;
  /** The JSON the request carried; absent on a request with no body. */
  body?: unknown;
  credentials?: RequestCredentials;
  contentType?: string;
}

/** One request as "METHOD path". */
export function requestLine(request: SentRequest): string {
  return `${request.method} ${request.path}`;
}

export class RecordingEventSource implements EventSourceLike {
  readonly path: string;
  isClosed = false;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;

  constructor(path: string) {
    this.path = path;
  }

  close(): void {
    this.isClosed = true;
  }

  /** Deliver one frame, as the backend's stream would. */
  emit(frame: unknown): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }

  fail(): void {
    this.onerror?.(new Error("stream failed"));
  }
}

export class RecordingBackend {
  readonly sent: SentRequest[] = [];
  readonly sources: RecordingEventSource[] = [];
  /** The delay of every wait armed, in the order they were armed. */
  readonly waitDelays: number[] = [];
  /** What a request is answered with. Throwing is a request nothing answered. */
  answer: (request: SentRequest) => Response = () => jsonResponse({}, 200);

  private pendingWaits: Array<() => void> = [];

  readonly transport: DesktopTransport = desktopTransportOverFetch(
    async (path, init) => {
      const headers = new Headers(init?.headers);
      const request: SentRequest = {
        method: init?.method ?? "GET",
        path,
        ...(typeof init?.body === "string" && init.body !== ""
          ? { body: JSON.parse(init.body) as unknown }
          : {}),
        ...(init?.credentials === undefined
          ? {}
          : { credentials: init.credentials }),
        ...(headers.has("Content-Type")
          ? { contentType: headers.get("Content-Type") ?? "" }
          : {}),
      };
      this.sent.push(request);
      return this.answer(request);
    },
    (path) => {
      const source = new RecordingEventSource(path);
      this.sources.push(source);
      return source;
    },
  );

  readonly schedule: Schedule = (callback, delayMs) => {
    this.waitDelays.push(delayMs);
    this.pendingWaits.push(callback);
  };

  /** Answer every request with `payload` from now on. */
  answerJson(payload: unknown, status = 200): void {
    this.answer = () => jsonResponse(payload, status);
  }

  /** Answer the next requests with `answers` in turn, then with the last of them. */
  answerInTurn(...answers: Array<{ payload: unknown; status?: number }>): void {
    const queue = [...answers];
    this.answer = () => {
      const next = queue.length > 1 ? queue.shift() : queue[0];
      return jsonResponse(next?.payload ?? {}, next?.status ?? 200);
    };
  }

  /** Leave every request unanswered from now on. */
  answerNothing(): void {
    this.answer = () => {
      throw new TypeError("Failed to fetch");
    };
  }

  get pendingWaitCount(): number {
    return this.pendingWaits.length;
  }

  /** End every wait armed so far, then let what they started settle. */
  async endWaits(): Promise<void> {
    const waits = this.pendingWaits.splice(0);
    for (const callback of waits) callback();
    await settle();
  }

  /** The requests sent so far, each as "METHOD path". */
  lines(): string[] {
    return this.sent.map(requestLine);
  }
}
