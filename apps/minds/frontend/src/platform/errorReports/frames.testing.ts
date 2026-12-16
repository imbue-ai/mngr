// A script and its source map as a build emits them, made by hand so that a
// test knows what every position of it maps to.

import {
  GenMapping,
  addMapping,
  setSourceContent,
  toEncodedMap,
} from "@jridgewell/gen-mapping";
import { TraceMap } from "@jridgewell/trace-mapping";

/** The address the script is served at, which is of `PAGE_ORIGIN`. */
export const PAGE_ORIGIN = "https://studio.example";
export const SCRIPT_URL = `${PAGE_ORIGIN}/web/assets/index.web-abc.js`;

const INDEX_SOURCE = "../../src/index.ts";
const LOAD_SOURCE = "../../src/models/load.ts";
const RENDER_SOURCE =
  "../../node_modules/.pnpm/mithril@2.3.8/node_modules/mithril/render/render.js";
const BARE_SOURCE = "../../src/bare.ts";

function linesOf(name: string, count: number): string {
  return Array.from(
    { length: count },
    (_, index) => `${name} line ${index + 1}`,
  ).join("\n");
}

/** Where the script's positions are, as a stack names them (both from 1). */
export const POSITIONS = {
  /** In the dependency, at the call of the app's `main`. */
  callOfMain: { script: SCRIPT_URL, line: 1, column: 81 },
  /** In `main`, at the call of `loadEverything`. */
  callOfLoadEverything: { script: SCRIPT_URL, line: 1, column: 41 },
  /** In `loadEverything`, where it throws. */
  thrown: { script: SCRIPT_URL, line: 1, column: 11 },
  /** In `main`, a few characters past the call of `loadEverything`. */
  pastTheCall: { script: SCRIPT_URL, line: 1, column: 46 },
  /** In a source the map holds no text of. */
  inBareSource: { script: SCRIPT_URL, line: 1, column: 121 },
  /** On a line of the script the map says nothing of. */
  unmapped: { script: SCRIPT_URL, line: 7, column: 3 },
} as const;

/** The script's source map, as the JSON a build writes beside the script. */
export function scriptMapJson(): object {
  const map = new GenMapping({ file: "index.web-abc.js" });
  addMapping(map, {
    generated: { line: 1, column: 10 },
    source: LOAD_SOURCE,
    original: { line: 12, column: 4 },
  });
  addMapping(map, {
    generated: { line: 1, column: 40 },
    source: INDEX_SOURCE,
    original: { line: 3, column: 2 },
    name: "loadEverything",
  });
  addMapping(map, {
    generated: { line: 1, column: 80 },
    source: RENDER_SOURCE,
    original: { line: 5, column: 0 },
    name: "main",
  });
  addMapping(map, {
    generated: { line: 1, column: 120 },
    source: BARE_SOURCE,
    original: { line: 2, column: 0 },
  });
  setSourceContent(map, LOAD_SOURCE, linesOf("load", 30));
  setSourceContent(map, INDEX_SOURCE, linesOf("index", 9));
  setSourceContent(
    map,
    RENDER_SOURCE,
    ["short", "x".repeat(900), "short", "short", "the call", "after"].join(
      "\n",
    ),
  );
  return toEncodedMap(map);
}

export function scriptMap(): TraceMap {
  return new TraceMap(JSON.stringify(scriptMapJson()));
}
