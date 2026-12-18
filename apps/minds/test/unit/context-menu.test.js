// Unit tests for the right-click (context) menu.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)
//
// buildContextMenuTemplate is the pure half of the feature (which items, in
// what order, greyed how, doing what); registerContextMenuFor is the wiring,
// driven here over fake Electron pieces. The real Electron round trip (native
// popup, clipboard, a cross-origin frame's right-clicks) is covered by
// test/e2e/context-menu.spec.js.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { buildContextMenuTemplate, registerContextMenuFor } = require('../../electron/context-menu');

function recordingActions({ unknownSymbols = [] } = {}) {
  const calls = [];
  const record = (name) => (...args) => calls.push([name, ...args]);
  return {
    calls,
    actions: {
      replaceMisspelling: record('replaceMisspelling'),
      addToDictionary: record('addToDictionary'),
      lookUp: record('lookUp'),
      copyText: record('copyText'),
      copyImageAt: record('copyImageAt'),
      inspectAt: record('inspectAt'),
      menuSymbol: (name) => (unknownSymbols.includes(name) ? null : `icon:${name}`),
    },
  };
}

/** One line per item: a role, a label, or a separator, with its enabled state and icon when set. */
function itemLines(template) {
  return template.map((item) => {
    if (item.type === 'separator') return '---';
    let line = item.role ? `role:${item.role}` : item.label;
    if (item.enabled === false) line += ' (disabled)';
    if (item.icon) line += ` [${item.icon}]`;
    return line;
  });
}

function itemLabelled(template, label) {
  const found = template.find((item) => item.label === label);
  if (found === undefined) throw new Error(`no item labelled ${label}`);
  return found;
}

const EDIT_FLAGS_ALL = { canCut: true, canCopy: true, canPaste: true, canSelectAll: true };

/** The template for a right-click, and the actions its items called. */
function templateFor(params, { platform = 'linux', showsInspectElement = true, canCopyImage = true, unknownSymbols = [] } = {}) {
  const { actions, calls } = recordingActions({ unknownSymbols });
  return { template: buildContextMenuTemplate(params, { platform, showsInspectElement, canCopyImage, actions }), calls };
}

test('an editable field off macOS: the edit roles greyed per the edit flags, then Inspect Element', () => {
  const { template } = templateFor({ isEditable: true, selectionText: '', editFlags: { canPaste: true, canSelectAll: true } });
  assert.deepEqual(itemLines(template), [
    'role:cut (disabled)',
    'role:copy (disabled)',
    'role:paste',
    '---',
    'role:selectAll',
    '---',
    'Inspect Element',
  ]);
});

test('selected text on macOS: Look Up quoting it on one line, Copy, then Share, Speech, and Services with their icons', () => {
  const { template, calls } = templateFor(
    { isEditable: false, selectionText: '  a selection\n\tlong enough to be cut short  ', editFlags: { canCopy: true } },
    { platform: 'darwin' },
  );
  assert.deepEqual(itemLines(template), [
    'Look Up “a selection long enough…”',
    '---',
    'role:copy',
    '---',
    'role:shareMenu [icon:square.and.arrow.up]',
    'Speech [icon:text.bubble]',
    'role:services',
    '---',
    'Inspect Element',
  ]);
  assert.deepEqual(template.find((item) => item.role === 'shareMenu').sharingItem, {
    texts: ['a selection\n\tlong enough to be cut short'],
  });
  itemLabelled(template, 'Look Up “a selection long enough…”').click();
  assert.deepEqual(calls, [['lookUp']]);
});

test('Look Up cuts a long selection by character, keeping an emoji at the cut whole', () => {
  const { template } = templateFor(
    { isEditable: false, selectionText: `${'x'.repeat(23)}😀 and more`, editFlags: { canCopy: true } },
    { platform: 'darwin', showsInspectElement: false },
  );
  assert.equal(itemLines(template)[0], `Look Up “${'x'.repeat(23)}😀…”`);
});

