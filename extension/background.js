// Subzero — service worker.
// Owns the capture queue and its delivery, the periodic alarms, and routing
// popup requests to provider tabs.

import { enqueue, drain, retryFailed, getStatus } from './lib/queue.js';
import { sendToProviderTab, PROVIDER_HOSTS } from './lib/tabs.js';
import { getSyncState, isPaired } from './lib/api.js';
import { createWalker, WALK_PROVIDERS } from './lib/walk.js';

const PROCESS_ALARM = 'processQueue';
const SYNC_ALARM = 'periodicSync';
const WALK_ALARM = 'historyWalk';
// Keep the database current: every 2 minutes, each open Claude/ChatGPT tab
// fetches what changed since the server last saw it. When nothing changed
// this is one small list request per tab plus one to the server.
const SYNC_MINUTES = 2;
// Providers whose whole history can be listed (the others save the open page).
const HISTORY_PROVIDERS = new Set(['claude', 'chatgpt']);
// How many of the server's most recently updated conversations a sync asks for.
const SYNC_RECENT = 200;
// A full backfill needs every id the server already has, not just the newest
// few hundred: an id it cannot name looks unconfirmed, so the walk refetches the
// conversation and resends it. That was most of the traffic during an import,
// inserting nothing. Must stay at or below the server's own sync-state ceiling.
const BACKFILL_RECENT = 20000;
// The page-only providers are walked on a slow cadence, and only once asked for:
// the walk reads the page, so if a provider has redesigned its site the walk
// would open tabs and capture nothing. Off until a person turns it on.
const WALK_MINUTES = 360;
const PROVIDER_URLS = {
  claude: 'https://claude.ai',
  chatgpt: 'https://chatgpt.com',
  gemini: 'https://gemini.google.com',
  grok: 'https://grok.com',
  muse: 'https://muse.ai',
};

function ensureAlarms() {
  // Delivery retries (the queue applies its own per-item backoff).
  chrome.alarms.create(PROCESS_ALARM, { periodInMinutes: 0.5 });
  chrome.alarms.create(SYNC_ALARM, { periodInMinutes: SYNC_MINUTES });
  chrome.alarms.create(WALK_ALARM, { periodInMinutes: WALK_MINUTES });
}

chrome.runtime.onInstalled.addListener(() => {
  console.log('[subzero] Extension installed or updated');
  ensureAlarms();
  // Settings from before 0.2 that no longer mean anything.
  chrome.storage.local.remove(['fallbackUrl', 'lastSync']);
});

chrome.runtime.onStartup.addListener(() => {
  ensureAlarms();
  drain();
});

/** Every open tab, grouped by provider (in tab order). */
async function providerTabs() {
  const found = new Map();
  for (const tab of await chrome.tabs.query({})) {
    try {
      const provider = PROVIDER_HOSTS[new URL(tab.url || '').hostname];
      if (provider) found.set(provider, [...(found.get(provider) || []), tab]);
    } catch { /* malformed URL */ }
  }
  return found;
}

/** Start a sync ('sync') or full import ('backfill') in a provider's tab. */
async function startInTab(provider, tab, action) {
  let known = {};
  if (HISTORY_PROVIDERS.has(provider)) {
    // Fetch only what the database does not already have. Without the
    // server's answer a sync is pointless; an import falls back to what this
    // browser has delivered.
    try {
      // A sync stops at the first conversation already up to date, always
      // among the newest: it needs only the most recent few hundred. A
      // backfill walks everything, so it asks for everything.
      const options = action === 'sync'
        ? { recent: SYNC_RECENT }
        : { recent: BACKFILL_RECENT };
      known = (await getSyncState(provider, options)).conversations || {};
    } catch (err) {
      if (action === 'sync') throw err;
    }
  }
  return sendToProviderTab(tab.id, { action, known });
}

/** Resolve once a tab reports it has finished loading, or the timeout passes. */
function waitForComplete(tabId, timeoutMs) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(listener);
      reject(new Error('the tab did not finish loading'));
    }, timeoutMs);
    function listener(id, changeInfo, tab) {
      if (id !== tabId) return;
      if (tab?.status === 'removed' || changeInfo.status === 'complete') {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(listener);
        resolve();
      }
    }
    chrome.tabs.onUpdated.addListener(listener);
  });
}

const walker = createWalker({
  openTab: (url) => chrome.tabs.create({ url, active: false }),
  closeTab: (tabId) => chrome.tabs.remove(tabId),
  navigate: async (tabId, url, timeoutMs) => {
    await chrome.tabs.update(tabId, { url });
    await waitForComplete(tabId, timeoutMs);
  },
  send: (tabId, message) => sendToProviderTab(tabId, message),
  syncState: (provider, options) => getSyncState(provider, options),
  storage: chrome.storage.local,
});

