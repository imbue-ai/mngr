// The worker that reads a script's source map and resolves a report's frames
// with it, off the thread the page draws on. It is started when the page's
// first report is being made ready, and reads each script's map once.

import { TraceMap } from "@jridgewell/trace-mapping";
import { resolveStack } from "./frames";
import type { FramesAnswer, FramesRequest } from "./frames";

/** The part of a worker's own scope this one uses. */
interface WorkerScope {
  onmessage: ((event: { readonly data: FramesRequest }) => void) | null;
  postMessage(answer: FramesAnswer): void;
}

const scope = self as unknown as WorkerScope;
// A build writes a script's map beside the script, under the script's name.
const MAP_SUFFIX = ".map";
// A script whose map could not be read is not asked for again: the script of
// a tab that is behind its connector has none any more.
const maps = new Map<string, Promise<TraceMap | null>>();

async function readMap(script: string): Promise<TraceMap | null> {
  try {
    const response = await fetch(`${script}${MAP_SUFFIX}`, {
      credentials: "same-origin",
      // The page's own requests go first.
      priority: "low",
    });
    return response.ok ? new TraceMap(await response.text()) : null;
  } catch {
    return null;
  }
}

function mapOf(script: string): Promise<TraceMap | null> {
  let reading = maps.get(script);
  if (reading === undefined) {
    reading = readMap(script);
    maps.set(script, reading);
  }
  return reading;
}

async function answerTo(request: FramesRequest): Promise<FramesAnswer> {
  try {
    const scripts = new Set(
      request.stacks.flatMap((stack) =>
        stack.flatMap((position) =>
          position === null ? [] : [position.script],
        ),
      ),
    );
    const read = new Map<string, TraceMap | null>();
    await Promise.all(
      [...scripts].map(async (script) => {
        read.set(script, await mapOf(script));
      }),
    );
    return {
      id: request.id,
      stacks: request.stacks.map((stack) =>
        resolveStack((script) => read.get(script) ?? null, stack),
      ),
    };
  } catch {
    return {
      id: request.id,
      stacks: request.stacks.map((stack) => stack.map(() => null)),
    };
  }
}

scope.onmessage = (event) => {
  void answerTo(event.data).then((answer) => scope.postMessage(answer));
};
