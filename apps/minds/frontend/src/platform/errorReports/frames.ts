// What a source map says of the frames of a stack. A build's script is
// minified, so a frame of it names a position in one long line; the map the
// build writes beside the script says which line of which source that is.
//
// Sentry cannot fetch the script of a page the user's own computer serves,
// nor that of a deploy that has been replaced, so the page resolves its own
// frames before it sends them
// (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, section 8.7).

import {
  originalPositionFor,
  sourceContentFor,
  traceSegment,
} from "@jridgewell/trace-mapping";
import type { TraceMap } from "@jridgewell/trace-mapping";

/** A position in a script, as a stack names one: its line and its column
 * both count from 1. */
export interface FramePosition {
  /** The address of the script. */
  readonly script: string;
  readonly line: number;
  readonly column: number;
}

/** What the script's map says of one position. */
export interface ResolvedFrame {
  /** The source's path: from `src/` for the app's own, and from its package
   * for a dependency's. */
  readonly module: string;
  readonly line: number;
  readonly column: number;
  /** Whether the source is the app's own, and not a dependency's. */
  readonly isApp: boolean;
  /** The name the function has in its source, or null where the map does not
   * say. The name the browser gave is a minified one, which changes with
   * every build. */
  readonly functionName: string | null;
  readonly preContext: readonly string[];
  /** The line of source itself; null for a source the map holds no text of. */
  readonly contextLine: string | null;
  readonly postContext: readonly string[];
}

/** The stacks of one report, each with its outermost frame first. A frame
 * that is no position in a script of the page's own is null. */
export interface FramesRequest {
  readonly id: number;
  readonly stacks: readonly (readonly (FramePosition | null)[])[];
}

/** What was resolved of each frame asked about, in the order asked. */
export interface FramesAnswer {
  readonly id: number;
  readonly stacks: readonly (readonly (ResolvedFrame | null)[])[];
}

/** How many lines of source are sent on either side of a frame's own. */
export const CONTEXT_LINES = 5;
/** How much of one line of source is sent: a dependency's can be one line. */
export const CONTEXT_LINE_LIMIT = 200;

const WAY_UP = /^(\.\.\/)+/;
const DEPENDENCY_MARK = "node_modules/";
const APP_SOURCE_MARK = "src/";

/** A source's path as a report names it, and whether it is the app's own. */
export function sourcePathOf(source: string): {
  path: string;
  isApp: boolean;
} {
  const fromRoot = source.replace(WAY_UP, "");
  const dependencyAt = fromRoot.lastIndexOf(DEPENDENCY_MARK);
  if (dependencyAt !== -1)
    return { path: fromRoot.slice(dependencyAt), isApp: false };
  const segments = fromRoot.split("/");
  const appSourceAt = segments.indexOf(APP_SOURCE_MARK.slice(0, -1));
  return {
    path: appSourceAt === -1 ? fromRoot : segments.slice(appSourceAt).join("/"),
    isApp: true,
  };
}

/** The name the map holds for exactly `position`, or null. A caller's frame
 * is at the name it called by, which is the name its callee has in the
 * source. The name of whatever stands before a position that has none is
 * some other thing's, so only an exact position counts. */
function nameAt(map: TraceMap, position: FramePosition): string | null {
  const column = position.column - 1;
  const segment = traceSegment(map, position.line - 1, column);
  if (segment === null || segment.length !== 5 || segment[0] !== column)
    return null;
  return map.names[segment[4]] ?? null;
}

function cutLine(line: string): string {
  return line.length > CONTEXT_LINE_LIMIT
    ? line.slice(0, CONTEXT_LINE_LIMIT)
    : line;
}

/** Each frame of `stack` as `mapOf` its script says it is, or null for a
 * frame nothing is known of. `stack` has its outermost frame first, as an
 * event holds a stack, so each frame's caller is the frame before it. */
export function resolveStack(
  mapOf: (script: string) => TraceMap | null,
  stack: readonly (FramePosition | null)[],
): (ResolvedFrame | null)[] {
  return stack.map((position, index) => {
    if (position === null) return null;
    const map = mapOf(position.script);
    if (map === null) return null;
    const original = originalPositionFor(map, {
      line: position.line,
      column: position.column - 1,
    });
    if (original.source === null) return null;
    const caller = index > 0 ? stack[index - 1] : null;
    const callerMap = caller === null ? null : mapOf(caller.script);
    const { path, isApp } = sourcePathOf(original.source);
    const text = sourceContentFor(map, original.source);
    const lines = text === null ? [] : text.split("\n");
    const at = original.line - 1;
    return {
      module: path,
      line: original.line,
      column: original.column + 1,
      isApp,
      functionName:
        caller === null || callerMap === null
          ? null
          : nameAt(callerMap, caller),
      preContext: lines.slice(Math.max(0, at - CONTEXT_LINES), at).map(cutLine),
      contextLine: at < lines.length ? cutLine(lines[at]) : null,
      postContext: lines.slice(at + 1, at + 1 + CONTEXT_LINES).map(cutLine),
    };
  });
}
