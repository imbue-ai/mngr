'use strict';

// Unit tests for the embed contract module (the single sanctioned postMessage
// channel between the minds chrome and workspace content). The module runs in
// browsers; these tests stand in a minimal window double so the structural
// source checks, payload validation, and tolerant-unknown-type policy are
// exercised under plain node.

const { test, beforeEach } = require('node:test');
const assert = require('node:assert');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const LINK_VECTORS = require('../../electron/link-externality-vectors.json');

const MODULE_URL = pathToFileURL(
  path.join(__dirname, '..', '..', 'imbue', 'minds', 'desktop_client', 'static', 'embed_contract.js'),
).href;

function makeWindowDouble() {
  const win = {
    listeners: [],
    posted: [],
    addEventListener(type, fn) {
      if (type === 'message') this.listeners.push(fn);
    },
    removeEventListener(type, fn) {
      this.listeners = this.listeners.filter((l) => l !== fn);
    },
    postMessage(data, targetOrigin) {
      this.posted.push({ data, targetOrigin });
    },
    deliver(event) {
      for (const listener of [...this.listeners]) listener(event);
    },
  };
  return win;
}

let contract;
let win;
let parentWin;

beforeEach(async () => {
  contract = await import(MODULE_URL);
  win = makeWindowDouble();
  parentWin = makeWindowDouble();
  win.parent = parentWin;
  global.window = win;
});

test('workspace endpoint dispatches a valid embedder message from the parent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.CLOSE_ACTIVE_TAB]: (msg) => seen.push(msg.type) },
  });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.CLOSE_ACTIVE_TAB } });
  assert.deepStrictEqual(seen, [contract.CLOSE_ACTIVE_TAB]);
});

test('workspace endpoint ignores messages from non-parent sources', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.CLOSE_ACTIVE_TAB]: (msg) => seen.push(msg.type) },
  });
  const nestedFrame = makeWindowDouble();
  win.deliver({ source: nestedFrame, origin: 'http://evil', data: { type: contract.CLOSE_ACTIVE_TAB } });
  assert.deepStrictEqual(seen, []);
});

test('workspace endpoint ignores unknown and wrong-direction types without throwing', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.CLOSE_ACTIVE_TAB]: (msg) => seen.push(msg.type) },
  });
  win.deliver({ source: parentWin, origin: 'o', data: { type: 'minds:future-type' } });
  // A workspace->embedder type delivered TO the workspace is wrong-direction.
  win.deliver({ source: parentWin, origin: 'o', data: { type: contract.OPEN_HELP } });
  win.deliver({ source: parentWin, origin: 'o', data: 'not-an-object' });
  win.deliver({ source: parentWin, origin: 'o', data: null });
  assert.deepStrictEqual(seen, []);
});

test('workspace endpoint send posts to the parent with the type merged in', () => {
  const endpoint = contract.createWorkspaceEndpoint({ handlers: {} });
  endpoint.send(contract.OPEN_REQUEST_MODAL, { requestId: 'evt-123' });
  assert.strictEqual(parentWin.posted.length, 1);
  assert.deepStrictEqual(parentWin.posted[0].data, { type: contract.OPEN_REQUEST_MODAL, requestId: 'evt-123' });
  assert.strictEqual(parentWin.posted[0].targetOrigin, '*');
});

test('workspace endpoint validates the permission-resolutions payload', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: {
      [contract.PERMISSION_RESOLUTIONS]: (msg) => seen.push(msg.resolutions.map((r) => [r.requestId, r.resolution])),
    },
  });
  const from = (resolutions) =>
    win.deliver({ source: parentWin, origin: 'o', data: { type: contract.PERMISSION_RESOLUTIONS, resolutions } });
  // Only the two verdicts the contract defines, and only ids of the
  // server-issued shape, reach the card; one bad entry rejects the message.
  from([{ requestId: 'evt-a', resolution: 'maybe' }]);
  from([{ requestId: 'evt-1/../admin', resolution: 'granted' }]);
  from([{ resolution: 'granted' }]);
  from('evt-a');
  assert.deepStrictEqual(seen, []);
  // An empty answer is valid ("all still pending"), and good entries pass whole.
  from([]);
  from([
    { requestId: 'evt-a', resolution: 'granted' },
    { requestId: 'evt-b', resolution: 'denied' },
  ]);
  assert.deepStrictEqual(seen, [
    [],
    [
      ['evt-a', 'granted'],
      ['evt-b', 'denied'],
    ],
  ]);
});

test('workspace endpoint validates the focus-chat chat id against the agent-id shape, and takes none as the chat root', () => {
  // A chat's id is its first agent's id, so it takes that shape.
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.FOCUS_CHAT]: (msg) => seen.push(msg.chatId) },
  });
  const deliver = (payload) =>
    win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.FOCUS_CHAT, ...payload } });
  deliver({ chatId: 'agent-0a1b2c' });
  deliver({ chatId: '../escape' });
  deliver({ chatId: '' });
  deliver({ chatId: 7 });
  deliver({});
  assert.deepStrictEqual(seen, ['agent-0a1b2c', undefined]);
});

