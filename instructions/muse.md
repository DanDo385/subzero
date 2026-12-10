# Muse setup

Muse reaches Subzero through the **browser extension only**. There is no
documented Subzero connector for Muse, and nothing to paste into the app.

## What this means

- A Muse chat is captured while its tab is open in a browser with the extension
  installed, paired and not paused.
- The extension's history walk can also pick up Muse chats you have not opened
  since it was switched on. Turn it on in the popup: it reads Muse's chat
  switcher, then walks your chats in a background tab of its own.
- Because Muse is read from the page, a redesign of muse.ai can break capture
  until the extension is updated.

## The main chat is one conversation

Muse's main chat at `https://muse.ai/` is a single continuous thread, and
Subzero stores it as one conversation with the id `main`. It grows as you use
it, so a long main chat shows as one row with many messages. That is correct,
not a sign that conversations were merged.

Side chats at `https://muse.ai/thread/<uuid>` are stored separately, each under
its own id.

## Muse shows no timestamps

Muse renders no message times, so Subzero cannot record when a Muse
conversation was last updated by Muse itself. That is why Muse rows carry no
`provider_updated_at`. It does not stop them being captured, and the history walk
decides what to skip by asking whether the server already has a chat rather than
by comparing times.

## Turning off Muse's own memory

Muse has no built-in memory setting to turn off. Subzero becomes its record of
what you have discussed once the extension is capturing.