test('the same selection off macOS leaves out every macOS-only item', () => {
  const { template } = templateFor({ isEditable: false, selectionText: 'words', editFlags: { canCopy: true } });
  assert.deepEqual(itemLines(template), ['role:copy', '---', 'Inspect Element']);
});

test('a misspelled word: its suggestions first, each replacing the word, and Add to Dictionary', () => {
  const params = {
    isEditable: true,
    misspelledWord: 'teh',
    dictionarySuggestions: ['the', 'ten', 'tech', 'tea', 'tee', 'tel'],
    editFlags: EDIT_FLAGS_ALL,
  };
  const { template, calls } = templateFor(params);
  assert.deepEqual(itemLines(template).slice(0, 7), ['the', 'ten', 'tech', 'tea', 'tee', 'Add to Dictionary', '---']);
  itemLabelled(template, 'tech').click();
  itemLabelled(template, 'Add to Dictionary').click();
  assert.deepEqual(calls, [['replaceMisspelling', 'tech'], ['addToDictionary', 'teh']]);
  const noGuesses = templateFor({ ...params, dictionarySuggestions: [] }).template;
  assert.deepEqual(itemLines(noGuesses).slice(0, 2), ['No Guesses Found (disabled)', 'Add to Dictionary']);
});

test('a link: Copy Link, and on macOS Share for its address, with nothing for the link text the right-click selected', () => {
  const params = { isEditable: false, selectionText: 'the docs', linkURL: 'https://example.com/docs', editFlags: { canCopy: true } };
  const { template, calls } = templateFor(params, { platform: 'darwin', unknownSymbols: ['square.and.arrow.up'] });
  assert.deepEqual(itemLines(template), ['Copy Link', '---', 'role:shareMenu', '---', 'Inspect Element']);
  assert.deepEqual(template.find((item) => item.role === 'shareMenu').sharingItem, { urls: ['https://example.com/docs'] });
  itemLabelled(template, 'Copy Link').click();
  assert.deepEqual(calls, [['copyText', 'https://example.com/docs']]);
  assert.deepEqual(itemLines(templateFor(params).template), ['Copy Link', '---', 'Inspect Element']);
});

test('a link inside text being edited keeps the edit items, with Copy Link after them', () => {
  const { template } = templateFor(
    { isEditable: true, selectionText: '', linkURL: 'https://example.com/docs', editFlags: EDIT_FLAGS_ALL },
    { showsInspectElement: false },
  );
  assert.deepEqual(itemLines(template), ['role:cut', 'role:copy', 'role:paste', '---', 'role:selectAll', '---', 'Copy Link']);
});

test('an image: Copy Image at the click where the image can be copied, and Copy Image Address', () => {
  const params = { mediaType: 'image', srcURL: 'https://example.com/a.png', x: 31, y: 47, editFlags: {} };
  const { template, calls } = templateFor(params);
  assert.deepEqual(itemLines(template), ['Copy Image', 'Copy Image Address', '---', 'Inspect Element']);
  assert.deepEqual(itemLines(templateFor(params, { canCopyImage: false }).template), ['Copy Image Address', '---', 'Inspect Element']);
  itemLabelled(template, 'Copy Image').click();
  itemLabelled(template, 'Copy Image Address').click();
  itemLabelled(template, 'Inspect Element').click();
  assert.deepEqual(calls, [
    ['copyImageAt', 31, 47],
    ['copyText', 'https://example.com/a.png'],
    ['inspectAt', 31, 47],
  ]);
});

test('a production build leaves Inspect Element out, so a right-click with nothing to offer has no items', () => {
  const editable = templateFor({ isEditable: true, editFlags: EDIT_FLAGS_ALL }, { showsInspectElement: false }).template;
  assert.deepEqual(itemLines(editable), ['role:cut', 'role:copy', 'role:paste', '---', 'role:selectAll']);
  const blank = templateFor(
    { isEditable: false, selectionText: '', editFlags: {} },
    { platform: 'darwin', showsInspectElement: false },
  ).template;
  assert.deepEqual(blank, []);
});