test('embedder endpoint accepts a workspace readiness announcement', () => {
  const frameWin = makeWindowDouble();
  let readyCount = 0;
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    handlers: {
      [contract.WORKSPACE_READY]: () => {
        readyCount += 1;
      },
    },
  });
  win.deliver({ source: frameWin, origin: 'http://ws', data: { type: contract.WORKSPACE_READY } });
  // Wrong direction: the workspace side never honours its own outbound type.
  contract.createWorkspaceEndpoint({
    handlers: {
      [contract.WORKSPACE_READY]: () => {
        readyCount += 1;
      },
    },
  });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.WORKSPACE_READY } });
  assert.strictEqual(readyCount, 1);
});

test('embedder endpoint requires the frame source and a matching origin', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: (origin) => origin === 'https://host-ab.localhost:8421',
    handlers: { [contract.OPEN_REQUEST_MODAL]: (msg) => seen.push(msg.requestId) },
  });
  const good = { type: contract.OPEN_REQUEST_MODAL, requestId: 'evt-abc' };
  // Wrong source: dropped.
  win.deliver({ source: makeWindowDouble(), origin: 'https://host-ab.localhost:8421', data: good });
  // Wrong origin: dropped.
  win.deliver({ source: frameWin, origin: 'https://evil.example', data: good });
  // Right source + origin: dispatched.
  win.deliver({ source: frameWin, origin: 'https://host-ab.localhost:8421', data: good });
  assert.deepStrictEqual(seen, ['evt-abc']);
});

test('embedder endpoint validates payload shapes before dispatch', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: {
      [contract.OPEN_REQUEST_MODAL]: (msg) => seen.push(['request', msg.requestId]),
      [contract.OPEN_HELP]: (msg) => seen.push(['help', msg.agentId]),
      [contract.OPEN_AI_KEYS_PAGE]: (msg) => seen.push(['keys', msg.hostId]),
      [contract.OPEN_SHARE_SETTINGS]: (msg) => seen.push(['share', msg.serviceName]),
    },
  });
  const from = (data) => win.deliver({ source: frameWin, origin: 'o', data });
  from({ type: contract.OPEN_REQUEST_MODAL, requestId: '../smuggle?x=1' });
  from({ type: contract.OPEN_REQUEST_MODAL });
  from({ type: contract.OPEN_HELP, agentId: 'agent-XYZ!' });
  from({ type: contract.OPEN_AI_KEYS_PAGE, hostId: 'agent-abc123' });
  // serviceName is optional (absent means the whole workspace, v13), but a present one is held to
  // its shape: empty, off-shape, and over-length are dropped.
  from({ type: contract.OPEN_SHARE_SETTINGS, serviceName: '' });
  from({ type: contract.OPEN_SHARE_SETTINGS, serviceName: 'web/../admin' });
  from({ type: contract.OPEN_SHARE_SETTINGS, serviceName: 'a'.repeat(65) });
  assert.deepStrictEqual(seen, []);
  from({ type: contract.OPEN_HELP, agentId: 'agent-abc123' });
  from({ type: contract.OPEN_HELP });
  from({ type: contract.OPEN_AI_KEYS_PAGE, hostId: 'host-abc123' });
  from({ type: contract.OPEN_AI_KEYS_PAGE, hostId: '' });
  from({ type: contract.OPEN_SHARE_SETTINGS, serviceName: 'system_interface' });
  from({ type: contract.OPEN_SHARE_SETTINGS });
  assert.deepStrictEqual(seen, [
    ['help', 'agent-abc123'],
    ['help', undefined],
    ['keys', 'host-abc123'],
    ['keys', ''],
    ['share', 'system_interface'],
    ['share', undefined],
  ]);
});

test('embedder endpoint send targets the current frame window and no-ops without one', () => {
  let frameWin = null;
  const endpoint = contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    handlers: {},
  });
  endpoint.send(contract.CLOSE_ACTIVE_TAB);
  frameWin = makeWindowDouble();
  endpoint.send(contract.CLOSE_ACTIVE_TAB);
  assert.strictEqual(frameWin.posted.length, 1);
  assert.deepStrictEqual(frameWin.posted[0].data, { type: contract.CLOSE_ACTIVE_TAB });
});

test('dispose unregisters the listener', () => {
  const seen = [];
  const endpoint = contract.createWorkspaceEndpoint({
    handlers: { [contract.CLOSE_ACTIVE_TAB]: () => seen.push(1) },
  });
  endpoint.dispose();
  win.deliver({ source: parentWin, origin: 'o', data: { type: contract.CLOSE_ACTIVE_TAB } });
  assert.deepStrictEqual(seen, []);
});

