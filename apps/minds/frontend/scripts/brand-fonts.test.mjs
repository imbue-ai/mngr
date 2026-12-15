import { createHash } from "node:crypto";
import { mkdtemp, readdir, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { BRAND_FONT_FACES, fetchBrandFonts } from "./brand-fonts.mjs";

const OPTIONAL_ENV_VAR = "BRAND_FONTS_TEST_OPTIONAL";
const FONT_BYTES = Buffer.from("wOF2 a font's bytes");

function faceOf(bytes) {
  return {
    family: "Test Face",
    weight: "400",
    style: "normal",
    directory: "TestFace",
    file: "TestFace-Regular.woff2",
    sha256: createHash("sha256").update(bytes).digest("hex"),
  };
}

class ExitError extends Error {}

describe("fetchBrandFonts", () => {
  let directory;
  let fontsDir;
  let cssPath;
  let fetchMock;

  beforeEach(async () => {
    directory = await mkdtemp(path.join(tmpdir(), "brand-fonts-"));
    fontsDir = path.join(directory, "fonts");
    cssPath = path.join(directory, "fonts.css");
    fetchMock = vi.fn(async () => new Response(FONT_BYTES));
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(console, "log").mockImplementation(() => {});
    vi.spyOn(console, "warn").mockImplementation(() => {});
    vi.spyOn(console, "error").mockImplementation(() => {});
    vi.spyOn(process, "exit").mockImplementation(() => {
      throw new ExitError();
    });
  });

  afterEach(async () => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    await rm(directory, { recursive: true, force: true });
  });

  function run(face) {
    return fetchBrandFonts({
      faces: [face],
      fontsDir,
      cssPath,
      optionalEnvVar: OPTIONAL_ENV_VAR,
    });
  }

  it("keeps a file whose hash is the pinned one and writes its rule", async () => {
    const face = faceOf(FONT_BYTES);

    await run(face);

    expect(fetchMock.mock.calls[0][0]).toBe(
      "https://imbue.com/fonts/TestFace/TestFace-Regular.woff2",
    );
    expect(await readFile(path.join(fontsDir, face.file))).toEqual(FONT_BYTES);
    const css = await readFile(cssPath, "utf-8");
    expect(css).toContain('font-family: "Test Face";');
    expect(css).toContain(
      'src: url("./fonts/TestFace-Regular.woff2") format("woff2");',
    );
  });

  it("does not fetch a file it already holds", async () => {
    const face = faceOf(FONT_BYTES);
    await run(face);
    fetchMock.mockClear();

    await run(face);

    expect(fetchMock).not.toHaveBeenCalled();
    expect(await readFile(cssPath, "utf-8")).toContain("@font-face");
  });

  it("fails the build on a file whose hash is not the pinned one, and keeps none of it", async () => {
    const face = faceOf(Buffer.from("another file"));

    await expect(run(face)).rejects.toBeInstanceOf(ExitError);

    expect(process.exit).toHaveBeenCalledWith(1);
    expect(await readdir(fontsDir)).toEqual([]);
  });

  it("writes no rules instead of failing when the build may go on without the fonts", async () => {
    vi.stubEnv(OPTIONAL_ENV_VAR, "1");
    fetchMock.mockImplementation(async () => {
      throw new Error("offline");
    });

    await run(faceOf(FONT_BYTES));

    expect(process.exit).not.toHaveBeenCalled();
    expect(await readFile(cssPath, "utf-8")).not.toContain("@font-face");
  });
});

describe("BRAND_FONT_FACES", () => {
  it("names each file once, with a sha256 pinned", () => {
    const faces = Object.values(BRAND_FONT_FACES);
    expect(new Set(faces.map((face) => face.file)).size).toBe(faces.length);
    for (const face of faces) expect(face.sha256).toMatch(/^[0-9a-f]{64}$/);
  });
});
