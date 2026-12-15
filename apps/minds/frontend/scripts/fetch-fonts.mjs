// Fetches the brand fonts Imbue Studio's pages use into src/fonts/ and writes
// src/fonts.css, their @font-face rules (scripts/brand-fonts.mjs says where
// they come from and why neither is checked in).
//
// A failure exits non-zero, failing the build. With STUDIO_FONTS_OPTIONAL=1
// it warns instead and writes a fonts.css with no rules: the pages fall back
// to the system fonts.
//
//   node scripts/fetch-fonts.mjs

import path from "node:path";
import { fileURLToPath } from "node:url";

import { BRAND_FONT_FACES, fetchBrandFonts } from "./brand-fonts.mjs";

const SRC_DIR = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "src",
);

// Diatype for everything read, Diatype Mono for literal text, Diatype
// Semi-Mono for the buttons that match the workspace's, and Caslon Ionic for
// the first run's headline.
await fetchBrandFonts({
  faces: [
    BRAND_FONT_FACES.diatypeRegular,
    BRAND_FONT_FACES.diatypeMedium,
    BRAND_FONT_FACES.diatypeBold,
    BRAND_FONT_FACES.diatypeMonoRegular,
    BRAND_FONT_FACES.diatypeMonoMedium,
    BRAND_FONT_FACES.diatypeSemiMonoMedium,
    BRAND_FONT_FACES.caslonIonicRegular,
  ],
  fontsDir: path.join(SRC_DIR, "fonts"),
  cssPath: path.join(SRC_DIR, "fonts.css"),
  optionalEnvVar: "STUDIO_FONTS_OPTIONAL",
});