test('embedder endpoint validates the pull-out message payloads', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: {
      [contract.POP_OUT_WINDOW]: (msg) => seen.push(['out', msg.windowId]),
      [contract.WINDOW_DRAG_STARTED]: (msg) => seen.push(['drag', msg.windowId, msg.grabX]),
      [contract.WINDOW_DRAG_ENDED]: (msg) => seen.push(['ended', msg.windowId, msg.isDetached, msg.isCancelled]),
      [contract.DETACHED_WINDOWS]: (msg) => seen.push(['set', msg.windows.length]),
    },
  });
  const deliver = (data) => win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data });
  const open = { type: contract.POP_OUT_WINDOW, windowId: 'win-0123456789abcdef', title: 'Notes', width: 640, height: 480 };
  deliver(open);
  // Off-shape ids, a non-positive size, and an over-long title are dropped.
  deliver({ ...open, windowId: 'win-../x' });
  deliver({ ...open, width: 0 });
  deliver({ ...open, title: 'x'.repeat(contract.MAX_WINDOW_TITLE_LENGTH + 1) });
  const drag = { ...open, type: contract.WINDOW_DRAG_STARTED, grabX: 12, grabY: 8 };
  deliver(drag);
  deliver({ ...drag, grabX: Number.NaN });
  deliver({ ...drag, height: -1 });
  deliver({ type: contract.WINDOW_DRAG_ENDED, windowId: 'win-abc', isDetached: true });
  deliver({ type: contract.WINDOW_DRAG_ENDED, windowId: 'win-abc', isDetached: false, isCancelled: true });
  deliver({ type: contract.WINDOW_DRAG_ENDED, windowId: 'win-abc', isDetached: 'yes' });
  deliver({ type: contract.WINDOW_DRAG_ENDED, windowId: 'win-abc', isDetached: false, isCancelled: 'no' });
  deliver({ type: contract.WINDOW_DRAG_ENDED, windowId: 'agent-abc', isDetached: false });
  deliver({ type: contract.DETACHED_WINDOWS, windows: [{ windowId: 'win-abc', title: 'A' }] });
  deliver({ type: contract.DETACHED_WINDOWS, windows: [] });
  deliver({ type: contract.DETACHED_WINDOWS, windows: [{ windowId: 'nope', title: 'A' }] });
  deliver({ type: contract.DETACHED_WINDOWS, windows: 'not-a-list' });
  deliver({
    type: contract.DETACHED_WINDOWS,
    windows: Array.from({ length: contract.MAX_DETACHED_WINDOW_ENTRIES + 1 }, () => ({ windowId: 'win-a', title: '' })),
  });
  assert.deepStrictEqual(seen, [
    ['out', 'win-0123456789abcdef'],
    ['drag', 'win-0123456789abcdef', 12],
    ['ended', 'win-abc', true, undefined],
    ['ended', 'win-abc', false, true],
    ['set', 1],
    ['set', 0],
  ]);
});

test('workspace endpoint validates the capabilities and reattach payloads', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: {
      [contract.EMBEDDER_CAPABILITIES]: (msg) =>
        seen.push([
          'caps',
          msg.canPopOut,
          msg.opensExternalLinks,
          msg.opensCustomSchemeLinks,
          msg.opensLocalFiles,
          msg.opensHelp,
        ]),
      [contract.REATTACH_WINDOW]: (msg) => seen.push(['reattach', msg.windowId, msg.frame === undefined]),
      [contract.TEAR_OUT]: (msg) => seen.push(['tear', msg.windowId, msg.phase]),
    },
  });
  const deliver = (data) => win.deliver({ source: parentWin, origin: 'http://chrome', data });
  deliver({ type: contract.TEAR_OUT, windowId: 'win-abc', phase: 'out' });
  deliver({ type: contract.TEAR_OUT, windowId: 'win-abc', phase: 'gone' });
  deliver({ type: contract.TEAR_OUT, windowId: 'agent-abc', phase: 'in' });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, opensExternalLinks: true });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, opensExternalLinks: 'yes' });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, opensExternalLinks: true, opensCustomSchemeLinks: true });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, opensExternalLinks: true, opensCustomSchemeLinks: 1 });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: 'yes' });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: false, opensExternalLinks: true, opensLocalFiles: true });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: false, opensLocalFiles: 1 });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, opensHelp: true });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, opensHelp: 'yes' });
  deliver({ type: contract.REATTACH_WINDOW, windowId: 'win-abc' });
  deliver({ type: contract.REATTACH_WINDOW, windowId: 'win-abc', frame: { x: 0.1, y: 0.2, width: 0.5, height: 0.5 } });
  deliver({ type: contract.REATTACH_WINDOW, windowId: 'win-abc', frame: { x: 0.1, y: 0.2, width: 0.5 } });
  deliver({ type: contract.REATTACH_WINDOW, windowId: 'win-abc', frame: 'here' });
  deliver({ type: contract.REATTACH_WINDOW, windowId: 'agent-abc' });
  assert.deepStrictEqual(seen, [
    ['tear', 'win-abc', 'out'],
    ['caps', true, undefined, undefined, undefined, undefined],
    ['caps', true, true, undefined, undefined, undefined],
    ['caps', true, true, true, undefined, undefined],
    ['caps', false, true, undefined, true, undefined],
    ['caps', true, undefined, undefined, undefined, true],
    ['reattach', 'win-abc', true],
    ['reattach', 'win-abc', false],
  ]);
});

