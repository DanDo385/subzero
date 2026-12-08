// Regression tests for the page-only history walk. Run: node --test tests/unit/*.test.js
const { test } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const root = path.resolve(__dirname, '../..');
const moduleUrl = (file) => pathToFileURL(path.join(root, file)).href;

const ITEMS = [
  { id: 'have-1', url: 'https://grok.com/c/have-1', title: 'Already stored' },
  { id: 'new-1', url: 'https://grok.com/c/new-1', title: 'Missing one' },
  { id: 'new-2', url: 'https://grok.com/c/new-2', title: 'Missing two' },
];

/** A walker over fakes. `known` is what the server says it already has. */
async function harness({ known = ['have-1'], list = ITEMS, capture = () => ({ ok: true }) } = {}) {
  const { createWalker } = await import(moduleUrl('lib/walk.js'));
  const state = { opened: [], closed: [], navigated: [], captured: [], sent: [] };
  const storage = {};
  const walker = createWalker({
    openTab: async (url) => { state.opened.push(url); return { id: 7 }; },
    closeTab: async (id) => { state.closed.push(id); },
    navigate: async (id, url) => { state.navigated.push(url); },
    send: async (id, message) => {
      state.sent.push(message.action);
      if (message.action === 'listHistory') return { ok: true, items: list };
      if (message.action === 'capture') {
        const result = capture(message);
        state.captured.push(result);
        return result;
      }
      return { ok: true };
    },
    syncState: async () => ({ conversations: Object.fromEntries(known.map((k) => [k, null])) }),
    storage: {
      get: async (key) => ({ [key]: storage[key] }),
      set: async (values) => { Object.assign(storage, values); },
    },
    sleep: async () => {},
    log: { warn() {} },
  });
  return { walker, state, storage };
}

test('the walk captures only what the server does not already have', async () => {
  const { walker, state } = await harness();
  const progress = await walker.walk('grok', { startUrl: 'https://grok.com' });

  assert.equal(progress.state, 'done');
  assert.equal(progress.checked, 3);
  assert.equal(progress.unchanged, 1);
  assert.equal(progress.queued, 2);
  assert.equal(progress.failed, 0);
  assert.deepEqual(state.navigated, [
    'https://grok.com/c/new-1',
    'https://grok.com/c/new-2',
  ]);
  assert.deepEqual(state.opened, ['https://grok.com']);
  assert.deepEqual(state.closed, [7]);
});

test('the walk always opens its own tab and always closes it', async () => {
  const { walker, state } = await harness({ known: [] });
  await walker.walk('gemini', { startUrl: 'https://gemini.google.com' });
  assert.deepEqual(state.opened, ['https://gemini.google.com']);
  assert.deepEqual(state.closed, [7]);
});

test('a failed listing still closes the tab and records the error', async () => {
  const { createWalker } = await import(moduleUrl('lib/walk.js'));
  const closed = [];
  const walker = createWalker({
    openTab: async () => ({ id: 9 }),
    closeTab: async (id) => { closed.push(id); },
    navigate: async () => {},
    send: async () => ({ ok: false, error: 'could not list this history' }),
    syncState: async () => ({ conversations: {} }),
    storage: { get: async () => ({}), set: async () => {} },
    sleep: async () => {},
    log: { warn() {} },
  });

  const progress = await walker.walk('muse', { startUrl: 'https://muse.ai' });
  assert.equal(progress.state, 'error');
  assert.match(progress.lastError, /could not list/);
  assert.deepEqual(closed, [9]);
});

test('an unreadable sync-state refuses the walk rather than resending everything', async () => {
  const { createWalker } = await import(moduleUrl('lib/walk.js'));
  let opened = 0;
  const walker = createWalker({
    openTab: async () => { opened++; return { id: 1 }; },
    closeTab: async () => {},
    navigate: async () => {},
    send: async () => ({ ok: true, items: ITEMS }),
    syncState: async () => { throw new Error('server unreachable'); },
    storage: { get: async () => ({}), set: async () => {} },
    sleep: async () => {},
    log: { warn() {} },
  });

  const progress = await walker.walk('grok', { startUrl: 'https://grok.com' });
  assert.equal(progress.state, 'error');
  assert.match(progress.lastError, /Could not read what the server already has/);
  assert.equal(opened, 0);
});

test('an empty conversation is counted as empty, not as a failure', async () => {
  const { walker } = await harness({
    known: [],
    capture: () => ({ ok: false, error: 'No messages found. Open a conversation and try again.' }),
  });
  const progress = await walker.walk('muse', { startUrl: 'https://muse.ai' });
  assert.equal(progress.state, 'done');
  assert.equal(progress.empty, 3);
  assert.equal(progress.failed, 0);
  assert.equal(progress.queued, 0);
});

test('a refused capture is retried once, then counted as failed', async () => {
  let attempts = 0;
  const { walker } = await harness({
    known: ['have-1'],
    capture: () => { attempts++; return { ok: false, error: 'Capture failed: no conversation ID' }; },
  });
  const progress = await walker.walk('grok', { startUrl: 'https://grok.com' });
  assert.equal(progress.failed, 2);
  assert.equal(progress.queued, 0);
  assert.equal(attempts, 4);
  assert.match(progress.lastError, /new-2/);
});

test('Stop ends the walk after the conversation it is on', async () => {
  const { walker, state } = await harness({ known: [] });
  const original = walker.walk;
  const walking = original('grok', { startUrl: 'https://grok.com' });
  assert.equal(walker.isRunning('grok'), true);
  assert.equal(walker.stop('grok'), true);
  const progress = await walking;

  assert.equal(progress.state, 'stopped');
  assert.equal(state.navigated.length, 0);
  assert.deepEqual(state.closed, [7]);
  assert.equal(walker.isRunning('grok'), false);
});

test('a second walk for the same provider does not start twice', async () => {
  const { walker } = await harness({ known: [] });
  const first = walker.walk('grok', { startUrl: 'https://grok.com' });
  const second = await walker.walk('grok', { startUrl: 'https://grok.com' });
  assert.equal(second.alreadyRunning, true);
  await first;
});

test('progress is written in the shape the popup renders', async () => {
  const { walker, storage } = await harness({ known: ['have-1'] });
  await walker.walk('grok', { startUrl: 'https://grok.com' });
  const progress = storage['backfill:grok'];
  assert.equal(progress.mode, 'import');
  assert.equal(progress.state, 'done');
  assert.equal(progress.checked, 3);
  assert.equal(progress.queued, 2);
  assert.equal(progress.unchanged, 1);
  assert.ok(progress.heartbeatAt > 0);
  assert.ok(progress.finishedAt > 0);
});
