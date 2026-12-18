'use strict';

// The desktop client's right-click (context) menu: one native menu for every
// right-click a page leaves alone, in any frame of a window, the chrome page's
// and the workspace's alike, built from what Chromium says of the right-click.
// It carries the system's items alone. Kept free of any `electron` import so it
// can be unit-tested under plain node (see ../test/unit/context-menu.test.js);
// main.js injects Electron's Menu, clipboard, and menu symbols.
//
// A workspace page running the template's element menu draws its own menu for
// most right-clicks and, told `drawsContextMenus` through the embed contract's
// embedder-capabilities, leaves this one those a native menu answers better.

const MAX_SPELLING_SUGGESTIONS = 5;
/** How much of the selection the Look Up row quotes. */
const MAX_QUOTED_SELECTION_LENGTH = 24;

/**
 * At most `count` of the text's characters, counted by code point so an emoji at the cut is not split into a lone
 * surrogate. Reads no further than the cut, since the text may be a selection of any length.
 */
function firstCodePoints(text, count) {
  let end = 0;
  let taken = 0;
  for (const codePoint of text) {
    if (taken === count) break;
    end += codePoint.length;
    taken += 1;
  }
  return text.slice(0, end);
}

/** The groups in order with one separator between each pair of non-empty ones. */
function joinGroups(groups) {
  const template = [];
  for (const group of groups) {
    if (group.length === 0) continue;
    if (template.length > 0) template.push({ type: 'separator' });
    template.push(...group);
  }
  return template;
}

/** The text on one line (a menu item's title shows a newline as a line break), cut short, in curly quotes. */
function quoted(text) {
  const line = text.replace(/\s+/g, ' ');
  const cut = firstCodePoints(line, MAX_QUOTED_SELECTION_LENGTH);
  return `“${cut === line ? line : `${cut.trimEnd()}…`}”`;
}

/**
 * The context-menu template for a right-click, from the Chromium
 * `context-menu` event params; empty when the right-click has nothing to
 * offer. An item that acts calls into `actions`, which registerContextMenuFor
 * binds to the window's web contents; a role item is run by Electron itself.
 *
 * @param {object} params  Electron 'context-menu' event params.
 * @param {{platform: string, showsInspectElement: boolean, canCopyImage: boolean, actions: object}} context
 * @returns {Array<object>}  A template for Menu.buildFromTemplate.
 */
function buildContextMenuTemplate(params, { platform, showsInspectElement, canCopyImage, actions }) {
  const p = params || {};
  const isMac = platform === 'darwin';
  // A right-click on a link selects the link's text on macOS; the menu is the link's, not that selection's.
  const isLinkMenu = linkURLOf(p) !== '' && !p.isEditable;
  const selection = !isLinkMenu && typeof p.selectionText === 'string' ? p.selectionText.trim() : '';

  const withSymbol = (item, symbol) => {
    const icon = actions.menuSymbol(symbol);
    return icon === null ? item : { ...item, icon };
  };

  const lookUp = isMac && selection !== '' ? [{ label: `Look Up ${quoted(selection)}`, click: () => actions.lookUp() }] : [];
  const inspect = showsInspectElement ? [{ label: 'Inspect Element', click: () => actions.inspectAt(p.x, p.y) }] : [];

  return joinGroups([
    spellingItems(p, actions),
    lookUp,
    isLinkMenu ? [] : editItems(p, selection),
    linkAndImageItems(p, canCopyImage, actions),
    isMac ? macSystemItems(p, selection, withSymbol) : [],
    inspect,
  ]);
}

function linkURLOf(p) {
  return typeof p.linkURL === 'string' ? p.linkURL : '';
}

function imageURLOf(p) {
  return p.mediaType === 'image' && typeof p.srcURL === 'string' ? p.srcURL : '';
}

function spellingItems(p, actions) {
  if (typeof p.misspelledWord !== 'string' || p.misspelledWord === '') return [];
  const word = p.misspelledWord;
  const suggestions = (p.dictionarySuggestions || []).slice(0, MAX_SPELLING_SUGGESTIONS);
  const items = suggestions.map((suggestion) => ({ label: suggestion, click: () => actions.replaceMisspelling(suggestion) }));
  if (suggestions.length === 0) items.push({ label: 'No Guesses Found', enabled: false });
  items.push({ label: 'Add to Dictionary', click: () => actions.addToDictionary(word) });
  return items;
}