test('embedder endpoint validates a provider sign-in request before dispatch', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: {
      [contract.PROVIDER_SIGN_IN]: (msg) => seen.push([msg.url, msg.flowId]),
    },
  });
  const from = (data) => win.deliver({ source: frameWin, origin: 'o', data });
  const url = 'https://claude.ai/oauth/authorize?state=s-1';
  from({ type: contract.PROVIDER_SIGN_IN, url, flowId: '../../etc' });
  from({ type: contract.PROVIDER_SIGN_IN, url: 'http://claude.ai/oauth/authorize', flowId: 'flow-1' });
  from({ type: contract.PROVIDER_SIGN_IN, url: 'https://claude.ai/' + 'a'.repeat(8192), flowId: 'flow-1' });
  from({ type: contract.PROVIDER_SIGN_IN, url });
  assert.deepStrictEqual(seen, []);
  from({ type: contract.PROVIDER_SIGN_IN, url, flowId: '5e0a9f6c1b2d4e8fa7c3b19d0e6f2a41' });
  assert.deepStrictEqual(seen, [[url, '5e0a9f6c1b2d4e8fa7c3b19d0e6f2a41']]);
});

test('embedder endpoint takes a provider sign-in end only with a well-formed flow id', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: {
      [contract.PROVIDER_SIGN_IN_END]: (msg) => seen.push(msg.flowId),
    },
  });
  const from = (data) => win.deliver({ source: frameWin, origin: 'o', data });
  from({ type: contract.PROVIDER_SIGN_IN_END });
  from({ type: contract.PROVIDER_SIGN_IN_END, flowId: '../../etc' });
  from({ type: contract.PROVIDER_SIGN_IN_END, flowId: '9b1f04d2c6e84a7d' });
  assert.deepStrictEqual(seen, ['9b1f04d2c6e84a7d']);
});

test('workspace endpoint takes a provider sign-in ack only with a boolean relay', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.PROVIDER_SIGN_IN_ACK]: (msg) => seen.push(msg.relay) },
  });
  const fromParent = (data) => win.deliver({ source: parentWin, origin: 'o', data });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: 'true' });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: true });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: false });
  assert.deepStrictEqual(seen, [true, false]);
});

test('workspace endpoint takes a provider sign-in ack reason only as a string or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.PROVIDER_SIGN_IN_ACK]: (msg) => seen.push([msg.relay, msg.reason]) },
  });
  const fromParent = (data) => win.deliver({ source: parentWin, origin: 'o', data });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: false, reason: 7 });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: false, reason: null });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: false, reason: 'port_taken' });
  fromParent({ type: contract.PROVIDER_SIGN_IN_ACK, relay: true });
  assert.deepStrictEqual(seen, [
    [false, 'port_taken'],
    [true, undefined],
  ]);
});

test('embedder endpoint reads opensLinks and opensCustomSchemeLinks on a readiness announcement only as booleans or absent', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.WORKSPACE_READY]: (msg) => seen.push([msg.opensLinks, msg.opensCustomSchemeLinks]) },
  });
  const announce = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.WORKSPACE_READY, ...payload } });
  announce({});
  announce({ opensLinks: true });
  announce({ opensLinks: false });
  announce({ opensLinks: 'yes' });
  announce({ opensLinks: 1 });
  announce({ opensLinks: null });
  announce({ opensLinks: true, opensCustomSchemeLinks: true });
  announce({ opensLinks: true, opensCustomSchemeLinks: 'yes' });
  assert.deepStrictEqual(seen, [
    [undefined, undefined],
    [true, undefined],
    [false, undefined],
    [true, true],
  ]);
});

test('embedder endpoint reads reportsChatOnScreen on a readiness announcement only as a boolean or absent', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.WORKSPACE_READY]: (msg) => seen.push(msg.reportsChatOnScreen) },
  });
  const announce = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.WORKSPACE_READY, ...payload } });
  announce({});
  announce({ reportsChatOnScreen: true });
  announce({ reportsChatOnScreen: false });
  announce({ reportsChatOnScreen: 'yes' });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('embedder endpoint reads reportsProviderChooserOnScreen on a readiness announcement only as a boolean or absent', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.WORKSPACE_READY]: (msg) => seen.push(msg.reportsProviderChooserOnScreen) },
  });
  const announce = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.WORKSPACE_READY, ...payload } });
  announce({});
  announce({ reportsProviderChooserOnScreen: true });
  announce({ reportsProviderChooserOnScreen: false });
  announce({ reportsProviderChooserOnScreen: 'yes' });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('embedder endpoint takes a provider-chooser-on-screen report from its own frame, ignoring extra fields', () => {
  const frameWin = makeWindowDouble();
  const otherWin = makeWindowDouble();
  let reportCount = 0;
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.PROVIDER_CHOOSER_ON_SCREEN]: () => reportCount++ },
  });
  const report = (source, payload) =>
    win.deliver({ source, origin: 'https://agent-1.localhost', data: { type: contract.PROVIDER_CHOOSER_ON_SCREEN, ...payload } });
  report(frameWin, {});
  report(frameWin, { chatId: 'agent-0123' });
  report(otherWin, {});
  assert.strictEqual(contract.PROVIDER_CHOOSER_ON_SCREEN, 'minds:provider-chooser-on-screen');
  assert.strictEqual(reportCount, 2);
});

