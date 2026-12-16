// The page's side of resolving a report's frames. The source map of a build
// is several megabytes, so reading one happens in a worker, off the thread
// the page draws on, and only once a report is being made ready.

import type { Event as SentryEvent, StackFrame } from "@sentry/browser";
import { browserSchedule } from "../lifecycle/operation";
import type { Schedule } from "../lifecycle/operation";
import type {
  FramePosition,
  FramesAnswer,
  FramesRequest,
  ResolvedFrame,
} from "./frames";

/** How long a report waits for its frames. One that waited this long leaves
 * with its frames as the browser gave them. */
export const RESOLVE_TIMEOUT_MS = 5_000;

const SCRIPT_SUFFIX = ".js";
const QUERY_OR_FRAGMENT = /[?#]/;

/** The part of a worker the resolver uses. */
export interface FrameWorker {
  postMessage(request: FramesRequest): void;
  onmessage: ((event: { readonly data: FramesAnswer }) => void) | null;
  onerror: ((event: unknown) => void) | null;
}

export interface FrameResolverDeps {
  /** The page's own origin: only a script served from it has a map to read. */
  readonly origin: string;
  readonly createWorker: () => FrameWorker;
  readonly schedule?: Schedule;
}

/** The worker of the running page, whose script the build emits beside the
 * page's own. */
export function createPageFrameWorker(): FrameWorker {
  const worker = new Worker(new URL("./frames.worker.ts", import.meta.url), {
    type: "module",
  });
  const held: FrameWorker = {
    postMessage: (request) => worker.postMessage(request),
    onmessage: null,
    onerror: null,
  };
  worker.onmessage = (event: MessageEvent<FramesAnswer>) =>
    held.onmessage?.({ data: event.data });
  worker.onerror = (event) => held.onerror?.(event);
  return held;
}

function positionOf(frame: StackFrame, origin: string): FramePosition | null {
  const { filename, lineno, colno } = frame;
  if (
    typeof filename !== "string" ||
    typeof lineno !== "number" ||
    typeof colno !== "number" ||
    !filename.startsWith(`${origin}/`)
  )
    return null;
  const script = filename.split(QUERY_OR_FRAGMENT)[0];
  return script.endsWith(SCRIPT_SUFFIX)
    ? { script, line: lineno, column: colno }
    : null;
}

/** A frame as it is sent once its source is known. The source is named as
 * the frame's module and the script's address is left out: Sentry takes a
 * frame that names a file as one it has yet to resolve, and reports that it
 * could not. */
function frameOf(resolved: ResolvedFrame): StackFrame {
  return {
    module: resolved.module,
    ...(resolved.functionName === null
      ? {}
      : { function: resolved.functionName }),
    lineno: resolved.line,
    colno: resolved.column,
    in_app: resolved.isApp,
    pre_context: [...resolved.preContext],
    ...(resolved.contextLine === null
      ? {}
      : { context_line: resolved.contextLine }),
    post_context: [...resolved.postContext],
  };
}

/** What changes an event's frames into what the page's source maps say of
 * them. It settles once the frames are resolved or were given up on, and
 * leaves alone every frame nothing was learned of. */
export function createFrameResolver(
  deps: FrameResolverDeps,
): (event: SentryEvent) => Promise<void> {
  const schedule = deps.schedule ?? browserSchedule;
  let worker: FrameWorker | null = null;
  // A worker that could not be made, or that failed, is not made again.
  let isWorkerLost = false;
  let nextId = 1;
  const waiting = new Map<number, (answer: FramesAnswer | null) => void>();

  function loseWorker(): void {
    isWorkerLost = true;
    worker = null;
    for (const settle of [...waiting.values()]) settle(null);
    waiting.clear();
  }

  function heldWorker(): FrameWorker | null {
    if (isWorkerLost || worker !== null) return worker;
    try {
      const made = deps.createWorker();
      made.onmessage = (event) => {
        const settle = waiting.get(event.data.id);
        waiting.delete(event.data.id);
        settle?.(event.data);
      };
      made.onerror = loseWorker;
      worker = made;
    } catch {
      isWorkerLost = true;
    }
    return worker;
  }

  function ask(stacks: FramesRequest["stacks"]): Promise<FramesAnswer | null> {
    const asked = heldWorker();
    if (asked === null) return Promise.resolve(null);
    const id = nextId;
    nextId += 1;
    return new Promise((resolve) => {
      waiting.set(id, resolve);
      schedule(() => {
        if (waiting.delete(id)) resolve(null);
      }, RESOLVE_TIMEOUT_MS);
      try {
        asked.postMessage({ id, stacks });
      } catch {
        waiting.delete(id);
        resolve(null);
      }
    });
  }

  return async (event) => {
    const values = event.exception?.values ?? [];
    const stacks = values.map((value) =>
      (value.stacktrace?.frames ?? []).map((frame) =>
        positionOf(frame, deps.origin),
      ),
    );
    if (!stacks.some((stack) => stack.some((position) => position !== null)))
      return;
    const answer = await ask(stacks);
    if (answer === null) return;
    values.forEach((value, valueIndex) => {
      const frames = value.stacktrace?.frames;
      if (frames === undefined) return;
      const resolved = answer.stacks[valueIndex] ?? [];
      value.stacktrace = {
        ...value.stacktrace,
        frames: frames.map((frame, frameIndex) => {
          const known = resolved[frameIndex] ?? null;
          return known === null ? frame : frameOf(known);
        }),
      };
    });
  };
}
