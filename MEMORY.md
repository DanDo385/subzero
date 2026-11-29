# Memory

Durable facts for agents working in this repo. Design lives in `AGENTS.md` and
`docs/architecture.md`. Personal deployment values stay out of this file.

## Chat standing context

`context_bootstrap` sends five dotfiles documents, in order: `subzero/CONTEXT.md`,
`subzero/SOUL.md`, `subzero/AGENTS.md`, `subzero/MEMORY.md`, and `MACHINES.md`.
The block is capped at 8,000 characters. The header, voice, and chat rules stay
whole. A long machines file is the part that is cut. `context_read_guidance`
with document `machines` returns the rest.

Grok and ChatGPT have been observed to call `context_bootstrap` and stop.
Memory and machines have to be in that response, or those apps do not see them.
Claude and Gemini also call `context_read_guidance`.

`source` is `local` when `SUBZERO_DOTFILES_ROOT` names a checkout on that
machine, and `github` when the process reads the published ref. The content id
on the Loaded line is the first 12 hex digits of the file's SHA-256.

Verified on the Mac server on 2026-11-27: one `context_bootstrap` returned all
five, with `MACHINES.md` marked cut. The code is `bc706a4` in this repo. The
chat copies of the header and rules are `372d4bb` in `DanDo385/dotfiles`.