test('embedder endpoint takes a first-run provider step report only with a boolean isPending', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.FIRST_RUN_PROVIDER_STEP]: (msg) => seen.push(msg.isPending) },
  });
  const report = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.FIRST_RUN_PROVIDER_STEP, ...payload } });
  report({ isPending: true });
  report({ isPending: false });
  report({ isPending: 'yes' });
  report({});
  assert.strictEqual(contract.FIRST_RUN_PROVIDER_STEP, 'minds:first-run-provider-step');
  assert.deepStrictEqual(seen, [true, false]);
});

test('workspace endpoint takes washesFirstRunExit only as a boolean', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.washesFirstRunExit) },
  });
  const deliver = (data) => win.deliver({ source: parentWin, origin: 'http://chrome', data });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, washesFirstRunExit: true });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, washesFirstRunExit: 'yes' });
  deliver({ type: contract.EMBEDDER_CAPABILITIES, canPopOut: true });
  assert.deepStrictEqual(seen, [true, undefined]);
});

test('embedder endpoint takes a chat-on-screen report only with a chat id of the agent shape', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.CHAT_ON_SCREEN]: (msg) => seen.push(msg.chatId) },
  });
  const report = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.CHAT_ON_SCREEN, ...payload } });
  report({ chatId: 'agent-0123456789abcdef0123456789abcdef' });
  report({});
  report({ chatId: 7 });
  report({ chatId: 'not an agent id' });
  assert.deepStrictEqual(seen, ['agent-0123456789abcdef0123456789abcdef']);
});

test('workspace endpoint accepts an open-link only for an absolute http(s), mailto, tel or custom-scheme URL within the length bound', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.OPEN_LINK]: (msg) => seen.push(msg.url) },
  });
  const deliver = (payload) =>
    win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.OPEN_LINK, ...payload } });
  const atBound = 'http://localhost:8000/' + 'a'.repeat(contract.MAX_OPEN_LINK_URL_LENGTH - 'http://localhost:8000/'.length);
  deliver({ url: 'http://localhost:8000/docs?q=1#top' });
  deliver({ url: 'https://web.agent-0a1b.localhost:8421/page' });
  deliver({ url: atBound });
  deliver({ url: atBound + 'a' });
  deliver({});
  deliver({ url: 42 });
  deliver({ url: '' });
  deliver({ url: '/relative/path' });
  deliver({ url: 'javascript:alert(1)' });
  deliver({ url: 'file:///etc/passwd' });
  deliver({ url: 'mailto:someone@example.com' });
  deliver({ url: 'tel:+15551234567' });
  deliver({ url: 'data:text/html,<p>hi</p>' });
  deliver({ url: 'about:blank' });
  deliver({ url: 'blob:http://localhost:8000/0f1e2d3c' });
  deliver({ url: 'ws://localhost:8000/socket' });
  deliver({ url: 'http://exa mple.com/' });
  deliver({ url: 'slack://channel?id=C1' });
  assert.deepStrictEqual(seen, [
    'http://localhost:8000/docs?q=1#top',
    'https://web.agent-0a1b.localhost:8421/page',
    atBound,
    'mailto:someone@example.com',
    'tel:+15551234567',
    'slack://channel?id=C1',
  ]);
});

test("workspace endpoint takes an open-link of the shared link vectors' schemes exactly when the URL is custom-scheme", () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.OPEN_LINK]: (msg) => seen.push(msg.url) },
  });
  const isOfLinkScheme = (url) => /^(?:https?|mailto|tel):/i.test(url);
  const otherSchemeVectors = LINK_VECTORS.filter((vector) => !isOfLinkScheme(vector.url));
  const customSchemeUrls = otherSchemeVectors.filter((vector) => vector.isCustomScheme).map((vector) => vector.url);
  assert.ok(customSchemeUrls.length > 0);
  assert.ok(customSchemeUrls.length < otherSchemeVectors.length);
  for (const { url } of otherSchemeVectors) {
    win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.OPEN_LINK, url } });
  }
  assert.deepStrictEqual(seen, customSchemeUrls);
});

test('embedder endpoint accepts an open-external only for an absolute http(s), mailto, tel or custom-scheme URL within the length bound', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.OPEN_EXTERNAL]: (msg) => seen.push(msg.url) },
  });
  const deliver = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.OPEN_EXTERNAL, ...payload } });
  const atBound = 'https://example.com/' + 'a'.repeat(contract.MAX_OPEN_LINK_URL_LENGTH - 'https://example.com/'.length);
  deliver({ url: 'https://example.com/a' });
  deliver({ url: 'mailto:someone@example.com' });
  deliver({ url: 'tel:+15551234567' });
  deliver({ url: atBound });
  deliver({ url: atBound + 'a' });
  deliver({});
  deliver({ url: 'javascript:alert(1)' });
  deliver({ url: 'file:///etc/passwd' });
  deliver({ url: 'data:text/html,<p>hi</p>' });
  deliver({ url: 'smb://server/share' });
  assert.deepStrictEqual(seen, [
    'https://example.com/a',
    'mailto:someone@example.com',
    'tel:+15551234567',
    atBound,
    'smb://server/share',
  ]);
});

test('workspace endpoint never honours an open-external, which only travels to the embedder', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.OPEN_EXTERNAL]: (msg) => seen.push(msg.url) },
  });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.OPEN_EXTERNAL, url: 'https://example.com/' } });
  assert.deepStrictEqual(seen, []);
});

