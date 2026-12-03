# 15. Agents, messages and the board

Every coding session you run (Claude Code in a worktree, a firstmate crew member, Codex) can
register with subzero, start with one shared master prompt, message the others, take jobs you
dispatch from your phone, and show up as a little figure on a live board on your Mac.

**Time:** about 15 minutes. **You need:** a running server ([guide 5](05-put-it-online.md) or
[guide 14](14-run-on-your-mac-over-tailscale.md)) and a terminal on each machine whose agents
should join.

## 1. Connect each machine (once)

On the machine running the **server**, make a one-time code. `--agents` matters: a code made
without it (like the browser extension's) can save chats but can't drive agents.

```bash
uv run subzero pair-device --agents --device-name mbp
```

On the machine whose agents should join (it can be the same one):

```bash
subzero connect https://<your-server-address> --machine mbp
```

Paste the code when asked. **Success:** `Connected as mbp.` It also creates two files for you to
fill in, because every session starts with them:

| File | What to write | Example |
| --- | --- | --- |
| `~/.config/subzero/MEMORY.md` | Who you are, what you're learning, rules for agents | "Lessons: leave the key lines as TODO(you)." |
| `~/.config/subzero/MACHINES.md` | Your machines, their tailnet names and roles | `hetzner` runs long jobs; `mbp` has Obsidian |

Keep both short (about 40 lines). Never put passwords or tokens in them.

## 2. Install the hooks into Claude Code

```bash
subzero hooks install
```

This adds four hooks to `~/.claude/settings.json` (your other settings and hooks are kept, and the
original is saved as `settings.json.before-subzero`) plus three slash commands: `/dispatch`,
`/msg` and `/agents`. Start a new Claude Code session to load them. To undo:
`subzero hooks uninstall`. Use `--scope project` to install for one repo only.

What each hook does:

| When | It |
| --- | --- |
| A session starts | registers it, then adds the **master prompt**: subzero's rules, your MEMORY.md and MACHINES.md, where you left off in this project or lesson, and any messages waiting |
| You send a prompt | marks it working and adds any new messages from other sessions |
| A turn ends | marks it idle (a lesson's "your turn" stays up) |
| The session ends | marks it done; on the board it walks to the vault |

A hook never blocks Claude Code: if the server can't be reached it prints nothing and writes the
reason to `~/.cache/subzero/hook-errors.log`. These hooks follow Claude Code's documented hook
format (JSON on stdin; text printed at session start or prompt time is added to the context).

**See the master prompt yourself:** `subzero prompt` (add `--home lesson/cfa2` for a lesson).

## 3. Tell a folder what it is

Put a one-line `.subzero` file at the top of a repo or worktree with its home:

```bash
echo "lesson/zig" > ~/Code/zig-lessons/.subzero
echo "projects/portfolio-site" > ~/Code/portfolio-site/.subzero
```

Sessions started there get that home and its handoff. To move a live session, run
`subzero agent status working --home lesson/zig`.

## 4. Choose a home and an agent

Use an existing project name in chat, or pass a home such as `lesson/zig` or
`setup/tailscale` in the `home` field. Choose an agent with the dispatch
`target` field or the CLI `--to` option. Ordinary goal text uses automatic routing.

## 5. Dispatch work, send messages

```bash
subzero dispatch --home projects/portfolio-site --to claude "Add a dark mode toggle"
subzero dispatch --home lesson/zig "Scaffold the arena allocator lesson"      # Jev picks the agent
subzero dispatch --home setup/tailscale --ship "Tighten the ACL"             # still starts as scout: it's risky
subzero msg lesson/zig "use 0.15 syntax"                               # every session in that lesson
subzero msg me "PR #14 is ready"                                 # shows on your board and phone
subzero agents                                                   # who's running, open jobs
subzero inbox                                                    # messages for you
```

From your phone, ask any connected app: "Have Claude write the allocator test for my Zig lesson". It calls
the `dispatch` tool and tells you which agent got it.

**Scout or ship.** Jobs are `scout` (read, plan, report) unless you say `--ship`. Anything that
touches the network, credentials, deletion or deploys always starts as scout, so a bad ACL can't
lock you out of a machine.

**Picking up jobs.** A runner registers once and claims jobs for the agents it can run:

```bash
id=$(subzero agent start --harness firstmate --name crew)
subzero claim --as claude --session "$id"     # prints the job as JSON, or nothing
subzero done <job id> --result "PR #15"       # or --failed
```

A job is never left hanging. If a session ends before `subzero done`, its job is marked
**failed** with the reason. If a session stops reporting for a whole day (it crashed, or the
machine went to sleep for good), its job is marked failed the same way, and you can dispatch it
again.

**Pick a harness and model in Firstmate.** On the machine where the primary Firstmate runs,
update both the Subzero server and CLI, then run `subzero agent firstmate --install`. This
registers a check with Firstmate's existing watcher; keep the watcher armed. If another
runner auto-claims goal jobs from the same queue, stop that runner before testing the picker.

When goals are waiting, Firstmate shows a `tmux … attach` command at its next watcher check.
Run it in a separate terminal so you can keep using your current session. The picker lists
job IDs and goals, displays quota when you pick a job, and offers the defaults from
`config/crew-dispatch.json` or any supported harness and model you enter. `me` claims without
starting a harness. Confirm before anything is claimed. `q` leaves the current batch queued;
`r` shows it again. New goals can still be offered after `q`.

Firstmate launches selected workers with its normal permission-bypass adapters (Claude
requires `bypass`). Ship jobs still use the project's registered delivery and merge policy;
scout jobs still only report. The project must have a checkout under `~/Code`, an existing
managed parent under `~/Code/worktrees`, and Firstmate's scratch root must be under
`~/Code/.scratch`. Goals pinned to an existing workspace can be taken with `me`; the picker
does not relocate them. Command and session jobs stay with the separate runner below.

To try it, run `subzero dispatch --to crew --home projects/<repo> "Scout only: read the README and report its title"`.
Select its ID, harness and model, then confirm. The job should leave the waiting list when
claimed; the worker returns its actual result via `subzero done`, which the picker and board
show. Queue two goals to check that the second is still offered. To remove the hook, run
`bin/fm-check-unregister.sh subzero-dispatch` from the Firstmate home.

**Queuing a command (agents:exec).** A chat client holding the `agents:exec` scope can queue one
command for your machine (`agent_run "uv run pytest -q"` with a `worktree` like
`subzero/cli-exec`) or an interactive session (`agent_open`). The server only stores the job: the
runner on your machine claims it and is the only piece that touches a shell. The worktree must
exist under one of your `SUBZERO_EXEC_ROOTS` (by default `~/Code` and `~/Code/worktrees`);
anything else is refused before it is queued. Grant `agents:exec` by name in
`SUBZERO_CLIENT_SCOPE_POLICY`, only to your own CLI and harness clients: the `"*"` shorthand
deliberately excludes it, so a wildcard policy can never hand a chat app a shell. Results come
back through the same finish path as any job: an exit code plus the last 16 KB of output, and a
non-zero exit is a failure even when the output looks fine.

**Running the queued jobs (the runner).** `agent_run` and `agent_open` jobs are executed by
the runner on the target machine:

```bash
subzero agent run --as crew --once                 # claim at most one job, then exit
subzero agent run --as crew --loop --interval 2    # keep claiming until Ctrl-C
subzero agent run --as crew --pane w5W:p2          # where goal jobs with a space go
subzero agent run --as crew --open                 # goal jobs also open the repo via herdr-axi
subzero agent run --as crew --dry-run              # show the plan for queued jobs; claim nothing
```

The machine needs `tmux-axi` and `herdr-axi` on its PATH: every shell interaction goes
through those two CLIs, and the runner itself never invokes `tmux`, `herdr` or a raw shell.
It refuses to claim without `tmux-axi` installed, refuses to run as root, and needs a
registered session (`subzero agent start`) to claim with.

What each job kind does:

| Kind | The runner |
| --- | --- |
| `command` | Runs the command with `tmux-axi run` in the job's `cwd` and finishes with the real exit code plus the labelled output tail. A non-zero exit is `done` with that code: it is data, not a runner failure. Only a command that could not be run at all (tool missing, refused folder, timeout, unparseable output) is `failed`. |
| `session` | Opens `tmux-axi open` in a terminal window, session `subzero-<first 8 of the job id>`; when no window could be launched the detached session stays and the result says so. `first_command` is *typed* into the session for the human to review: Enter is sent only when the text ends with a newline, and the runner never executes it. |
| `goal` | Never executed. Without a `space` the runner prints the job for a human (and with `--open` opens the repo with `herdr-axi open`). With a `space` it submits the goal text to the one herdr pane holding an agent (`--pane` wins; an ambiguous pane list fails naming the panes rather than guessing). An `FM_TASK_ID` refusal from herdr-axi is surfaced verbatim. |

**Local re-validation.** The server resolved the `worktree` into a `cwd` under its own
`SUBZERO_EXEC_ROOTS`; the runner does not trust that word and re-validates the `cwd` on
arrival against its own `SUBZERO_EXEC_ROOTS` (set them on the runner machine too): it must
exist, be a directory, resolve inside a root, and not escape through a symlink. Cloud and
laptop do not trust each other's validation, the same discipline the Obsidian sync worker
applies to vault paths. A job the runner cannot place is finished `failed` with the reason,
and nothing runs.

## 6. Lessons where you type the important part

In a lesson folder (for example, `lesson/zig` or `lesson/cfa2`) the master prompt tells the agent to write the
scaffolding but leave the lines that teach the idea as `TODO(you): ...`, then run:

```bash
subzero agent status waiting "Type the comptime List(T) fn in src/list.zig:30"
```

(The prompt gives each session its id; it adds `--session <id>` so two sessions in one folder
never answer for each other.) The board shows a **Your turn** banner. Open the file in Neovim, type it, then tell the agent
"done". It checks your code, explains it, and carries on.

## 7. The board

```bash
subzero board
```

It opens `http://127.0.0.1:7777`: agents arrive at the dock, walk to their project or lesson room,
show **Your turn** when a lesson waits on you, and walk to the vault when their session ends, where
new notes land on the shelf. Queued jobs sit in their room with the agent they're for and how it
was chosen (`explicit`, `jev 0.82`, or `default`).

| Key | Does |
| --- | --- |
| `/` | focus the command bar |
| `d` | start a dispatch (`/d goal`) |
| `m` | start a message (`/m to text`); click an agent to fill its id |
| `/ship goal` | dispatch and make the change |
| `?` | help |

The board runs only on your machine (127.0.0.1) and never shows your device token to the page.

## 8. Where a note goes

| Kind of note | Where it goes |
| --- | --- |
| Something you or Claude should find later | The vault, through Subzero. The conversation is already in the database. |
| A job or a message for another agent | The board (`subzero dispatch`, `subzero msg`) |
| A list | A list app. Subzero does not keep lists. |
| Scratch from an agent run | The temporary run folder `scratch-run` creates under `~/Code/.scratch`. It is not memory. |

Herdr (tabs, panes, worktrees) is driven from the terminal. The browser extension captures chats
and can open a bridge session with a CLI when you ask it to. It does not click herdr on its own.
A worker on the always-on machine can pass a claimed job into a herdr pane with
`herdr pane send-text`.

## 9. Run one command on this Mac and see the result in the chat

`run_cli_on_mbp` does not use Herdr, Firstmate, or a coding harness, and it does not open a new
public URL. There are two ways the command can run:

- **The MCP server is on this Mac.** It starts a fresh detached tmux session on its own socket
  (`tmux -L subzero-cli`), runs the command as your user, and returns the exit code plus the output
  in the same chat.
- **The MCP server is anywhere else** (a cloud deployment, for example). The command is queued as
  a job for the machine named by `SUBZERO_CLI_MACHINE` (default `mbp`). That machine's runner
  (`subzero agent run --as crew --loop`, paired with `--agents`) claims only jobs for its own
  machine name, re-validates the directory against its own `SUBZERO_EXEC_ROOTS`, runs the command,
  and posts the result back. The chat waits briefly, then returns a job id; ask for that job and
  the app calls `cli_job_on_mbp`. This is the path a ChatGPT, Claude, Gemini or Grok browser or
  mobile session should use: the provider's cloud never has to reach the Mac directly.

The tool is hidden until the client is granted `cli:run` by name. `"*"` does not include it.
Add `"cli:run"` to that client's entry in `SUBZERO_CLIENT_SCOPE_POLICY` (by client id, or by app:
`chatgpt`, `claude`, `gemini`, `grok`), restart the server, and reconnect the app. Google sign-in
only proves who you are; it cannot grant this scope. Ask any connected app to call
`cli_status_on_mbp` to see which mode you are in, whether this client holds `cli:run`, and whether
the Mac's runner has been seen recently.

Say which command and which folder. A short command returns immediately. A long one returns a
job id; ask for that job and the app calls `cli_job_on_mbp`. With the local path, ask to keep the
session if you want to reattach:

```bash
tmux -L subzero-cli attach -t job-<id>
```

The command is not run with sudo, and it only starts inside a directory from `SUBZERO_EXEC_ROOTS`.

## When something goes wrong

| You see | What it means | Fix |
| --- | --- | --- |
| `Not connected. Run: subzero connect ...` | This machine has no device token. | Step 1. |
| `this device is not paired for agents` | The code was made without `--agents` (or it's the extension's token). | `subzero pair-device --agents`, then `subzero connect` again. |
| `That pairing code is wrong or expired` | Codes last a few minutes and work once. | Make a new one with `subzero pair-device`. |
| No master prompt in Claude Code | The hooks aren't installed, or the session started before you installed them. | `subzero hooks install`, then a new session. Check `~/.cache/subzero/hook-errors.log`. |
| `No session for this folder` | `agent status` couldn't tell which session you mean. | Run it inside the folder the session started in, or start one with `subzero agent start`. |
| `Unknown target 'x'` | `>x` isn't an agent subzero knows. | Use one of `claude codex grok gemini pi me crew`. |
| The board says `can't reach subzero` | The server is down or the Mac is asleep. | Wake the Mac or start the server; the board reconnects on its own. |
| `Port 7777 is busy` | Another board (or app) is using it. | `subzero board --port 7778`. |
| No `run_cli_on_mbp` tool | The chat client was not granted `cli:run`. | Add `"cli:run"` by name in `SUBZERO_CLIENT_SCOPE_POLICY`, restart, reconnect the app. `"*"` does not grant it. `cli_status_on_mbp` is visible without the grant and says this in words. |
| `The CLI runner will not run sudo` | The command started with sudo. | Run it as your user, or run sudo yourself in a terminal. |
| `resolves outside every configured exec root` | The folder is not under `SUBZERO_EXEC_ROOTS`. | Name a directory inside those roots. |
| The job stays `running` and no result arrives | No runner for that machine has claimed it. | On the Mac: pair with `subzero pair-device --agents`, then keep `subzero agent run --as crew --loop` running. `cli_status_on_mbp` shows when a runner was last seen. |
| `This process is not the Mac CLI runner` | An older server build answered. | Update and restart the server; current builds queue the job for the Mac's runner instead of refusing. |