function editItems(p, selection) {
  const editFlags = p.editFlags || {};
  if (p.isEditable) {
    return [
      { role: 'cut', enabled: !!editFlags.canCut },
      { role: 'copy', enabled: !!editFlags.canCopy },
      { role: 'paste', enabled: !!editFlags.canPaste },
      { type: 'separator' },
      { role: 'selectAll', enabled: !!editFlags.canSelectAll },
    ];
  }
  if (!!editFlags.canCopy || selection !== '') return [{ role: 'copy', enabled: true }];
  return [];
}

function linkAndImageItems(p, canCopyImage, actions) {
  const items = [];
  const linkURL = linkURLOf(p);
  if (linkURL !== '') items.push({ label: 'Copy Link', click: () => actions.copyText(linkURL) });
  const imageURL = imageURLOf(p);
  if (imageURL !== '') {
    if (canCopyImage) items.push({ label: 'Copy Image', click: () => actions.copyImageAt(p.x, p.y) });
    items.push({ label: 'Copy Image Address', click: () => actions.copyText(imageURL) });
  }
  return items;
}

/** Share (the link, else the selection, else the image), and Speech and Services for a selection. */
function macSystemItems(p, selection, withSymbol) {
  const items = [];
  const linkURL = linkURLOf(p);
  const imageURL = imageURLOf(p);
  let sharingItem = null;
  if (linkURL !== '') sharingItem = { urls: [linkURL] };
  else if (selection !== '') sharingItem = { texts: [selection] };
  else if (imageURL !== '') sharingItem = { urls: [imageURL] };
  if (sharingItem !== null) items.push(withSymbol({ role: 'shareMenu', sharingItem }, 'square.and.arrow.up'));
  if (selection !== '') {
    items.push(
      withSymbol({ label: 'Speech', submenu: [{ role: 'startSpeaking' }, { role: 'stopSpeaking' }] }, 'text.bubble'),
      { role: 'services' },
    );
  }
  return items;
}

/**
 * Whether a `context-menu` event came from the window's main frame. Chromium
 * names the frame in `params.frame`; an event that names none counts as the
 * main frame's.
 */
function isMainFrameEvent(params, wc) {
  const frame = params && params.frame;
  return !frame || !wc.mainFrame || frame === wc.mainFrame;
}

/**
 * Wire the right-click (context) menu onto a window's web contents: on each
 * `context-menu` event, build the template with {@link buildContextMenuTemplate}
 * and pop a native menu over the window when it has any items.
 *
 * @param {{isDestroyed: () => boolean}} win  The BrowserWindow the menu pops over.
 * @param {object} wc  `win`'s webContents.
 * @param {{Menu: object, clipboard: object, createMenuSymbol: (name: string) => object, platform: string, showsInspectElement: boolean}} deps
 */
function registerContextMenuFor(win, wc, deps) {
  wc.on('context-menu', (_event, params) => {
    if (win.isDestroyed() || wc.isDestroyed()) return;
    const actions = {
      replaceMisspelling: (word) => wc.replaceMisspelling(word),
      addToDictionary: (word) => wc.session.addWordToSpellCheckerDictionary(word),
      lookUp: () => wc.showDefinitionForSelection(),
      copyText: (text) => {
        deps.clipboard
          .writeText(text)
          .catch((err) => console.warn('[context-menu] could not copy to the clipboard:', err && err.message));
      },
      copyImageAt: (x, y) => wc.copyImageAt(x, y),
      inspectAt: (x, y) => wc.inspectElement(x, y),
      menuSymbol: (name) => {
        const image = deps.createMenuSymbol(name);
        return image.isEmpty() ? null : image;
      },
    };
    const template = buildContextMenuTemplate(params, {
      platform: deps.platform,
      showsInspectElement: deps.showsInspectElement,
      // webContents.copyImageAt looks for the image in the main frame, which cannot see into a frame of another
      // process (the workspace's), and Electron has no per-frame equivalent.
      canCopyImage: isMainFrameEvent(params, wc),
      actions,
    });
    if (template.length === 0) return;
    deps.Menu.buildFromTemplate(template).popup({ window: win });
  });
}

module.exports = { buildContextMenuTemplate, registerContextMenuFor };