test('embedder endpoint never honours an open-link, which only travels to the workspace', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.OPEN_LINK]: (msg) => seen.push(msg.url) },
  });
  win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.OPEN_LINK, url: 'http://localhost/' } });
  assert.deepStrictEqual(seen, []);
});

test('embedder endpoint takes an open-help error details string up to its bound, and drops any other', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.OPEN_HELP]: (msg) => seen.push(msg.errorDetails) },
  });
  const from = (data) => win.deliver({ source: frameWin, origin: 'o', data: { type: contract.OPEN_HELP, ...data } });
  const longest = 'x'.repeat(contract.MAX_HELP_ERROR_DETAILS_LENGTH);
  from({ errorDetails: "Docs couldn't save.\n\nHTTP 500" });
  from({ errorDetails: longest });
  from({ errorDetails: '' });
  from({});
  from({ errorDetails: `${longest}x` });
  from({ errorDetails: 42 });
  from({ errorDetails: null });
  from({ agentId: 'agent-XYZ!', errorDetails: 'fine' });
  assert.deepStrictEqual(seen, ["Docs couldn't save.\n\nHTTP 500", longest, '', undefined]);
});

test('the contract is at version 26', () => {
  assert.strictEqual(contract.CONTRACT_VERSION, '26');
});

test('embedder endpoint takes a titlebar-wanted report only with a boolean isWanted', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.TITLEBAR_WANTED]: (msg) => seen.push(msg.isWanted) },
  });
  const report = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.TITLEBAR_WANTED, ...payload } });
  report({ isWanted: false });
  report({ isWanted: true });
  report({});
  report({ isWanted: 'no' });
  report({ isWanted: 0 });
  assert.deepStrictEqual(seen, [false, true]);
});

test('embedder endpoint takes an immersive request only with a window id and a boolean on', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.IMMERSIVE_REQUEST]: (msg) => seen.push([msg.windowId, msg.on]) },
  });
  const deliver = (payload) =>
    win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.IMMERSIVE_REQUEST, ...payload } });
  deliver({ windowId: 'win-0123456789abcdef', on: true });
  deliver({ windowId: 'win-0123456789abcdef', on: false });
  deliver({ windowId: 'win-0123456789abcdef', on: 'true' });
  deliver({ windowId: 'win-0123456789abcdef' });
  deliver({ windowId: 'agent-abc', on: true });
  deliver({ windowId: 'win-../x', on: true });
  deliver({ on: true });
  assert.deepStrictEqual(seen, [
    ['win-0123456789abcdef', true],
    ['win-0123456789abcdef', false],
  ]);
});

test('workspace endpoint never honours an immersive request, which only travels to the embedder', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.IMMERSIVE_REQUEST]: (msg) => seen.push(msg.on) },
  });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.IMMERSIVE_REQUEST, windowId: 'win-abc', on: true } });
  assert.deepStrictEqual(seen, []);
});

test('workspace endpoint takes an immersive change only with two booleans and an optional short error', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.IMMERSIVE_CHANGED]: (msg) => seen.push([msg.on, msg.keyboardLocked, msg.error]) },
  });
  const deliver = (payload) =>
    win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.IMMERSIVE_CHANGED, ...payload } });
  deliver({ on: true, keyboardLocked: true });
  deliver({ on: true, keyboardLocked: false });
  deliver({ on: false, keyboardLocked: false, error: 'fullscreen refused' });
  deliver({ on: false, keyboardLocked: false, error: 'x'.repeat(contract.MAX_IMMERSIVE_ERROR_LENGTH) });
  deliver({ on: false, keyboardLocked: false, error: 'x'.repeat(contract.MAX_IMMERSIVE_ERROR_LENGTH + 1) });
  deliver({ on: false, keyboardLocked: false, error: 42 });
  deliver({ on: true });
  deliver({ keyboardLocked: true });
  deliver({ on: 'on', keyboardLocked: true });
  assert.deepStrictEqual(seen, [
    [true, true, undefined],
    [true, false, undefined],
    [false, false, 'fullscreen refused'],
    [false, false, 'x'.repeat(contract.MAX_IMMERSIVE_ERROR_LENGTH)],
  ]);
});

test('workspace endpoint reads the immersive capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.immersive) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ immersive: true });
  deliver({ immersive: false });
  deliver({ immersive: 'yes' });
  deliver({ immersive: 1 });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('workspace endpoint reads the context-menu capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.drawsContextMenus) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ drawsContextMenus: true });
  deliver({ drawsContextMenus: false });
  deliver({ drawsContextMenus: 'yes' });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('embedder endpoint takes an open-local-files ask, which carries nothing', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.OPEN_LOCAL_FILES]: (msg) => seen.push(msg.type) },
  });
  win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.OPEN_LOCAL_FILES } });
  assert.deepStrictEqual(seen, [contract.OPEN_LOCAL_FILES]);
});

test('workspace endpoint never honours an open-local-files, which only travels to the embedder', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.OPEN_LOCAL_FILES]: () => seen.push('workspace') },
  });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.OPEN_LOCAL_FILES } });
  assert.deepStrictEqual(seen, []);
});

