// Subzero — history walk for the providers that expose no list API.
//
// Claude and ChatGPT can be listed and fetched over their own backend APIs, so
// their history is walked inside the tab. Gemini, Grok and Muse cannot: the only
// way to read one of their conversations is to have it open. So this walks them
// from outside, in a tab of its own: list what the sidebar can reach, ask the
// server which of those it already has, then navigate to each missing one and
// capture it.
//
// The tab is always one this walk opened, never one the person is reading, and
// it is closed again when the walk ends. Every dependency is injected so the
// sequence can be tested without a browser.

/** Providers with no list API, whose history can only be read page by page. */
export const WALK_PROVIDERS = new Set(['gemini', 'grok', 'muse']);

/** A full walk asks the server for everything it has, so it can skip it. */
export const WALK_RECENT = 20000;

// A single-page app finishes loading long before its messages are rendered, so
// navigating waits for the tab to report complete and then settles a little.
const SETTLE_MS = 1500;
// Pause between conversations, so the walk is not hammering the provider.
const GAP_MS = 750;
const NAVIGATE_TIMEOUT_MS = 30000;

export const progressKey = (provider) => `backfill:${provider}`;

export function createWalker({
  openTab,
  closeTab,
  navigate,
  send,
  syncState,
  storage,
  sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
  log = console,
}) {
  const running = new Map();

  async function save(provider, progress) {
    await storage.set({
      [progressKey(provider)]: { ...progress, heartbeatAt: Date.now() },
    });
  }

  /** What the server already holds, as a set of provider conversation ids. */
  async function serverKnown(provider) {
    try {
      const state = await syncState(provider, { recent: WALK_RECENT });
      return new Set(Object.keys(state.conversations || {}));
    } catch (err) {
      // Without the server's answer every conversation looks missing, which
      // would resend the whole history. Refuse rather than do that.
      throw new Error(`Could not read what the server already has: ${err.message}`);
    }
  }

  async function captureOne(provider, tabId, item, progress) {
    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        await navigate(tabId, item.url, NAVIGATE_TIMEOUT_MS);
        await sleep(SETTLE_MS);
        const result = await send(tabId, { action: 'capture' });
        if (result?.ok === false) {
          // "No messages found" is an empty conversation, not a failure.
          if (/no messages/i.test(result.error || '')) {
            progress.empty++;
            return;
          }
          throw new Error(result.error || 'capture refused');
        }
        progress.queued++;
        return;
      } catch (err) {
        if (attempt === 2) {
          progress.failed++;
          progress.lastError = `${item.id}: ${err.message}`;
          log.warn?.(`[subzero] walk failed for ${provider} ${item.id}:`, err.message);
        }
      }
    }
  }

  /**
   * Walk one provider's history. Resolves with the final progress. A walk
   * already running for that provider is returned as-is rather than started
   * twice.
   */
  async function walk(provider, { startUrl }) {
    if (running.has(provider)) return { ...running.get(provider).progress, alreadyRunning: true };

    const progress = {
      mode: 'import', state: 'running', startedAt: Date.now(),
      checked: 0, unchanged: 0, queued: 0, empty: 0, failed: 0, lastError: null,
    };
    const job = { stop: false, progress };
    running.set(provider, job);
    let tab = null;

    try {
      await save(provider, progress);
      const known = await serverKnown(provider);

      tab = await openTab(startUrl);
      const listed = await send(tab.id, { action: 'listHistory' });
      if (!listed?.ok) throw new Error(listed?.error || 'could not list this history');
      const items = listed.items || [];

      for (const item of items) {
        if (job.stop) break;
        progress.checked++;
        if (known.has(item.id)) {
          progress.unchanged++;
          continue;
        }
        await captureOne(provider, tab.id, item, progress);
        await save(provider, progress);
        await sleep(GAP_MS);
      }
      progress.state = job.stop ? 'stopped' : 'done';
    } catch (err) {
      progress.state = 'error';
      progress.lastError = err.message;
    } finally {
      if (tab) {
        try { await closeTab(tab.id); } catch { /* already gone */ }
      }
      progress.finishedAt = Date.now();
      await save(provider, progress);
      running.delete(provider);
    }
    return progress;
  }

  function stop(provider) {
    const job = running.get(provider);
    if (!job) return false;
    job.stop = true;
    return true;
  }

  const isRunning = (provider) => running.has(provider);

  return { walk, stop, isRunning };
}
