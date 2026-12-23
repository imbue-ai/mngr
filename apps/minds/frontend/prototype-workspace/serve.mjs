#!/usr/bin/env node
// Serve a built prototype the way the prototype's dev server does, with
// nothing but Node. `pnpm build:prototype` copies this file into
// dist-prototype/, and it serves the directory it sits in, so the bundle can
// be copied anywhere that has Node (a Studio workspace, for one) and run.
//
//   node serve.mjs                    # http://127.0.0.1:5181
//   PROTOTYPE_PORT=8085 node serve.mjs
//
// A file of the bundle is served as is. A workspace's frame gets the bundle's
// stand-in page, and every other address with no file extension gets the
// app's page, so a reload of any of the app's routes boots the prototype again.

import { createReadStream } from "node:fs";
import { stat } from "node:fs/promises";
import { createServer } from "node:http";
import { dirname, extname, join, normalize, sep } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = dirname(fileURLToPath(import.meta.url));
const PAGE = join(ROOT, "index.html");
const WORKSPACE_FRAME_PAGE = join(ROOT, "workspace-frame.html");
// What a workspace's frame loads; vite.prototype.config.ts answers the same
// addresses with the same page.
const WORKSPACE_FRAME_PREFIXES = ["/forward-bridge", "/goto/"];
const PORT = Number(process.env.PROTOTYPE_PORT ?? "5181");
const HOST = process.env.PROTOTYPE_HOST ?? "127.0.0.1";

const CONTENT_TYPES = {
  ".css": "text/css; charset=utf-8",
  ".html": "text/html; charset=utf-8",
  ".ico": "image/x-icon",
  ".jpg": "image/jpeg",
  ".js": "text/javascript; charset=utf-8",
  ".json": "application/json",
  ".png": "image/png",
  ".svg": "image/svg+xml",
  ".ttf": "font/ttf",
  ".wasm": "application/wasm",
  ".webp": "image/webp",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
};

/** The bundle's file at this address, or null when there is none. */
async function bundleFileAt(pathname) {
  const candidate = normalize(join(ROOT, decodeURIComponent(pathname)));
  if (!candidate.startsWith(ROOT + sep)) return null;
  const info = await stat(candidate).catch(() => null);
  return info !== null && info.isFile() ? candidate : null;
}

function send(response, filePath) {
  const isHashedAsset = filePath.startsWith(join(ROOT, "assets") + sep);
  response.writeHead(200, {
    "Content-Type": CONTENT_TYPES[extname(filePath)] ?? "application/octet-stream",
    "Cache-Control": isHashedAsset ? "public, max-age=31536000, immutable" : "no-cache",
  });
  createReadStream(filePath).pipe(response);
}

const server = createServer(async (request, response) => {
  if (request.method !== "GET" && request.method !== "HEAD") {
    response.writeHead(405, { Allow: "GET, HEAD" }).end();
    return;
  }
  const { pathname } = new URL(request.url ?? "/", "http://prototype");
  if (WORKSPACE_FRAME_PREFIXES.some((prefix) => pathname.startsWith(prefix))) {
    send(response, WORKSPACE_FRAME_PAGE);
    return;
  }
  const file = await bundleFileAt(pathname);
  if (file !== null) {
    send(response, file);
  } else if (extname(pathname) === "") {
    send(response, PAGE);
  } else {
    response.writeHead(404).end();
  }
});

server.listen(PORT, HOST, () => {
  console.log(`Serving the outer app prototype at http://${HOST}:${PORT}/`);
});
