// What a source map says of the frames of a stack, over a map made for the test.

import { describe, expect, it } from "vitest";
import { CONTEXT_LINE_LIMIT, resolveStack, sourcePathOf } from "./frames";
import { POSITIONS, SCRIPT_URL, scriptMap } from "./frames.testing";

const map = scriptMap();
const mapOf = (script: string) => (script === SCRIPT_URL ? map : null);

describe("sourcePathOf", () => {
  it("cuts the path of the app's own source to begin at src/", () => {
    expect(sourcePathOf("../../src/index.ts")).toEqual({
      path: "src/index.ts",
      isApp: true,
    });
    expect(
      sourcePathOf("../../../../../../../frontend/src/platform/web/deploy.ts"),
    ).toEqual({ path: "src/platform/web/deploy.ts", isApp: true });
  });

  it("cuts the path of a dependency's source to begin at its package, and marks it as not the app's own", () => {
    expect(
      sourcePathOf(
        "../../node_modules/.pnpm/mithril@2.3.8/node_modules/mithril/render/vnode.js",
      ),
    ).toEqual({ path: "node_modules/mithril/render/vnode.js", isApp: false });
  });

  it("keeps any other path, without the way up it begins with", () => {
    expect(sourcePathOf("../../embed_contract.js")).toEqual({
      path: "embed_contract.js",
      isApp: true,
    });
    expect(sourcePathOf("virtual:module")).toEqual({
      path: "virtual:module",
      isApp: true,
    });
  });
});

describe("resolveStack", () => {
  it("names each frame's source, position and surrounding lines, the outermost frame first", () => {
    const [outer, middle, inner] = resolveStack(mapOf, [
      POSITIONS.callOfMain,
      POSITIONS.callOfLoadEverything,
      POSITIONS.thrown,
    ]);

    expect(inner).toEqual({
      module: "src/models/load.ts",
      line: 12,
      column: 5,
      isApp: true,
      functionName: "loadEverything",
      preContext: [7, 8, 9, 10, 11].map((line) => `load line ${line}`),
      contextLine: "load line 12",
      postContext: [13, 14, 15, 16, 17].map((line) => `load line ${line}`),
    });
    expect(middle).toMatchObject({
      module: "src/index.ts",
      line: 3,
      column: 3,
      isApp: true,
      functionName: "main",
      // The file's first lines have fewer lines before them.
      preContext: ["index line 1", "index line 2"],
      contextLine: "index line 3",
    });
    expect(outer).toMatchObject({
      module: "node_modules/mithril/render/render.js",
      line: 5,
      column: 1,
      isApp: false,
      // Nothing of the page called it.
      functionName: null,
      contextLine: "the call",
      postContext: ["after"],
    });
  });

  it("names a frame's function only from a name the map holds for exactly where it was called", () => {
    const [, inner] = resolveStack(mapOf, [
      POSITIONS.pastTheCall,
      POSITIONS.thrown,
    ]);

    expect(inner?.functionName).toBeNull();
    expect(inner?.module).toBe("src/models/load.ts");
  });

  it("answers nothing for a frame that is no position in a script, and names no function called from it", () => {
    const [outer, native, inner] = resolveStack(mapOf, [
      POSITIONS.callOfLoadEverything,
      null,
      POSITIONS.thrown,
    ]);

    expect(outer?.module).toBe("src/index.ts");
    expect(native).toBeNull();
    expect(inner?.functionName).toBeNull();
  });

  it("answers nothing for a frame whose script has no map, or whose position the map says nothing of", () => {
    expect(
      resolveStack(mapOf, [
        {
          script: "https://studio.example/web/assets/other.js",
          line: 1,
          column: 11,
        },
        POSITIONS.unmapped,
      ]),
    ).toEqual([null, null]);
  });

  it("cuts a long line of source, and gives no lines for a source the map holds no text of", () => {
    const [outer] = resolveStack(mapOf, [POSITIONS.callOfMain]);
    const [bare] = resolveStack(mapOf, [POSITIONS.inBareSource]);

    expect(outer?.preContext).toEqual([
      "short",
      "x".repeat(CONTEXT_LINE_LIMIT),
      "short",
      "short",
    ]);
    expect(bare).toMatchObject({
      module: "src/bare.ts",
      line: 2,
      preContext: [],
      contextLine: null,
      postContext: [],
    });
  });
});
