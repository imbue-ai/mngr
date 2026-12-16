import { defineConfig } from "vite";
import type { Plugin } from "vite";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

// The web build: the same entry as the desktop's, built a second time for a
// page the connector serves. The connector serves this directory's
// `index.html` for every path under the base and the assets beside it
// (`web_build_page` in apps/remote_service_connector), and inlines no state.

// The connector's routes for the page are under the same base
// (`_WEB_BUILD_BASE_PATH` in its accounts_web.py), so the two move together.
const ROUTE_PREFIX = "/web";

const PLATFORM_CURRENT = path.resolve(__dirname, "src/platform/current.ts");
const PLATFORM_CURRENT_WEB = path.resolve(
  __dirname,
  "src/platform/current.web.ts",
);
const PAGE_SOURCE = "index.web.html";

/** Resolve the module that names the running app's adapter to the web's, so
 * that this build carries the web adapter and never the desktop's. */
function webPlatformAdapter(): Plugin {
  return {
    name: "minds-web-platform-adapter",
    enforce: "pre",
    async resolveId(source, importer, options) {
      const resolved = await this.resolve(source, importer, {
        ...options,
        skipSelf: true,
      });
      return resolved !== null && resolved.id === PLATFORM_CURRENT
        ? PLATFORM_CURRENT_WEB
        : null;
    },
  };
}

/** The connector serves `index.html`; the page's source has a name of its
 * own beside the desktop's dev-server page. */
function pageNamedIndex(): Plugin {
  return {
    name: "minds-web-page-named-index",
    enforce: "post",
    generateBundle(_options, bundle) {
      const page = bundle[PAGE_SOURCE];
      if (page !== undefined) page.fileName = "index.html";
    },
  };
}

export default defineConfig({
  base: `${ROUTE_PREFIX}/`,
  plugins: [webPlatformAdapter(), tailwindcss(), pageNamedIndex()],
  define: {
    // The deploy this page is built for, which the deploy step names. The
    // tab compares it with the connector's to offer a reload.
    __MINDS_DEPLOY_ID__: JSON.stringify(process.env.MINDS_DEPLOY_ID ?? "dev"),
    __MINDS_ROUTE_PREFIX__: JSON.stringify(ROUTE_PREFIX),
    // Where the page reports its errors to: the Sentry project and
    // environment of the tier the deploy step builds for. A build made any
    // other way names neither, and reports nothing.
    __MINDS_ERROR_REPORT_DSN__: JSON.stringify(
      process.env.MINDS_WEB_ERROR_REPORT_DSN ?? "",
    ),
    __MINDS_ERROR_REPORT_ENVIRONMENT__: JSON.stringify(
      process.env.MINDS_WEB_ERROR_REPORT_ENVIRONMENT ?? "",
    ),
  },
  build: {
    outDir: path.resolve(__dirname, "dist-web"),
    emptyOutDir: true,
    // The page resolves the frames of an error report from the map of its
    // own script, which the connector serves beside the script.
    sourcemap: true,
    // A service's mark is drawn as an <img>, and the page's policy names where images may come from, so a mark
    // stays a file the connector serves and is never inlined into the bundle as a data: address.
    assetsInlineLimit: (filePath) =>
      filePath.includes("/service_icons/") ? false : undefined,
    rolldownOptions: {
      input: path.resolve(__dirname, PAGE_SOURCE),
    },
  },
});
