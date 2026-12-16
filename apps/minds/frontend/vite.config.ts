import { defineConfig } from "vitest/config";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

// Builds the SPA bundle straight into the desktop client's static tree so
// Flask serves real built assets (there is no dev server / HMR in the loop;
// `pnpm dev` runs this same build in --watch mode). `manifest: true` emits
// .vite/manifest.json, which the Flask index route reads to resolve the
// hashed entry filenames.
export default defineConfig({
  // Flask serves the bundle under /_static/ui/, so asset URLs the build writes (the headline font's files) are
  // rooted there.
  base: "/_static/ui/",
  plugins: [tailwindcss()],
  // The embed contract and the service marks are bundled from the directory the backend serves them from, which
  // is outside this package; the tests load them through Vite's server, which serves nothing it was not told of.
  server: {
    fs: {
      allow: [
        __dirname,
        path.resolve(__dirname, "../imbue/minds/desktop_client/static"),
      ],
    },
  },
  build: {
    outDir: path.resolve(__dirname, "../imbue/minds/desktop_client/static/ui"),
    emptyOutDir: true,
    manifest: true,
    // The page resolves the frames of an error report from the map of its
    // own script, which the backend serves beside the script.
    sourcemap: true,
    // A service's mark is drawn as an <img>, and the page's policy names where images may come from, so a mark
    // stays a file the app serves and is never inlined into the bundle as a data: address.
    assetsInlineLimit: (filePath) =>
      filePath.includes("/service_icons/") ? false : undefined,
    rolldownOptions: {
      input: path.resolve(__dirname, "src/index.ts"),
    },
  },
  test: {
    // Dates the tests assert on are formatted in one zone, whichever the runner's is.
    env: { TZ: "UTC" },
  },
});
