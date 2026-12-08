// Regression tests for the page-only providers' history listing.
// Run: node --test tests/unit/*.test.js
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');
const read = (file) => fs.readFileSync(path.join(root, file), 'utf8');
const plain = (value) => JSON.parse(JSON.stringify(value));

/** A link element: href plus visible text. */
const link = (href, text = '') => ({
  getAttribute: (name) => (name === 'href' ? href : null),
  textContent: text,
});

/**
 * Run a provider module against a fake sidebar. `grow` is how many extra
 * conversations appear each time the sidebar is scrolled to the end.
 */
function sidebarPage({ module, host, links, grow = 0, extra = {} }) {
  let round = 0;
  const all = [...links];
  const sidebar = {
    get scrollHeight() { return 100 + (all.length * 10); },
    clientHeight: 100,
    scrollTop: 0,
    querySelector: () => null,
    querySelectorAll: (selector) => {
      const wanted = selector.includes('/app/') ? '/app/' : null;
      return all.filter((item) => !wanted || item.getAttribute('href').includes(wanted));
    },
  };
  const context = vm.createContext({
    URL,
    setTimeout: (fn) => { round++; for (let i = 0; i < grow; i++) all.push(link(`/app/late-${round}-${i}`, `Late ${i}`)); fn(); },
    clearTimeout: () => {},
    document: { querySelector: (selector) => (selector.includes('side-nav') || selector === 'nav' || selector.includes('sidebar') ? sidebar : null), querySelectorAll: () => [] },
    window: { location: { origin: `https://${host}`, hostname: host, pathname: '/' } },
    ...extra,
  });
  vm.runInContext(read(module), context);
  return context.__subzeroProviders[path.basename(module, '.js')];
}

test('gemini lists every conversation as an absolute url', async () => {
  const gemini = sidebarPage({
    module: 'providers/gemini.js',
    host: 'gemini.google.com',
    links: [
      link('/app/abc123', 'First'),
      link('/app/abc123', 'First again'),
      link('/app/def456', 'Second'),
    ],
  });
  assert.deepEqual(plain(await gemini.listHistory()), [
    { id: 'abc123', url: 'https://gemini.google.com/app/abc123', title: 'First' },
    { id: 'def456', url: 'https://gemini.google.com/app/def456', title: 'Second' },
  ]);
});

test('gemini keeps scrolling until the virtualised sidebar stops growing', async () => {
  const gemini = sidebarPage({
    module: 'providers/gemini.js',
    host: 'gemini.google.com',
    links: [link('/app/first', 'First')],
    grow: 1,
  });
  const items = plain(await gemini.listHistory());
  assert.equal(items[0].id, 'first');
  assert.ok(items.length > 1, 'conversations loaded by scrolling are listed too');
});

test('gemini listConversations still answers in the shape the tests expect', async () => {
  const gemini = sidebarPage({
    module: 'providers/gemini.js',
    host: 'gemini.google.com',
    links: [link('/app/abc123', 'First')],
  });
  assert.deepEqual(plain(await gemini.listConversations()), [
    { id: 'abc123', title: 'First', created_at: null, updated_at: null },
  ]);
});

test('grok lists both of its conversation url shapes', async () => {
  const grok = sidebarPage({
    module: 'providers/grok.js',
    host: 'grok.com',
    links: [
      link('/c/one', 'One'),
      link('/chat/two', 'Two'),
      link('/settings', 'Not a conversation'),
    ],
  });
  assert.deepEqual(plain(await grok.listHistory()), [
    { id: 'one', url: 'https://grok.com/c/one', title: 'One' },
    { id: 'two', url: 'https://grok.com/chat/two', title: 'Two' },
  ]);
});

/** Muse's page: thread links already rendered, plus an optional switcher. */
function musePage({ threads = [], trigger = null }) {
  const context = vm.createContext({
    URL,
    setTimeout: (fn) => fn(),
    clearTimeout: () => {},
    document: {
      querySelector: (selector) => (selector.includes('switcher') ? trigger : null),
      querySelectorAll: (selector) => (selector.includes('/thread/') ? threads : []),
    },
    window: { location: { origin: 'https://muse.ai', hostname: 'muse.ai', pathname: '/' } },
  });
  vm.runInContext(read('providers/muse.js'), context);
  return context.__subzeroProviders.muse;
}

test('muse always lists the main chat, even with nothing else on the page', async () => {
  const muse = musePage({});
  assert.deepEqual(plain(await muse.listHistory()), [
    { id: 'main', url: 'https://muse.ai/', title: 'Muse main chat' },
  ]);
});

test('muse lists the side chats already rendered', async () => {
  const muse = musePage({
    threads: [
      link('/thread/91d1dca1-89bd-4355-8fbd-d74011f5a319', 'Career plan'),
      link('/thread/91d1dca1-89bd-4355-8fbd-d74011f5a319', 'Duplicate'),
      link('/thread/short', 'Not a thread id'),
    ],
  });
  assert.deepEqual(plain(await muse.listHistory()), [
    { id: 'main', url: 'https://muse.ai/', title: 'Muse main chat' },
    {
      id: '91d1dca1-89bd-4355-8fbd-d74011f5a319',
      url: 'https://muse.ai/thread/91d1dca1-89bd-4355-8fbd-d74011f5a319',
      title: 'Career plan',
    },
  ]);
});

test('muse opens the switcher only when no thread link is rendered', async () => {
  let clicked = 0;
  const threads = [];
  const trigger = {
    click: () => {
      clicked++;
      threads.push(link('/thread/23acbadf-e5cf-435c-882f-05bb48e95913', 'Opened chat'));
    },
  };
  const muse = musePage({ trigger, threads });
  const items = plain(await muse.listHistory());
  assert.equal(clicked, 1);
  assert.deepEqual(items.map((item) => item.id), ['main', '23acbadf-e5cf-435c-882f-05bb48e95913']);
});

test('muse does not touch the page when thread links are already there', async () => {
  let clicked = 0;
  const trigger = { click: () => { clicked++; } };
  const muse = musePage({
    trigger,
    threads: [link('/thread/91d1dca1-89bd-4355-8fbd-d74011f5a319', 'Career plan')],
  });
  await muse.listHistory();
  assert.equal(clicked, 0);
});