function makeHarness({ winDestroyed = false, showsInspectElement = true, writeText = async () => undefined } = {}) {
  let handler = null;
  const popped = [];
  const copiedImagesAt = [];
  const wc = {
    on: (event, fn) => {
      if (event === 'context-menu') handler = fn;
    },
    isDestroyed: () => false,
    mainFrame: { name: 'main' },
    copyImageAt: (x, y) => copiedImagesAt.push([x, y]),
  };
  const win = { isDestroyed: () => winDestroyed };
  const deps = {
    Menu: {
      buildFromTemplate: (template) => ({ popup: (options) => popped.push({ template, options }) }),
    },
    clipboard: { writeText },
    createMenuSymbol: (name) => ({ isEmpty: () => false, name }),
    platform: 'linux',
    showsInspectElement,
  };
  registerContextMenuFor(win, wc, deps);
  return { win, wc, popped, copiedImagesAt, fire: (params) => handler({}, params) };
}

test('registerContextMenuFor pops one menu over the window for a right-click in any frame, the workspace frame included', () => {
  const h = makeHarness();
  h.fire({ frame: h.wc.mainFrame, isEditable: true, editFlags: EDIT_FLAGS_ALL });
  h.fire({ frame: { name: 'workspace' }, isEditable: false, selectionText: 'words', editFlags: { canCopy: true } });
  assert.deepEqual(
    h.popped.map((popup) => itemLines(popup.template)),
    [
      ['role:cut', 'role:copy', 'role:paste', '---', 'role:selectAll', '---', 'Inspect Element'],
      ['role:copy', '---', 'Inspect Element'],
    ],
  );
  assert.deepEqual(h.popped[0].options, { window: h.win });
});

test('registerContextMenuFor offers Copy Image for an image of the main frame only, which is where Electron copies one from', () => {
  const h = makeHarness({ showsInspectElement: false });
  const image = { mediaType: 'image', srcURL: 'https://example.com/a.png', x: 31, y: 47, editFlags: {} };
  h.fire({ ...image, frame: { name: 'workspace' } });
  h.fire({ ...image, frame: h.wc.mainFrame });
  // Params that name no frame are the main frame's.
  h.fire(image);
  assert.deepEqual(
    h.popped.map((popup) => itemLines(popup.template)),
    [['Copy Image Address'], ['Copy Image', 'Copy Image Address'], ['Copy Image', 'Copy Image Address']],
  );
  itemLabelled(h.popped[1].template, 'Copy Image').click();
  assert.deepEqual(h.copiedImagesAt, [[31, 47]]);
});

test('registerContextMenuFor: a right-click with no items pops no menu', () => {
  const h = makeHarness({ showsInspectElement: false });
  h.fire({ frame: { name: 'workspace' }, isEditable: false, selectionText: '', editFlags: {} });
  assert.equal(h.popped.length, 0);
});

test('registerContextMenuFor: a destroyed window pops nothing', () => {
  const h = makeHarness({ winDestroyed: true });
  h.fire({ frame: { name: 'workspace' }, isEditable: true, editFlags: EDIT_FLAGS_ALL });
  assert.equal(h.popped.length, 0);
});

test('registerContextMenuFor: a clipboard that refuses a copy is reported, not left as an unhandled rejection', async (t) => {
  const warn = t.mock.method(console, 'warn', () => undefined);
  const h = makeHarness({
    writeText: async () => {
      throw new Error('clipboard busy');
    },
  });
  h.fire({ frame: h.wc.mainFrame, linkURL: 'https://example.com/docs', editFlags: {} });
  itemLabelled(h.popped[0].template, 'Copy Link').click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(warn.mock.callCount(), 1);
  assert.match(warn.mock.calls[0].arguments.join(' '), /clipboard busy/);
});
