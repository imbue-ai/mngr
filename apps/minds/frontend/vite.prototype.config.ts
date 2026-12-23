import { defineConfig } from "vite";
import type { Plugin } from "vite";
import tailwindcss from "@tailwindcss/vite";
import path from "path";

// The prototype: the desktop app's front end over a fake backend, served by
// Vite's dev server so a change to a view or to style.css shows at once.
// Every state of the outer app is a scenario in
// src/platform/prototype/scenarios.ts, chosen from the picker over the page.
// Run it with `pnpm prototype` and open the address it prints.

const PLATFORM_CURRENT = path.resolve(__dirname, "src/platform/current.ts");
const PLATFORM_CURRENT_PROTOTYPE = path.resolve(
  __dirname,
  "src/platform/current.prototype.ts",
);

/** Resolve the module that names the running app's adapter to the
 * prototype's, as vite.web.config.ts does for the web build. */
function prototypePlatformAdapter(): Plugin {
  return {
    name: "minds-prototype-platform-adapter",
    enforce: "pre",
    async resolveId(source, importer, options) {
      const resolved = await this.resolve(source, importer, {
        ...options,
        skipSelf: true,
      });
      return resolved !== null && resolved.id === PLATFORM_CURRENT
        ? PLATFORM_CURRENT_PROTOTYPE
        : null;
    },
  };
}

// What a workspace's frame shows: the workspace itself is not part of the
// outer app, so a plain stand-in keeps the frame from loading the app again.
const WORKSPACE_FRAME_PLACEHOLDER = `<!doctype html><html><body style="margin:0;height:100vh;display:grid;place-items:center;background:#f4f1ea;color:#8a8378;font:14px system-ui">The workspace's own content goes here</body></html>`;
const WORKSPACE_FRAME_PREFIXES = ["/forward-bridge", "/goto/"];

/** Serve the prototype's page for every address, so a reload of any route
 * (the app's addresses are paths) boots the prototype again. */
function servePageForEveryRoute(): Plugin {
  return {
    name: "minds-prototype-page-for-every-route",
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const url = request.url ?? "/";
        if (WORKSPACE_FRAME_PREFIXES.some((prefix) => url.startsWith(prefix))) {
          response.setHeader("Content-Type", "text/html");
          response.end(WORKSPACE_FRAME_PLACEHOLDER);
          return;
        }
        const isPageAddress =
          request.headers.accept?.includes("text/html") === true &&
          !url.startsWith("/@") &&
          !url.startsWith("/src/") &&
          !url.startsWith("/node_modules/");
        if (isPageAddress) request.url = "/index.prototype.html";
        next();
      });
    },
  };
}

export default defineConfig({
  plugins: [prototypePlatformAdapter(), servePageForEveryRoute(), tailwindcss()],
  server: {
    port: 5180,
    fs: {
      allow: [
        __dirname,
        path.resolve(__dirname, "../imbue/minds/desktop_client/static"),
      ],
    },
  },
  build: { target: "es2022" },
});
