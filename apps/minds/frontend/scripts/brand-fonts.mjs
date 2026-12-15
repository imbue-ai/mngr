// The brand fonts, and how a front end's build fetches the ones it uses.
//
// The fonts are licensed and kept out of the repo. imbue.com keeps each at a
// fixed address under /fonts/, the ones it has for other sites to load (its
// own pages use content-hashed names that move when a file is updated). A
// build downloads what it lacks, checks each file against the sha256 pinned
// here, and writes the @font-face rules beside them; both are gitignored.
//
// default-workspace-template's
// system/libs/workspace_themes/src/workspace_themes/fonts.py (DIATYPE_FILES)
// fetches the same Diatype files: a change to one table is worth checking
// against the other.

import { createHash } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";

const SOURCE_URL = "https://imbue.com/fonts";
// Sent instead of Node's default, and nothing else that names a person or project.
const USER_AGENT = "brand-fonts-build";
const TIMEOUT_MS = 15_000;
const ATTEMPTS = 2;

// Each face imbue.com serves that a front end here uses. imbue.com has no
// Diatype Mono Bold, so Mono Medium answers for weights 500 to 700; Diatype
// has no SemiBold, so Bold answers for 600 and 700. `directory` is the
// family's directory under SOURCE_URL, where the file keeps its name.
export const BRAND_FONT_FACES = {
  diatypeRegular: {
    family: "ABC Diatype",
    weight: "400",
    style: "normal",
    directory: "ABCDiatype",
    file: "ABCDiatype-Regular.woff2",
    sha256: "073fd5e0749599f44feab52ee496a89df18dd42a3312083051a420686786c76a",
  },
  diatypeMedium: {
    family: "ABC Diatype",
    weight: "500",
    style: "normal",
    directory: "ABCDiatype",
    file: "ABCDiatype-Medium.woff2",
    sha256: "d67f51e1b70e2d98592b06e2370f37f234d9f99dc76e9a0fd66d694ad5f86b71",
  },
  diatypeBold: {
    family: "ABC Diatype",
    weight: "600 700",
    style: "normal",
    directory: "ABCDiatype",
    file: "ABCDiatype-Bold.woff2",
    sha256: "99ca97211bfabafb28498dd4d8260fc384bd8f9dd8cbf9890d4fceba2910cbbd",
  },
  diatypeMonoRegular: {
    family: "ABC Diatype Mono",
    weight: "400",
    style: "normal",
    directory: "ABCDiatypeMono",
    file: "ABCDiatypeMono-Regular.woff2",
    sha256: "fac723f63582291a12f67e3834668942c0ff477515b820cdba4975172586ae70",
  },
  diatypeMonoMedium: {
    family: "ABC Diatype Mono",
    weight: "500 700",
    style: "normal",
    directory: "ABCDiatypeMono",
    file: "ABCDiatypeMono-Medium.woff2",
    sha256: "309879d317c033cc1f0a877ad93f33332a6fe6d3432b350f99fb59c6f9c3e515",
  },
  diatypeSemiMonoMedium: {
    family: "ABC Diatype Semi-Mono",
    weight: "500",
    style: "normal",
    directory: "ABCDiatypeSemi-Mono",
    file: "ABCDiatypeSemi-Mono-Medium.woff2",
    sha256: "39bc0e198d70289caa4251b044fdeff2491f51e1fab717855bb3bda017fa4dd4",
  },
  diatypeSemiMonoBold: {
    family: "ABC Diatype Semi-Mono",
    weight: "700",
    style: "normal",
    directory: "ABCDiatypeSemi-Mono",
    file: "ABCDiatypeSemi-Mono-Bold.woff2",
    sha256: "b26bcc9835e045fe839b99b55fa82685fa2c0767b532e6cf140c8883d3426cf8",
  },
  caslonIonicRegular: {
    family: "Caslon Ionic",
    weight: "400",
    style: "normal",
    directory: "CaslonIonic",
    file: "CaslonIonic-Regular.woff2",
    sha256: "1e7e312f6e0849e682d586213f2c72b8dea1990ed4e1f9df60e37fe2f3a37bba",
  },
};

function sha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

async function isPresent(fontsDir, face) {
  try {
    return (
      sha256(await readFile(path.join(fontsDir, face.file))) === face.sha256
    );
  } catch {
    return false;
  }
}

async function download(fontsDir, face) {
  const url = `${SOURCE_URL}/${face.directory}/${face.file}`;
  let lastError = null;
  for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
    try {
      const response = await fetch(url, {
        headers: { "User-Agent": USER_AGENT },
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const bytes = Buffer.from(await response.arrayBuffer());
      const actual = sha256(bytes);
      if (actual !== face.sha256)
        throw new Error(`sha256 ${actual}, expected ${face.sha256}`);
      await writeFile(path.join(fontsDir, face.file), bytes);
      return;
    } catch (error) {
      lastError = error;
    }
  }
  throw new Error(
    `${face.family} ${face.weight} from ${url}: ${lastError?.message ?? lastError}`,
  );
}

function fontFaceRules(faces, fontsUrl) {
  return faces
    .map(
      (face) =>
        `@font-face {\n` +
        `  font-family: "${face.family}";\n` +
        `  src: url("${fontsUrl}/${face.file}") format("woff2");\n` +
        `  font-weight: ${face.weight};\n` +
        `  font-style: ${face.style};\n` +
        `  font-display: swap;\n` +
        `}\n`,
    )
    .join("\n");
}

/**
 * Fetch `faces` into `fontsDir` and write their @font-face rules to `cssPath`,
 * which sits in the directory that holds `fontsDir`.
 *
 * A failure exits non-zero, failing the build. With `optionalEnvVar` set to 1
 * in the environment it warns instead and writes a `cssPath` with no rules:
 * the pages fall back to the system fonts.
 */
export async function fetchBrandFonts({
  faces,
  fontsDir,
  cssPath,
  optionalEnvVar,
}) {
  const fontsUrl = `./${path.relative(path.dirname(cssPath), fontsDir)}`;
  const header = `/* Written by scripts/${path.basename(process.argv[1])}; not checked in. */\n`;
  await mkdir(fontsDir, { recursive: true });
  const missing = [];
  for (const face of faces) {
    if (!(await isPresent(fontsDir, face))) missing.push(face);
  }
  const failures = [];
  await Promise.all(
    missing.map((face) =>
      download(fontsDir, face).catch((error) => {
        failures.push(error.message);
      }),
    ),
  );
  if (failures.length === 0) {
    await writeFile(cssPath, header + "\n" + fontFaceRules(faces, fontsUrl));
    console.log(
      `fetch-fonts: ${faces.length} brand fonts ready (${missing.length} downloaded).`,
    );
    return;
  }
  const report = failures.map((failure) => `  ${failure}`).join("\n");
  if (process.env[optionalEnvVar] !== "1") {
    console.error(
      `fetch-fonts: could not fetch the brand fonts:\n${report}\n` +
        `The build needs https://imbue.com reachable. Set ${optionalEnvVar}=1 to build without them ` +
        "(the pages fall back to the system fonts).",
    );
    process.exit(1);
  }
  await writeFile(
    cssPath,
    header +
      `/* The brand fonts could not be fetched (${optionalEnvVar}=1): no rules. */\n`,
  );
  console.warn(
    `fetch-fonts: warning: building without the brand fonts (${optionalEnvVar}=1):\n${report}`,
  );
}
