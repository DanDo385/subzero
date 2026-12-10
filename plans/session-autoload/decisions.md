# Open decisions

Each of these changes what gets built next, or is a production write that needs an
explicit yes.

## 1. Gemini and Grok DOM capture: alive or rotted? (blocks WS-B)

Open a Gemini tab and a Grok tab, send a message in each, and check the popup's
delivery status. A delivery means the selectors work and WS-B is usable as built.
Nothing means they have rotted, and that becomes a separate fix to do first.

This is the only thing blocking further work on the history walk.

## 2. Does Muse have a working Subzero connector?

The repo says no: there is no `instructions/muse.md`, no Muse row in the connector
table, and no mention in guide 06. `instructions/shared.md` still claims a Muse
instruction field, which this plan corrects.

If Muse does have a connector, then it can carry a session workflow like the others
and the Muse history walk becomes less urgent. If not, the extension is Muse's only
path and the walk is the only way to get Muse history.

## 3. Internal-API route before the DOM walk?

WS-B as built is the background-tab DOM walk. The alternative is to add
`listPage`/`fetchConversation` to `gemini.js`, `grok.js` and `muse.js`, mirroring
`chatgpt.js` and `claude.js`. If those endpoints hold, the three become
`HISTORY_PROVIDERS` and `periodicSync` handles everything with no new machinery.

Both modules rejected the API route on purpose ("batchExecute RPC is too fragile",
"Grok's REST API is poorly documented"), and there is no prior art in the repo. A
spike in a signed-in tab would settle it in about an hour.

## 4. Automatic walk cadence and consent

The walk opens and navigates a tab by itself. It is built to use a dedicated
inactive tab, never the one being read, and to respect Pause. It currently defaults
to off until this is decided.

Choose: the cadence (every 6 hours while the browser is idle is the suggestion), and
whether it is on by default or opt-in.

## 5. Grok write-approval behaviour

`connector.md` records that Claude asks before the first use of each write tool,
Gemini asks before every write, and ChatGPT confirms writes. It says nothing about
Grok. That decides whether Grok can carry a frequent `session_update` or, like
Gemini, should get checkpoint-and-close only. It is currently treated as
checkpoint-and-close only, which is the safe choice.

## 6. The `provider_updated_at` backfill

The original plan proposed a migration backfilling `provider_updated_at` from the
newest message timestamp. **It was not implemented, deliberately.**

Message timestamps are provider-derived for imported rows but are ingest time for
extension captures whose messages carry no timestamp, so a blanket backfill would
write a false value into a column that means "the provider's own last update".

The waste is fixed without it, by raising the `sync_state` cap so a full backfill
sees everything the server already has. If a real backfill is still wanted, it
should be scoped to rows whose message timestamps are genuinely provider-derived,
which needs a way to tell them apart.