test('embedder endpoint takes an open-workspace-settings ask with no group or a well-shaped one', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.OPEN_WORKSPACE_SETTINGS]: (msg) => seen.push(msg.group) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: frameWin,
      origin: 'https://agent-1.localhost',
      data: { type: contract.OPEN_WORKSPACE_SETTINGS, ...payload },
    });
  deliver({});
  deliver({ group: 'suggestions' });
  deliver({ group: 'not-a-group-this-chrome-knows' });
  deliver({ group: 'a'.repeat(32) });
  deliver({ group: 'a'.repeat(33) });
  deliver({ group: '' });
  deliver({ group: 'Suggestions' });
  deliver({ group: 'suggestions&tab=share' });
  deliver({ group: '../general' });
  deliver({ group: 7 });
  deliver({ group: null });
  assert.deepStrictEqual(seen, [undefined, 'suggestions', 'not-a-group-this-chrome-knows', 'a'.repeat(32)]);
});

test('workspace endpoint never honours an open-workspace-settings, which only travels to the embedder', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.OPEN_WORKSPACE_SETTINGS]: () => seen.push('workspace') },
  });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.OPEN_WORKSPACE_SETTINGS } });
  assert.deepStrictEqual(seen, []);
});

test('workspace endpoint reads the workspace-settings capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.opensWorkspaceSettings) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ opensWorkspaceSettings: true });
  deliver({ opensWorkspaceSettings: false });
  deliver({ opensWorkspaceSettings: 'yes' });
  deliver({ opensWorkspaceSettings: 1 });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('embedder endpoint takes an open-share-settings whatever coach mark it names', () => {
  // A mark this chrome does not know must still open the panel, so the mark is never a reason to drop the message.
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.OPEN_SHARE_SETTINGS]: (msg) => seen.push([msg.serviceName, msg.coachMark]) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: frameWin,
      origin: 'https://agent-1.localhost',
      data: { type: contract.OPEN_SHARE_SETTINGS, ...payload },
    });
  deliver({ coachMark: 'mobile-access' });
  deliver({ coachMark: 'a-mark-from-a-newer-workspace' });
  deliver({ coachMark: 7 });
  deliver({ coachMark: null });
  deliver({});
  deliver({ serviceName: 'web', coachMark: 'mobile-access' });
  deliver({ serviceName: 'web/../admin', coachMark: 'mobile-access' });
  assert.deepStrictEqual(seen, [
    [undefined, 'mobile-access'],
    [undefined, 'a-mark-from-a-newer-workspace'],
    [undefined, 7],
    [undefined, null],
    [undefined, undefined],
    ['web', 'mobile-access'],
  ]);
});

test('workspace endpoint reads the coach-marks capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.showsCoachMarks) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ showsCoachMarks: true });
  deliver({ showsCoachMarks: false });
  deliver({ showsCoachMarks: 'yes' });
  deliver({ showsCoachMarks: 1 });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('workspace endpoint reads the declined-provider-relay capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.declinesProviderRelay) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ declinesProviderRelay: true });
  deliver({ declinesProviderRelay: false });
  deliver({ declinesProviderRelay: 'yes' });
  deliver({ declinesProviderRelay: 1 });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('workspace endpoint reads the locates-chrome-anchors capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.locatesChromeAnchors) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ locatesChromeAnchors: true });
  deliver({ locatesChromeAnchors: false });
  deliver({ locatesChromeAnchors: 'yes' });
  deliver({ locatesChromeAnchors: 1 });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});

test('embedder endpoint takes a highlight-chrome only for a known anchor or null', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.HIGHLIGHT_CHROME]: (msg) => seen.push(msg.anchor) },
  });
  const from = (data) => win.deliver({ source: frameWin, origin: 'o', data });
  from({ type: contract.HIGHLIGHT_CHROME });
  from({ type: contract.HIGHLIGHT_CHROME, anchor: 'sidebar' });
  from({ type: contract.HIGHLIGHT_CHROME, anchor: 7 });
  assert.deepStrictEqual(seen, []);
  for (const anchor of contract.CHROME_ANCHORS) from({ type: contract.HIGHLIGHT_CHROME, anchor });
  from({ type: contract.HIGHLIGHT_CHROME, anchor: null });
  assert.deepStrictEqual(seen, [...contract.CHROME_ANCHORS, null]);
  assert.deepStrictEqual(contract.CHROME_ANCHORS, ['workspace-switcher', 'permissions', 'settings', 'share', 'help']);
});

test('workspace endpoint never honours a highlight-chrome, which only travels to the embedder', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({ handlers: { [contract.HIGHLIGHT_CHROME]: (msg) => seen.push(msg) } });
  win.deliver({ source: parentWin, origin: 'o', data: { type: contract.HIGHLIGHT_CHROME, anchor: 'share' } });
  assert.deepStrictEqual(seen, []);
});