/** Walk one page-only provider's history in a tab of its own. */
async function walkHistory(provider) {
  if (!WALK_PROVIDERS.has(provider)) {
    throw new Error(`${provider} does not need a page walk.`);
  }
  if (!(await isPaired())) throw new Error('This browser is not paired.');
  const progress = await walker.walk(provider, { startUrl: PROVIDER_URLS[provider] });
  drain();
  return { ok: progress.state !== 'error', provider, scope: 'history', ...progress };
}

/** The automatic walk: every page-only provider, only when it was asked for. */
async function periodicWalk() {
  const { isPaused, historyWalk } = await chrome.storage.local.get(['isPaused', 'historyWalk']);
  if (isPaused || !historyWalk || !(await isPaired())) return;
  for (const provider of WALK_PROVIDERS) {
    if (walker.isRunning(provider)) continue;
    walkHistory(provider).catch((err) =>
      console.debug(`[subzero] history walk skipped for ${provider}:`, err.message));
  }
}

async function periodicSync() {
  const { isPaused } = await chrome.storage.local.get('isPaused');
  if (isPaused || !(await isPaired())) return;
  for (const [provider, tabs] of await providerTabs()) {
    // One tab can list a whole history; the other providers save what each
    // open tab shows (Muse's main chat and side chats, several Grok chats).
    const work = HISTORY_PROVIDERS.has(provider)
      ? [startInTab(provider, tabs[0], 'sync')]
      : tabs.map((tab) => sendToProviderTab(tab.id, { action: 'capture', automatic: true }));
    // A tab still loading, signed out or without access is simply skipped.
    for (const w of work) {
      w.catch((err) => console.debug(`[subzero] sync skipped for ${provider}:`, err.message));
    }
  }
}

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === PROCESS_ALARM) await drain();
  if (alarm.name === SYNC_ALARM) await periodicSync();
  if (alarm.name === WALK_ALARM) await periodicWalk();
});

async function tabFor(provider) {
  if (!Object.values(PROVIDER_HOSTS).includes(provider)) {
    throw new Error(`Unknown provider: ${provider}`);
  }
  const tab = (await providerTabs()).get(provider)?.[0];
  if (!tab) throw new Error(`Open ${provider} in a tab and sign in first.`);
  return tab;
}

chrome.runtime.onMessage.addListener((request, _sender, sendResponse) => {
  const reply = (promise) => {
    promise.then(sendResponse).catch((err) => sendResponse({ ok: false, error: err.message }));
    return true; // async response
  };

  switch (request.action) {
    case 'capture': {
      const payload = { ...request.payload, _capturedAt: new Date().toISOString() };
      return reply(enqueue(payload).then((info) => {
        drain(); // deliver now; do not make the tab wait for the server
        return { ok: true, ...info };
      }));
    }
    case 'captureTab':
      return reply(sendToProviderTab(request.tabId, { action: 'capture' }));
    case 'backfill':
      // The page-only providers open a tab of their own and walk it, so they do
      // not need one to be open already.
      if (WALK_PROVIDERS.has(request.provider)) return reply(walkHistory(request.provider));
      return reply(tabFor(request.provider).then((tab) => startInTab(request.provider, tab, 'backfill')));
    case 'walkHistory':
      return reply(walkHistory(request.provider));
    case 'setHistoryWalk':
      return reply(chrome.storage.local
        .set({ historyWalk: Boolean(request.enabled) })
        .then(() => ({ ok: true, historyWalk: Boolean(request.enabled) })));
    case 'syncNow':
      return reply(periodicSync().then(() => ({ ok: true })));
    case 'stopImport':
      if (WALK_PROVIDERS.has(request.provider)) {
        return reply(Promise.resolve({
          ok: true, provider: request.provider, stopping: walker.stop(request.provider),
        }));
      }
      return reply(tabFor(request.provider).then((tab) =>
        chrome.tabs.sendMessage(tab.id, { action: 'stopImport' })));
    case 'getStatus':
      return reply(getStatus());
    case 'drain':
      return reply(drain().then(() => getStatus()));
    case 'retryFailed':
      return reply(retryFailed().then((count) => {
        drain();
        return { ok: true, count };
      }));
    case 'setPaused':
      return reply(chrome.storage.local.set({ isPaused: Boolean(request.paused) }).then(() => {
        if (!request.paused) drain();
        return { ok: true };
      }));
    default:
      return false;
  }
});

console.log('[subzero] Service worker ready');
