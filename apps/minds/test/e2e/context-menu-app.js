// Minimal Electron entry for the context-menu e2e (context-menu.spec.js): it
// wires the shipped registerContextMenuFor onto a window, as electron/main.js's
// createBundle does. This exercises the real wiring + real Menu + real
// clipboard + a real cross-origin frame without booting the minds backend -- a
// dev-mode boot needs the snapshot-sandbox setup the Python CDP driver
// (e2e_workspace_runner.py) relies on, and the menu is per-window and
// page-independent, so fixture pages hit the identical code path.
//
// The top page holds two editable fields and a cross-origin frame (a second
// loopback port) whose page splits its right-clicks the way the template's
// element menu does where the desktop app draws a native menu: it leaves the
// ones on its field and its link alone, and handles the rest itself.
const http = require('http');
const { app, BrowserWindow, Menu, clipboard, nativeImage } = require('electron');
const { registerContextMenuFor } = require('../../electron/context-menu');

const COPY_TEXT = process.env.CTXMENU_COPY_TEXT || 'MIND205-copy-me';
const LINK_URL = process.env.CTXMENU_LINK_URL || 'https://example.com/ctxmenu-e2e';

const FRAME_HTML = `<!doctype html><html><body style="font:16px system-ui;padding:12px">
<input id="frame-field" value="typed in the frame" style="width:240px">
<a id="frame-link" href="${LINK_URL}">a plain link</a>
<p id="own-menu">The page draws its own menu here</p>
<script>
  document.addEventListener('contextmenu', (event) => {
    if (event.target.closest('input, a[href]') !== null) return;
    event.preventDefault();
    document.getElementById('own-menu').textContent = 'own menu opened';
  });
</script>
</body></html>`;

function serve(html) {
  return new Promise((resolve) => {
    const server = http.createServer((_request, response) => {
      response.writeHead(200, { 'content-type': 'text/html' });
      response.end(html);
    });
    server.listen(0, '127.0.0.1', () => resolve(server.address().port));
  });
}

Menu.setApplicationMenu(null);

app.whenReady().then(async () => {
  const framePort = await serve(FRAME_HTML);
  const topPort = await serve(
    '<!doctype html><html><body style="font:16px system-ui;padding:20px">' +
      `<label>src <input id="src" value="${COPY_TEXT}" style="width:320px"></label>` +
      '<label>dst <input id="dst" value="" style="width:320px"></label>' +
      `<iframe id="page" src="http://127.0.0.1:${framePort}/" width="560" height="160"></iframe>` +
      '</body></html>',
  );
  const win = new BrowserWindow({ width: 680, height: 420, show: true });
  registerContextMenuFor(win, win.webContents, {
    Menu,
    clipboard,
    createMenuSymbol: (name) => nativeImage.createMenuSymbol(name),
    platform: process.platform,
    showsInspectElement: true,
  });
  await win.loadURL(`http://127.0.0.1:${topPort}/`);
});