test('embedder endpoint takes a locate-chrome-anchor only for a known anchor', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.LOCATE_CHROME_ANCHOR]: (msg) => seen.push(msg.anchor) },
  });
  const from = (data) => win.deliver({ source: frameWin, origin: 'o', data });
  from({ type: contract.LOCATE_CHROME_ANCHOR });
  from({ type: contract.LOCATE_CHROME_ANCHOR, anchor: null });
  from({ type: contract.LOCATE_CHROME_ANCHOR, anchor: 'sidebar' });
  assert.deepStrictEqual(seen, []);
  for (const anchor of contract.CHROME_ANCHORS) from({ type: contract.LOCATE_CHROME_ANCHOR, anchor });
  assert.deepStrictEqual(seen, contract.CHROME_ANCHORS);
});

test('workspace endpoint takes a chrome-anchor-box only for a known anchor with a box of finite numbers or null', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.CHROME_ANCHOR_BOX]: (msg) => seen.push([msg.anchor, msg.box]) },
  });
  const deliver = (payload) =>
    win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.CHROME_ANCHOR_BOX, ...payload } });
  const box = { left: 1180, top: -36, width: 28, height: 28 };
  deliver({ anchor: 'sidebar', box });
  deliver({ anchor: 'share' });
  deliver({ anchor: 'share', box: 'here' });
  deliver({ anchor: 'share', box: { left: 1180, top: -36, width: 28 } });
  deliver({ anchor: 'share', box: { ...box, left: Infinity } });
  deliver({ anchor: 'share', box: { ...box, height: -1 } });
  assert.deepStrictEqual(seen, []);
  deliver({ anchor: 'share', box });
  deliver({ anchor: 'help', box: null });
  assert.deepStrictEqual(seen, [['share', box], ['help', null]]);
});

test('each side never honours the other side\'s half of locating a chrome control', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({ handlers: { [contract.LOCATE_CHROME_ANCHOR]: (msg) => seen.push(msg) } });
  win.deliver({ source: parentWin, origin: 'o', data: { type: contract.LOCATE_CHROME_ANCHOR, anchor: 'share' } });
  const frameWin = makeWindowDouble();
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.CHROME_ANCHOR_BOX]: (msg) => seen.push(msg) },
  });
  win.deliver({ source: frameWin, origin: 'o', data: { type: contract.CHROME_ANCHOR_BOX, anchor: 'share', box: null } });
  assert.deepStrictEqual(seen, []);
});

test('workspace endpoint takes a workspace color only with a #rrggbb hex', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.WORKSPACE_COLOR]: (msg) => seen.push(msg.hex) },
  });
  const deliver = (payload) =>
    win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.WORKSPACE_COLOR, ...payload } });
  deliver({ hex: '#3a7bd5' });
  deliver({ hex: '#3A7BD5' });
  deliver({});
  deliver({ hex: '3a7bd5' });
  deliver({ hex: '#3a7' });
  deliver({ hex: '#3a7bd5ff' });
  deliver({ hex: '#zzzzzz' });
  deliver({ hex: 0x3a7bd5 });
  deliver({ hex: 'rgb(58, 123, 213)' });
  assert.deepStrictEqual(seen, ['#3a7bd5', '#3A7BD5']);
});

test('embedder endpoint never honours a workspace color, which only travels to the workspace', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.WORKSPACE_COLOR]: (msg) => seen.push(msg.hex) },
  });
  win.deliver({ source: frameWin, origin: 'https://agent-1.localhost', data: { type: contract.WORKSPACE_COLOR, hex: '#3a7bd5' } });
  assert.deepStrictEqual(seen, []);
});

test('embedder endpoint takes a request for the microphone, which carries nothing', () => {
  const frameWin = makeWindowDouble();
  const seen = [];
  contract.createEmbedderEndpoint({
    getFrameWindow: () => frameWin,
    isExpectedOrigin: () => true,
    handlers: { [contract.REQUEST_MICROPHONE]: (msg) => seen.push(msg.type) },
  });
  win.deliver({ source: frameWin, origin: 'https://chat.k3j9.shares.example', data: { type: contract.REQUEST_MICROPHONE } });
  assert.deepStrictEqual(seen, ['minds:request-microphone']);
});

test('workspace endpoint never honours a request for the microphone, which only travels to the embedder', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({ handlers: { [contract.REQUEST_MICROPHONE]: () => seen.push('workspace') } });
  win.deliver({ source: parentWin, origin: 'http://chrome', data: { type: contract.REQUEST_MICROPHONE } });
  assert.deepStrictEqual(seen, []);
});

test('workspace endpoint reads the microphone-on-request capability only as a boolean or absent', () => {
  const seen = [];
  contract.createWorkspaceEndpoint({
    handlers: { [contract.EMBEDDER_CAPABILITIES]: (msg) => seen.push(msg.grantsMicrophoneOnRequest) },
  });
  const deliver = (payload) =>
    win.deliver({
      source: parentWin,
      origin: 'http://chrome',
      data: { type: contract.EMBEDDER_CAPABILITIES, canPopOut: true, ...payload },
    });
  deliver({});
  deliver({ grantsMicrophoneOnRequest: true });
  deliver({ grantsMicrophoneOnRequest: false });
  deliver({ grantsMicrophoneOnRequest: 'yes' });
  deliver({ grantsMicrophoneOnRequest: 1 });
  assert.deepStrictEqual(seen, [undefined, true, false]);
});
