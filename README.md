# hive-cli

**Hive** - Multi-agent worktree management CLI.

## Overview

`hive` is a CLI tool for managing AI coding agents and git worktrees for parallel development. It provides a unified interface for launching AI agents, managing Zellij sessions, and coordinating multi-agent workflows.

## Installation

Install from GitHub with `uv` (recommended):

```bash
uv tool install --from git+https://github.com/igrybkov/hive.git hive-cli
```

Or with `pipx`:

```bash
pipx install git+https://github.com/igrybkov/hive.git
```

For local development, install editable from a checkout:

```bash
uv tool install -e /path/to/hive
```

If you use [igrybkov/dotfiles](https://github.com/igrybkov/dotfiles), the `agents`
profile installs `hive` for you via `./dotfiles install pipx`.

## Commands

### `hive run`

Run an AI coding agent in the current directory.

```bash
hive run                      # Auto-detect and run agent
hive run --resume             # Resume most recent conversation
hive run -r                   # Short form of --resume
hive run -a claude            # Use Claude specifically
HIVE_AGENT=gemini hive run         # Use Gemini via env var

# Worktree integration
hive run -w=-                 # Interactive worktree selection, then run
hive run -w feature-123       # Run in specific worktree

# Auto-restart mode
hive run --restart            # Interactive worktree selection + auto-restart
hive run --restart -w main    # Auto-restart in main repo (no re-selection)
hive run --restart -w feat    # Auto-restart in specific worktree
hive run --restart --restart-delay 2  # Add 2s delay between restarts
hive run -r --restart         # Resume with auto-restart

# Config profiles (multiple accounts side-by-side)
hive run -p work              # Use 'work' config profile for the agent
hive run --profile personal   # Use 'personal' config profile
HIVE_AGENT_PROFILE=work hive run  # Via env var
```

**Options:**

- `-a, --agent TEXT`: Specific agent to use (overrides auto-detection)
- `-w, --worktree TEXT`: Run in worktree. Use `-` for interactive selection, or specify branch name
- `-r, --resume`: Resume most recent conversation (falls back to new session if none)
- `--restart`: Auto-restart the agent after it exits. Implies `-w=-` for interactive worktree selection
- `--restart-delay FLOAT`: Delay in seconds between restarts (default: 0)
- `-p, --profile TEXT`: Agent config profile to use (see [Config Profiles](#config-profiles))

#### Pane state sockets

Inside a Zellij session every `hive run` serves its pane's state on a Unix
socket at `$XDG_RUNTIME_DIR/hive/<session>/<pane>.sock` (or
`/tmp/hive-$UID/hive/<session>/<pane>.sock` when `XDG_RUNTIME_DIR` is unset)
and removes it when it exits. The state is one JSON object — pane and tab
ids, pane number and label, agent, profile, branch, worktree path, status
(`selecting`, `starting`, `running`, `busy`, `waiting`, `idle`, `done`,
`exited`), agent pid — and it drives the pane title and the tab name. Read it
with `nc -U <socket>`: the first line is the current state; send
`{"op":"subscribe"}` to follow changes, or
`{"op":"set","fields":{"status_text":"[x]"}}` to change it, which is what
`hive zellij set-status` does.

#### Agent hooks

Set `hooks.enabled: true` and `hive run` wires each agent's own hook/notify
mechanism to a tiny `hive-hook` executable, so the pane's `status` (and with
it the tab name and the control plane's status column) reflects busy /
waiting-for-permission / idle / done instead of only running / exited.
`hive-hook` is stdlib-only, does one socket write, and always exits `0` — a
failing hook never blocks or annoys the agent. For Claude, the pane's first
prompt also becomes its `summary` (first-prompt-wins: later prompts don't
overwrite it) — the control plane's task column shows it ahead of a `hive
task` assignment or a task.local.md title.

```yaml
hooks:
  enabled: true # off by default
```

hive never edits your global agent settings — it injects hook config three
different ways depending on the agent:

| Agent          | Wiring                                            | Notes                                                  |
| -------------- | -------------------------------------------------- | ------------------------------------------------------- |
| `claude`       | `--settings '{"hooks":{...}}'` on every launch     | Merges with `~/.claude/settings.json`; doesn't touch it |
| `codex`        | `-c notify=["<hive-hook>","codex"]` on every launch | **Replaces** any `notify` you've set in `config.toml` while hooks are enabled — hive doesn't merge notify |
| `gemini`       | Merged into the profile's `.gemini/settings.json`  | Only for a **named** `--profile`; your real `~/.gemini/settings.json` is never touched |
| `copilot`      | Not wired                                          | Copilot's hooks live in the repo's `.github/hooks`, outside hive's reach |
| `agent`/`cursor-agent` | Not wired                                  | `CURSOR_CONFIG_DIR` doesn't relocate `hooks.json`      |

For Claude and Codex ("cli" mode), hooks apply to every launch of that agent.
For Gemini ("profile" mode), they only apply when you pass `-p`/`--profile`
with a named profile (`hive run -p work`) — running with the default profile
never touches your real Gemini config. Each agent's wiring mode is
configurable per-agent under `agents.configs.<name>.hooks.mode`
(`cli` | `profile` | `unsupported`).

#### Task brief in issue worktrees

A worktree made from a GitHub issue has `.claude/task.local.md`. When an agent
starts there, it gets a short brief without being asked:

```
Task: #42 Fix the login redirect. Run `hive ticket show 42` for the current state.
```

The brief also carries `.claude/HANDOFF.md` when that file has content.
Claude gets it from a SessionStart hook (`hive-hook task`, sent in the same
`--settings` as the status hooks; a resumed session gets nothing new). The
other agents get it as their first prompt, using
`agents.configs.<name>.prompt_args` (for example `["-i", "{prompt}"]` for
Copilot). The prompt goes in only when you pass no arguments of your own.
Without a task file, nothing changes: every agent starts exactly as before.
Turn it off with `hooks.task_context: false`.

`hive ticket show <ref>` prints the issue's live text, labels and comments.
`<ref>` is `42`, `#42` or `gh:owner/repo#42`.

### `hive zellij`

Open Zellij with an AI agent layout.

```bash
hive zellij                          # Auto-detect agent
hive zellij -a claude                # Use Claude specifically
hive zellij --restart                # Auto-restart after Zellij exits
hive zellij --restart --restart-delay 1  # Restart with 1s delay
HIVE_AGENT=gemini hive zellij             # Use Gemini via env var
```

**Options:**

- `-a, --agent TEXT`: Specific agent to use (overrides auto-detection)
- `--restart`: Auto-restart Zellij after it exits
- `--restart-delay FLOAT`: Delay in seconds between restarts (default: 0)

#### Session layout

The default `zellij.layout: "agent"` renders one agent pane running
`hive run --restart`, plus a `hive status --watch` board controlled by
`zellij.control_plane`: `tab` (the default) gives it its own dedicated first
tab (full, uncompacted), created right away alongside the agents tab, which
starts at tab 2 and is the one focused on attach; `right` nests a `--compact`
pane under the agent pane's own column instead (that pane on top, the control
plane at the bottom); `bottom` gives it a full-width `--compact` row under
the agent pane; `none` omits it entirely. `tab` renders **two tabs** total;
every other value renders one. It re-renders on every `hive zellij` start —
there's no static file to edit. More agents are added on demand (see below).
Further agent tabs and tool tabs are opened
on demand (see `layout/tabs.py:BUNDLED` for the bundled tool tabs — `teams`,
`shell`, `workflow`, `git`, `tests`, `nvim`); add your own or override a
bundled one with `tabs:` in config (see below).

The old 16-pane hand-maintained session is still available:

```yaml
zellij:
  layout: "agent-16"
```

#### Agent-pane layout: grows with the pane count

A fresh agents tab always starts with exactly one agent pane. `Alt n` (or
`hive pane new`, or the control plane's `n`) adds another to the *current*
tab, however many it already has. It never opens a new tab on its own. To get
a new tab, use `Alt Shift n` (or `hive tab agents`), which opens a one-pane
agents tab.

The tab reshapes itself by pane count:

| Agent panes | Layout                                                             |
| ----------- | ------------------------------------------------------------------ |
| 1           | Full screen                                                        |
| 2           | Side by side (`split`)                                             |
| 3           | Grid: two side by side on top, one full-width below (`grid`)       |
| 4 or more   | The same grid, with the bottom slot turned into a stack (`grid-stacked`) |

The top two panes stay put as agents 4, 5, … join the stack in the bottom
slot. Closing a pane walks the same steps back: `grid-stacked`, then `grid`,
then `split`, then full screen.

This applies to `control_plane: "tab"` (the default) and `"none"`. With
`"right"` or `"bottom"` the layout is not count-driven. Under the tmux
backend every new pane still splits into the current tab, but tmux gets no
grid or stack: each pane past the second splits narrower.

To pick a different shape by hand, press `Alt [` / `Alt ]` (see below).

#### Hotkeys

The rendered `"agent"` session ships five hotkeys — the user's own Zellij
config is never touched. All but one work without a `clear-defaults` and
without overriding any of the user's own bindings; `new_agent_pane` is the
deliberate exception: it replaces Zellij's own default `Alt n` ("new pane")
binding for the life of the session, so the muscle-memory "new pane" key
opens a hive-managed agent pane instead of a blank shell.

| Default key   | Action                       | Runs                                |
| ------------- | ----------------------------- | ------------------------------------- |
| `Alt n`       | New agent pane                 | `hive pane new`                       |
| `Alt Shift n` | New agents tab                 | `hive tab agents`                     |
| `Alt Shift s` | Floating shell here             | `hive wt exec --here -- $SHELL`       |
| `Alt m`       | Toggle control plane            | `hive status --toggle`                |
| `Alt Shift w` | Floating shell, pick a worktree | `hive wt exec --worktree - -- $SHELL` |

Change or disable them under `zellij.keybinds` in config (see
[`zellij.keybinds`](#zellijkeybinds) below) — set a key to `null` to disable
just that one binding, or `enabled: false` to disable all five.

#### Cycling a tab's layout

`Alt [` and `Alt ]` step through the layouts that fit the current tab. hive
supplies `split`, `grid`, `grid-stacked` and `stacked` (the whole tab as one
stack) for the `"agent"` session, and every tab opened in it inherits them.
These are Zellij's own previous/next swap-layout keys, so hive adds no
binding. If your own config uses `clear-defaults`, bind them yourself:
`bind "Alt [" { PreviousSwapLayout; }` and `bind "Alt ]" { NextSwapLayout; }`.

Each layout only fits certain pane counts, so there is usually nothing to
cycle to. `split` fits exactly 2 panes, `grid` exactly 3, and `grid-stacked`
and `stacked` fit 4 or more. With 4 or more panes, `Alt ]` toggles between
the two.

With `zellij.control_plane: "right"` or `"bottom"` cycling is off. The
status pane has a fixed size, and the layouts would flatten it.

Tool tabs (bundled and user-defined) and agent panes also open on demand
outside the hotkeys, via `hive tab`/`hive pane` — see below.

#### `hive zellij layout-path`

Print the resolved path (or name) for a Zellij layout — useful for running
`zellij --layout <path>` by hand. `agent` renders and writes its session
file on every call (there's nothing to look at until you do); `agent-16`
and other bundled/path/passthrough values are static, as before.

```bash
hive zellij layout-path              # render+resolve the configured layout
hive zellij layout-path agent        # render+resolve the "agent" layout
hive zellij layout-path agent-16     # the old 16-pane session file
zellij --layout (hive zellij layout-path)   # fish
```

### `hive session` and the tmux backend

`hive session` is the backend-neutral counterpart to `hive zellij`: it picks
Zellij or tmux the same way `get_mux()` does everywhere else — `mux.backend`
in config, `HIVE_MUX_BACKEND`, or the multiplexer the process is already
inside — falling back to Zellij when none of those apply and nothing is
running yet (the same "starting fresh" experience `hive zellij` has always
had, since `mux.backend: auto` alone can't tell you which multiplexer to
*start*).

```bash
hive session                          # Auto-detect agent and backend
HIVE_MUX_BACKEND=tmux hive session    # Force the tmux backend
```

```yaml
mux:
  backend: tmux # auto (default) | zellij | tmux
```

Enabling tmux gets you the same workflow as Zellij — agent panes, on-demand
tabs/panes, a floating shell, the control-plane toggle, live control-plane
updates — on a private tmux server (`tmux -L hive`) that never touches your
own `~/.tmux.conf`. Differences worth knowing:

| Need | Zellij | tmux |
|---|---|---|
| Create window/pane in a dir with a command | `new-tab -c`, `new-pane --cwd` | `new-window -c -n`, `split-window -h -c` |
| Floating shell / control-plane toggle | floating panes (persistent, movable) | `display-popup` (**modal** — closes when the command inside it exits) |
| Discover panes/tabs | `list-panes --json` (polled every 3s) | `list-panes`, re-run on each debounced control-mode layout event |
| Push events | none from the CLI (plugin only) | **control mode** (`tmux -C attach-session`) streams window-add/close/rename/layout-change |
| Own-pane identity | `$ZELLIJ_PANE_ID`, `$ZELLIJ_SESSION_NAME` | `$TMUX_PANE`, `tmux display -p '#S'` |
| Start-suspended pane | native | emulated: `hive pane hold -- CMD` waits for Enter, then execs |

Only `zellij.layout: "agent"` is supported under tmux (`agent-16` is a
static Zellij layout file with no tmux equivalent). The Teams tab runs
`claude --teammate-mode tmux` directly instead of wrapping it in a suspended
`hold` pane. `hive zellij` itself — including `set-status`/`set-title` and
`layout-path` — stays Zellij-only; under tmux, `hive pane set-status`/
`set-title` are no-ops (agent status still updates via hooks regardless of
backend — only the direct CLI/keybind-driven title helpers are Zellij-only).
A `run-shell` keybind (`Alt n`, etc.) inherits tmux's session but not
`$TMUX_PANE`, so on-demand panes/tabs split relative to whichever pane is
currently focused, not literally "the pane the key was pressed in."
Layout cycling (`Alt [`/`Alt ]`) is Zellij-only; tmux has its own `prefix Space`.

### `hive wt`

Manage git worktrees for multi-agent development.

```bash
hive wt                  # Interactive selection (same as hive wt cd)
hive wt cd [BRANCH]      # Navigate to worktree (outputs path)
hive wt list             # List worktrees (branch:path format)
hive wt path BRANCH      # Get path for worktree
hive wt parent           # Get main repository path
hive wt create BRANCH    # Create worktree
hive wt delete BRANCH    # Delete worktree (asks first when a hive work run is active in it)
hive wt exists BRANCH    # Check existence (exit 0/1)
hive wt base             # Get base directory for worktrees
hive wt ensure NUM       # Interactive agent workflow
```

`hive wt delete` checks for an active `hive work` run in the worktree: a
live claim on this host (a runner, or a chat's take), or a GitHub ticket's
runner that answers on its stop socket. It asks before it deletes. Going
ahead stops the run and waits for it to exit (it releases its claim), or
gives a chat's take back. Without a TTY it refuses unless you pass
`--force`, which stops the run without asking. A claim another host holds,
or a chat's take in another worktree, never blocks the delete. A GitHub
runner is signalled only when it confirms the ticket on its stop socket;
otherwise nothing is deleted. When the issue's claim cannot be read, the
delete is refused unless you pass `--force`. The picker's delete (`^D`)
asks the same way.

#### Picker keys

The picker (`hive wt`, `hive wt ensure`, `hive run -w=-`) lists the main
repo, worktrees, plain branches, GitHub issues and local `hive work`
tickets. It paints at once; git summaries, branches, issues and run badges
arrive after.

| Key | Action |
|---|---|
| `↑` `↓` / `^N` | Move |
| `Enter` | Open the item. On an issue or a local ticket: create its branch and worktree |
| `^O` | Open in an editor (branches and worktrees only) |
| `^D` | Delete the worktree (branches and worktrees only) |
| `^A` | Pick the agent |
| `^S` | Toggle skip-permissions |
| `^W` | Pick the workdir |
| `^P` | Pick the config profile |
| `^R` | The `hive work` menu for the selected item |
| `Esc` | New branch |
| `^C` | Quit |

`^R` offers what fits the item's ticket. A worktree or branch maps to its
ticket by its branch prefix (`local-7-…`, `gh-12-…`).

| Action | Offered when |
|---|---|
| start work | The ticket has no run yet. Pick a workflow, or `auto` (the label mapping decides) |
| answer | The run waits on a question (the newest one, answered with its own `--step`; `hive work answer --step` answers the others) |
| open the ticket tab | In Zellij or tmux, and the ticket tab works there |
| attach | A step's artifact names an agent session |
| show artifacts | The ticket has a run |
| stop | A runner on this host holds the run (asks first) |

Inside Zellij or tmux, start work and open the ticket tab open the tab
(`hive work coordinator --workflow` carries the picked workflow), and
show, attach and answer open a pane in the ticket's tab, or in the
current tab when the ticket has no tab. The show and answer panes wait for
Enter after their command ends, then close. `hive work attach --exec`
gives the agent its own environment allowlist, as a step gets: no forge
tokens, cloud keys or other agents' logins from the pane's environment. Elsewhere, and on the s3 store or
for Gitea tickets, the menu prints the command to run. Stop always runs
at once.

**Badges.** An item with a run shows `<workflow>: <state>/<step>` (for a live run, the steps its claim
names) and a marker: `▶` running, `✎ chat` taken into a chat, `? needs-input`,
`needs-human`, `✗ failed`, `PR ready`. Badges come from local files only:
the work folder, claim files, run folders (`runs/gh-<owner>--<repo>-<N>`
for GitHub tickets), a forge store's mirror in the worktree, and runner
stop sockets. They never call GitHub, so a GitHub badge knows no labels
and no issue claims: it shows `▶` only for a runner on this host.

**Local tickets** that are not done and have no branch yet appear after
the GitHub issues as `🎫 local:7: <title>`. Enter creates the ticket's
branch (`local-7-<slug>`, the one `hive work` uses) and starts a plain
agent there. Use `^R` to start a `hive work` run instead.

### `hive wt exec`

Execute arbitrary commands in worktrees with optional restart loop — also
the CLI surface behind the `Alt Shift w` hotkey (`hive wt exec --worktree -
-- $SHELL`, see [Hotkeys](#hotkeys)): pick a worktree, land in a shell there.

```bash
hive wt exec -c 'ls -la'                    # Run in git root
hive wt exec -c 'npm test' -w=-             # Interactive worktree selection
hive wt exec -c 'npm test' -w feature-123   # Specific worktree
hive wt exec --here -- npm test             # Run in the current pane's worktree
hive wt exec -c 'make watch' --restart      # Auto-restart (re-select each time)
hive wt exec -c 'make watch' --restart -w=feat  # Restart in specific worktree
hive wt exec -c 'date' --restart --restart-delay 1  # Restart with delay
```

**Options:**

- `-c, --command TEXT`: Command to execute (shell string)
- Trailing positional args (after `--`): alternative to `-c` — the argv to run directly, no shell
- `-w, --worktree TEXT`: Run in worktree. Use `-` for interactive selection, `here` for the worktree of the current directory, or specify branch name
- `--here`: Same as `-w here` — run in the worktree of the current directory. Outside any worktree, warns and falls back to the interactive picker
- `--restart`: Auto-restart after exit. Implies `-w=-` for interactive worktree selection
- `--restart-delay FLOAT`: Delay in seconds between restarts (default: 0)

**Restart behavior:**

- `--restart` (no `-w`): Interactive worktree selection on EACH restart
- `--restart -w feature-123`: Stay in that worktree, no re-selection between restarts
- `--restart -w=-`: Explicit interactive selection on EACH restart

### `hive pane`

Create and manage agent panes — the CLI surface behind the `Alt n` hotkey
and `hive pane shell` behind `Alt Shift s` (see [Hotkeys](#hotkeys)).

```bash
hive pane new                       # split an agent pane into this tab
hive pane new -a codex -w feat      # ...running codex on branch 'feat'
hive pane new --tab-id t2           # into a specific tab instead of the current one
hive pane new --no-focus            # create it without switching focus
hive pane shell --here              # split shell, cwd in this pane's worktree
hive pane shell -w feat --floating  # floating popup shell in the 'feat' worktree
hive pane list                      # panes in this session + their hive state
hive pane list --json               # same, as JSON
hive pane focus 3                   # focus pane 3
hive pane close 3                   # close pane 3
hive pane restart 3                 # restart the agent running in pane 3
```

`new` always splits into the target tab, however many agent panes it already
has. A fresh one-pane agents tab opens instead when there is no target tab, or
the target tab has no agent pane (the control tab, a shell tab) — prints the new pane's id. The tab reshapes itself by pane count (see
[Agent-pane layout](#agent-pane-layout-grows-with-the-pane-count)).
`hold -- CMD…` (used by the tmux backend for start-suspended panes) waits for
Enter before running `CMD`. `set-status`/`set-title` are the same
as `hive zellij set-status`/`set-title`, kept under both names.

### `hive tab`

Open tool tabs and agent tabs on demand — the CLI surface behind the
`Alt Shift n` hotkey.

```bash
hive tab git              # open the bundled git tab
hive tab agents           # same as Alt Shift n
hive tab mytab            # open a user-defined tab from tabs: config
hive tab agents --no-focus  # open it without switching focus
hive tab list             # list every openable tab name (bundled + user + agents)
```

Neither `hive pane` nor `hive tab` blocks: they only ask the multiplexer to
create the pane/tab and exit — the same `close_on_exit true` shape as the
hotkeys' own `Run` blocks.

### Control plane: `hive status`

On a TTY inside a multiplexer, `hive status` is the session control plane —
a Textual app with one row per pane in the session (not just started
agents: a not-yet-started agent slot shows as `idle`, a plain tool pane
like `shell`/`lazygit` shows its layout name with blank agent/git/task
columns; the control plane's own pane never gets a row), pushed live over
the pane sockets, a cheap list-panes/list-tabs poll for pane/tab discovery,
and keys to focus/create/close/restart panes and open tabs. The leading
`pane` column is the row's identity (label or layout name); `agent` is the
CLI type (`claude`, `codex`, ...) and is blank for non-agent panes. It is the one
place `hive` now fetches on a timer unprompted: every 30s it runs
`git fetch origin` (only when the pane's `FETCH_HEAD` is stale) plus
`git status`/`log` for every worktree, to refresh the git-status column —
look for it in `HIVE_TRACE=1` output if you're auditing spawns. It also
serves a control socket (`control.sock` in the session's runtime dir) that
pickers use to read the same git facts instead of fetching their own (so
the picker's periodic fetch is skipped whenever a control plane is up),
and that `hive status --toggle` (the `Alt m` hotkey) uses to find and
focus a running instance instead of starting a second one.

```bash
hive status                # the control plane (TTY + multiplexer); falls
                            # back to the one-shot table otherwise
hive status --toggle       # Alt+m's target: focus the running control
                            # plane, or start one (this pane becomes it)
hive status --plain        # one-shot Rich table, for scripts/pipes
hive status --plain -c     # ...single-line-per-agent
hive status -i             # one-shot interactive picker, outputs a path
```

| Key      | Action                                          |
| -------- | ------------------------------------------------ |
| `Enter`  | Focus the selected pane                          |
| `n`      | New agent pane, targeting the selected row's tab |
| `t`      | New agents tab (same as `hive tab agents`)       |
| `T`      | Open a tool tab (pick from bundled/user tabs)    |
| `f`      | Floating shell in the selected pane's worktree   |
| `x`      | Close the selected pane (confirms first)         |
| `r`      | Restart the agent in the selected pane           |
| `d`      | Git status + recent commits for the selected pane|
| `/`      | Filter rows (branch/agent/label/pane/task substring) |
| `g`      | Refresh git facts now                            |
| `?`      | Help                                             |
| `q`      | Quit                                             |

Under the panes, a second table lists the `hive work` runs in flight: one
row per ticket with its workflow, step (`state/step` for a states
workflow), round, outcome (`▶` while it runs), cost and the pending
question. It shows local tickets with an in-flight status or a live claim
when it opens, then follows the run events below. It is hidden while
nothing runs.

The control socket speaks the same one-JSON-object-per-line protocol as a
pane socket (see [Pane state sockets](#pane-state-sockets)); besides
`ping`/`get`, it answers `facts` (the same git summaries the TUI shows) and
`call` (dispatches any operation `hive`'s control plane registers, by name):

```bash
printf '{"op":"facts"}\n' | nc -U "$XDG_RUNTIME_DIR/hive/<session>/control.sock"
printf '{"op":"call","name":"session.open_tab","args":{"name":"git"}}\n' \
  | nc -U "$XDG_RUNTIME_DIR/hive/<session>/control.sock"
```

It also carries `hive work` run events. A run inside the session
publishes them with the `work.publish` op: step started, step finished
with its outcome, question asked, finding needs a decision, PR ready,
loop exhausted, state changed, and run ended. `work.events` returns the
recent ones and which tickets a live runner publishes for. The `events`
op takes the connection over and streams: a `status` line first
(`publishing`: a runner is live for the ticket), then one `event` line
each, a `ping` every 15 s, and `status` again when that changes. A null
ticket streams every ticket.

```bash
printf '{"op":"events","ticket":"local:1"}\n' \
  | nc -U "$XDG_RUNTIME_DIR/hive/<session>/control.sock"
```

Outside a multiplexer, or with no control plane in the session, runs
publish nothing and behave as before. `hive work watch` then reads the
ticket every 30 s instead.

The `task` column shows the first of: the agent's own hook-reported summary
(with `hooks.enabled: true`, Claude's first prompt in the pane — see
[Agent hooks](#agent-hooks)), an explicit `hive task set <agent-id> "..."`
assignment, or the title from the worktree's `.claude/task.local.md` (written
when the worktree was created from a GitHub issue); blank when none apply.

`hive merge-preview` and `hive task` still use the older live-board pattern
(`--watch`, `--interval SECONDS`; alternate screen, repainted only on
change, `q` quits, `r` refreshes now) — that model predates the control
plane and stays for these two single-purpose views:

```bash
hive merge-preview --watch            # file overlap between agents, live
hive merge-preview 2 -w --interval 30 # simulated merge for agent 2 every 30 s
hive task --watch                     # every agent's task file
```

### `hive work` (in progress)

`hive work` drives a ticket to a ready PR through a series of agent steps.
The runner lands in stages. Today you can write, check and preview
workflows, and run local tickets headless:

```bash
hive work workflows            # every workflow name and the file it resolves to
hive work validate [path]      # check one file/folder, or every visible workflow
hive work config 123           # which workflow #123 gets and why; render every template
hive work schema               # JSON Schema for workflow files
hive config schema             # JSON Schema for hive.yml

hive work local:1 --headless   # run local ticket 1 to the end, or continue it
hive work local:1 --from verify  # rerun from a top-level step
hive work status               # this repo's runs, plus cost and rounds per workflow
hive work next                 # claim the next ready ticket and run it
hive work loop --max 2         # keep two tickets in flight until none is ready
hive work show local:1         # every step's artifact
hive work watch local:1        # one line per run event as it happens; --until-stop ends with the run
hive work findings local:1     # current findings; --none exits 1 if any match
hive work dismiss local:1 F1 --step verify/review  # set a finding aside; continue with hive work local:1
hive work undismiss local:1 F1 --step verify/review  # take that back

hive work new "Add login"      # make a local ticket (first line = title), start it
hive work answer local:1 "yes" # answer a step's question; it resumes that session
hive work approve local:1      # skip a paused interactive step
hive work stop local:1         # stop the runner; continue later with hive work local:1
hive work stop local:1 --step p/b  # stop one step; the steps beside it finish
hive work attach local:1       # print the command that reopens a step's session
hive work resume               # in Zellij/tmux: reopen in-flight tickets' tabs and step panes; elsewhere (or --headless): continue them here

hive work comment local:1 "Split it in two"   # feedback for the next agent state
hive work move local:1 planning               # move a states ticket (--force: any state)
hive work answer '#10' "Use sqlite"           # GitHub refs too: posts the answer on the issue
hive work fix '#10'            # the loop's fixer on the PR's open review threads, then the checks again
hive work fix '#10' --to development  # states: move the ticket there; that state gets the threads

hive ticket new "Add login" --source local    # make a ticket only (local or github); print its ref
hive work take local:1         # a chat takes the interactive state; prints its prompt and take id
hive work done --ticket local:1 --take ID --verdict pass --summary s.md  # the chat records it
hive work release local:1 --take ID  # give a taken state back, recording nothing
hive work plugin-dir           # the Claude Code plugin with /hive:hive-workflow
hive work skill install        # copy /hive-workflow for each agent found (--agent claude|copilot|codex|all, --profile NAME, --force; also remove, status)
```

#### Running a local ticket

A local ticket is a markdown file in
`$XDG_DATA_HOME/hive/work/<repo>/tickets/<id>.md` (or under
`work.artifacts.local_dir`):

```markdown
---
title: Add a greeting
labels: [feature]
---
Print "hi" on start.
```

`hive work local:1 --headless` claims the ticket, makes the worktree
`local-1-add-a-greeting`, and runs the workflow. Each step writes one
artifact under `runs/<id>/<step>/<round>-<attempt>.md`, with the full log
next to it. A stopped run continues from its artifacts. Without a forge,
`open_pr` and `mark_pr_ready` record a skip, so the run ends at a local
branch plus the report. Interactive steps pause the run until panes land;
`--headless` runs them headless.

Running a stopped ticket again (needs-human or failed) retries the block
where it stopped: its loop gets all its rounds back, and its error count
starts at zero. So does continuing a run interrupted (Ctrl+C, a crash) after
a step of that block failed. Steps before that block keep their results.

In a `states:` workflow, a state goes to `needs-human` on a limit stop: its
steps ran out of error retries on usage or rate limits, or used up their
guessed waits on a usage limit with no reset time. A plain rerun
(`hive work <ticket>`) takes it back to the same visit and retries the
block. Other `needs-human` stops wait for a person, and the result line
says what to run.

Shell steps run without a terminal: stdin is empty and they lead their own
session, so a command that waits for a key fails instead of hanging, and a
timeout or Ctrl+C ends all of its child processes.

A run also notices change. Each artifact records a fingerprint of its step
(the command or prompt, inherited defaults, prompt file, preamble, included
partials, skill files) and the repo state after the step. When you continue
an interrupted run, the block where it stands starts over if one of its
steps changed in the workflow, or if the repo changed (a commit, or
uncommitted edits such as a new linter config). When a step that already
passed changed, the run says so, and `--from STEP` reruns from there.
`--from` also covers what hive cannot see, such as an upgraded tool outside
the repo. A finished run never restarts by itself.

In a `states:` workflow, `--from STEP` names a top-level step of the
ticket's state, or of the state a `needs-human` ticket came from. In a
visit that has not run yet, it continues the state's newest earlier visit
that has results. It refuses a ticket in a state where hive runs no steps,
and a step the state does not have.

Agents finish a step with `hive work done --verdict pass|fail [--summary F]
[--findings F]`. A step that exits without it fails. An agent that needs
you runs `hive work ask "<question>" [--options a,b]`: the run pauses, and
`hive work answer` resumes the same agent session with your answer. Agents never commit:
the runner commits their changes after each agent step, with your git
identity and signing. When that commit fails (say, a locked 1Password), the
step keeps its result and only the commit is retried, with backoff; it is
never made unsigned. If it keeps failing, the run stops for you with the
changes staged; unlock the signing agent and rerun, and hive commits them
first (with any edits you made in the worktree meanwhile), then goes on.
Agents never push: `git push` is denied for every
agent, and the agent's environment comes from an allowlist, so it holds no
forge token and no cloud credentials. Claude, Copilot and Codex run
headless today.

#### Artifacts in S3

Set `work.artifacts.backend: s3` to keep artifacts in a bucket, under
`<prefix>/<ticket-id>/<step>/<round>-<attempt>.md` (and `.log`). A local
ticket's id is its number. A GitHub ticket's id is
`gh-<owner>--<repo>-<N>`, so `local:7` and `gh:acme/widgets#7` never share
keys. On GitHub tickets, answers still come from reply comments on the
issue. This store lets workers on several machines share one ticket's
artifacts; see [docs/background-workers.md](docs/background-workers.md). It needs
boto3: install hive with `'hive-cli[s3]'` in place of `hive-cli`.
hive reads the S3 keys only from `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and (optionally) `AWS_SESSION_TOKEN` in the shell
that starts hive. It never reads `~/.aws`: agents run as your user and
could read that file too. Agents get no `AWS_*` variables, and with this
store shell steps get none either: they run code that agents may have
edited. Use a key that can only reach this bucket.

With this store on GitHub tickets, the next step of a ticket may run on
another machine. So hive pushes the ticket's branch after each commit,
before it stores the step's results, and a run, once it holds the
claim, fetches the branch and moves to it. A branch with new commits on both sides stops
the run with an error. An agent session is resumed only on the machine
that started it; elsewhere a new session starts. A push that fails after
the commit keeps the results like a failed commit: hive retries the push
with backoff, then the ticket needs a person, and the next run pushes
before it goes on.

The run folder keeps a copy of the artifacts, so agents and
`hive work show` read them there. If that folder already holds artifacts
the bucket lacks (say, from the local store), hive refuses to start until
you move the folder away.

```yaml
work:
  artifacts:
    backend: s3
    s3: {bucket: agent-work, prefix: hive/, endpoint: https://s3.example.com}
```

Every write sends `If-None-Match: *`, so an artifact is never overwritten.
Before a bucket is first used, hive checks that it honors that header: it
writes a test key twice and needs the second write refused. AWS S3
passes. Garage (overwrites) and Backblaze B2 (rejects the header) are
refused. A passed check is remembered in
`$XDG_STATE_HOME/hive/s3-probes.json`.

#### Agent logins (`work.agent_auth`)

By default each agent uses its own login on disk, and hive passes no
login key. A machine with no browser (a pod) can pass a token or key
instead. Set it per host, in `$XDG_CONFIG_HOME/hive/hive.yml`:

```yaml
work:
  agent_auth:
    claude: oauth_token # login | oauth_token | api_key
    codex: api_key      # login | api_key
```

| Mode | The agent gets |
|---|---|
| `claude: oauth_token` | `CLAUDE_CODE_OAUTH_TOKEN` (make it with `claude setup-token`) |
| `claude: api_key` | `ANTHROPIC_API_KEY` (billed per use) |
| `codex: api_key` | `CODEX_API_KEY` |

hive passes only that exact name. It fails before any step when the name
is not set. `GH_TOKEN`, `GITHUB_TOKEN`, `AWS_*`, `HIVE_GITHUB_APP_KEY` and
`HIVE_GITEA_TOKEN` never reach an agent, whatever the mode. For Codex with `login`, mount
`auth.json` into a writable `$CODEX_HOME`.

Shell steps never get the login names a mode lets through, nor
`HIVE_GITEA_TOKEN`, since they run code the agents wrote. To keep other names from them, for example
`GH_TOKEN` on a background worker, list them in `work.shell_env_deny`
(globs allowed). It is empty by default.

#### Backlog mode

`hive work next` claims the first ticket a worker may take and runs it:
a ready ticket, a `states:` ticket in an agent state that is not
interactive (with no hive marker on it), or, on GitHub, a needs-input
ticket whose question has a settled reply. It never takes a ticket in a
human or interactive state, or one that is in progress, failed, done or
needs-human. `--query` narrows the pick: for local tickets, every word
must appear in the title or body, and `label:NAME` needs that label. A
claim is read back after it is written, so two runners never take the
same ticket. The one that lost moves on to the next ticket.

`hive work loop --max N` keeps N tickets in flight. When one ends, it starts
the next one. It counts runs at the ticket source, so runs started
elsewhere take slots too. When those hold every slot, the loop checks the
source again every 15 s. It stops when no ticket is left to take. Ctrl+C
stops every run like `hive work stop`: it kills their agents, releases the
claims and puts the tickets back to what they were. `hive work stop` on any
ticket the loop runs stops the whole loop the same way. A ticket the loop
ran is not picked again until its status or labels change.

`--source github` takes origin's issues instead of local tickets (on
`next`, `loop` and `resume`; the default stays local). Each loop pass makes
one GitHub search for open issues with `hive:ready`, `hive:in-progress`,
`hive:needs-input`, or the label of a headless agent state of any
workflow, oldest first, 100 per page; when a full page holds nothing to
take, the next pass reads the next page, so a loop looks at every match
before it stops. Runs in flight on pages it already read keep their slots,
and after a run from a later page the loop reads the first page again
before it stops. `--query` adds GitHub search terms. A
fresh issue with no hive label is never picked: add `hive:ready`. The
in-flight count comes from the same search, so with `--query` only
matching issues count. With the s3 artifact store, loops on several
machines take turns through a lease in the bucket
(`<prefix>/.hive-admission/<owner>--<repo>.json`), which also lists the
tickets started under it until a pass sees them end, so a lagging search
or a later page does not hide them. Each claim is written to the lease
before its run starts; a claim that cannot be written goes back. With
other stores (or a bucket that ignores `If-Match`, which hive warns
about) there is no lock across machines: claims stay strict per ticket,
but two loops on two machines can overshoot `--max` for a moment. The
search index can lag by seconds; every claim reads the issue again
before it counts.

`hive work next|loop|resume` drain on SIGTERM (a pod shutting down): the
first one stops the runs as Ctrl+C does and hands their tickets back; a
second one ends hive at once.

`hive work resume --source github` continues origin's in-progress issues
whose run is gone (its claim expired, or its process died on this
machine), and needs-input issues whose question has a settled reply.

Both commands run unattended, so they are headless by default: interactive
steps run without a pane, and the first line says so. Pass `--interactive`
to pause at those steps instead. The ticket then waits at `needs-input`,
the same as with `hive work <ticket>`.

`hive work status` ends with one line per workflow: runs and how they
ended, average rounds, steps, cost, premium requests and tokens. Use it to
compare workflows.

#### Where workflows come from

The first match wins, whole. Workflows never merge.

```
.hive/workflows/<name>.local.yml | <name>.local/   # git-ignored, per machine
.hive/workflows/<name>.yml | <name>/               # the repo
~/.config/hive/workflows/<name>.yml | <name>/      # you
<package>/work/workflows/default.yml               # shipped fallback
```

A folder holds `workflow.yml` plus optional `prompts/`, `skills/`,
`partials/` and `preamble.md`. The name is `default` unless you pass
`--workflow <name>` or a ticket label matches `work.workflow_by_label` (the
first entry in config order that matches wins).

#### Workflow syntax

Blocks are `steps:` (in order) and `parallel:` (all at once). Any block may
have a `loop:`. A step's key decides its kind: `prompt:`/`prompt_file:` (an
agent step), `shell:` or `action:` (`open_pr`, `mark_pr_ready`). There is no
`type:` field.

```yaml
# yaml-language-server: $schema=<path to workflow.schema.json>
defaults:
  mode: headless
  agent: claude
  model: sonnet
  timeout: 30m

steps:
  - name: plan
    model: opus
    mode: interactive
    prompt_file: prompts/plan.md
  - name: implement
    agent: copilot
    prompt_file: prompts/implement.md
  - name: open-draft
    action: open_pr
    draft: true
  - name: verify
    loop:
      max: 3
      stop_if_no_progress: true   # stop when a round has the same blocking problems again
      on_exhausted: needs-human
      fix: {resume: implement, prompt_file: prompts/fix.md}
    steps:
      - name: checks-and-reviews
        parallel:
          - {name: lint, shell: "make lint"}
          - {name: test, shell: "make test", retry_flaky: 1}
          - {name: security,     prompt_file: prompts/review-security.md}
          - {name: completeness, prompt_file: prompts/review-completeness.md}
          - {name: architecture, prompt_file: prompts/review-architecture.md}
          - {name: code, agent: copilot, prompt_file: prompts/review-code.md}
      - name: gate
        shell: "hive work findings --severity critical --status open --none"
  - name: ready
    action: mark_pr_ready
```

`defaults.model` applies only to steps that run the default agent: a model
name means nothing to another agent's CLI. Above, `plan` runs opus and the
Claude reviewers run sonnet. The Copilot steps get no model, so Copilot
uses its own default; give them `model:` to choose one. A fixer that
resumes a step uses that step's agent and model.

By default an agent step in a loop starts a fresh session every round. A
reviewer then forgets what it flagged and how the fixer answered, and digs
deeper each round. Give it `resume: self` to continue its own session from
the previous round instead. It keeps its own agent and model, and gets its
usual prompt as the next message. `{{ step.resumed }}` is `"true"` then, so
the prompt can say "you reviewed this before: check whether your findings
were fixed, then review only what changed". Round 1, and the first round
after a restart, start fresh. `resume: self` works only on an agent step
inside a loop body.

```yaml
      - name: code
        agent: codex
        resume: self
        prompt_file: prompts/review-code.md
```

`effort:` sets the reasoning effort: `low`, `medium`, `high`, `xhigh` or
`max`. It may also be a list by loop round. The last item repeats, and
outside a loop the first item applies. A step's own `effort` wins. Unlike
`model`, `defaults.effort` applies to every agent, because the levels mean
the same to each CLI. A fixer may set `effort` even with `resume`; it does
not take the resumed step's effort. Claude gets `--effort`, Copilot gets
`--reasoning-effort`, and Codex gets `-c model_reasoning_effort=...`. Codex
gets `xhigh` for `max`, because not every Codex version and model takes
`max`; `hive work validate` warns. With no effort set, the agent uses its
own default. A deep first review and quicker re-checks:

```yaml
  - name: verify
    loop: {max: 3, fix: {resume: implement, prompt_file: prompts/fix.md}}
    steps:
      - {name: review, agent: codex, effort: [xhigh, medium], prompt_file: prompts/review.md}
```

Validation is strict and reports every problem at once, with a position, the
YAML path, what is allowed and a hint:

```
.hive/workflows/default/workflow.yml:31:13: steps[4].action
  unknown action "open_pull_request"
  allowed: open_pr, mark_pr_ready
  did you mean "open_pr"?
```

Unknown keys, unknown agents and actions, step names repeated in one block, a
`fix.resume` that names no earlier agent step, `resume: self` outside a
loop, missing `prompt_file`s, bad
`exit_codes` or `timeout`s, `/skill` prompts the agent can't see, and template
mistakes all fail before anything runs.

#### States

A workflow may be a set of states instead of one `steps:` pipeline, the
way a team moves a ticket across a board. A ticket is in one state at a
time. A workflow has `steps:` or `states:`, never both. A plain `steps:`
workflow works as before. States run local tickets and GitHub issues
(see "States on GitHub" below).

```yaml
states:
  planning:                     # a state that is one step: the key is its name
    mode: interactive
    prompt: "Plan this ticket: {{ ticket.title }}"
    next: arch-review
  arch-review:
    human: true                 # hive does nothing; a person moves the ticket
    moves: [planning, ready-for-dev]
  ready-for-dev:
    next: development           # no work: moves on at once
  development:
    steps: [...]                # a step pipeline, as in a steps: workflow
    next: code-review
  code-review:
    agent: codex
    prompt_file: prompts/review.md
    on: {pass: qa, fail: development}
  qa:
    human: true
    moves: [development, done]
    on:
      done: {type: pr_review, state: approved}   # a signal that moves it
```

An agent state is one step (`prompt:`, `prompt_file:` or `shell:`), or a
`steps:` or `parallel:` pipeline with an optional `loop:`. Actions go inside
`steps:`. It leaves by exactly one of:

- `next: <state>` on pass;
- `on: {pass: <state>, fail: <state>}` by verdict;
- `moves: [<state>, ...]`: the agent picks one with `hive work done
  --verdict pass --move <state>`. The preamble lists the choices.

A failed pipeline with no `on.fail`, a missing or unlisted move, or a
pipeline that needs a person goes to `needs-human`. A human state has
`human: true` and `moves:`, `on:` signals, or both. A signal type names
its entity: `issue_label` and `pr_label` (`label:`), `pr_review` (`state:
approved` or `changes_requested`), and `project_field` (`field:`,
`value:`).

hive always provides two states: `done` (the end) and `needs-human` (a
person may move the ticket anywhere). A workflow can't define them. The
first state is the start, unless `start:` names another.

Cycles between agent states have a cap. Once an agent state was entered
`max_visits` times (default 3), the next move into it from another agent
state goes to `on_cap` instead (default `needs-human`). Set both at the
root, or on the state being entered. If the `on_cap` state is capped too,
the ticket goes to `needs-human`, so a cap never cycles. Moves into or out
of a human state never cap. The count starts over when a person moves the
ticket, and that move counts as the first entry.

A state can run many times, for example development after a failed
review. Its artifacts are keyed `<state>@<visit>/<step path>`, so
`development@2/implement` is the second run of `implement` in development.
A plain `steps:` workflow keeps its old keys.

A run reads the ticket's state, runs that state's pipeline, and moves the
ticket on. It goes on through agent states and stops at a human state, at
`done`, or when a step pauses. With `--headless` (and in `next`, `loop`
and `resume`), it also stops at an interactive step, without running it.
Without it, the interactive steps pause the run, and `hive work approve`
skips them, or a chat takes them (`/hive-workflow` below).
Nothing waits in a process: the run releases the claim, and the next run
reads the state again.

A local ticket keeps its state in the frontmatter `status:`. While a run
works on it, or a step waits for an answer, the `hive:` key holds hive's own
status (`in-progress`, `needs-input`). So a state can't be named `ready`,
`in-progress`, `needs-input` or `failed`. `hive work status` and `show`
print the state, and `show` lists every state change.

A person moves a ticket with `hive work move <ticket> <state>`: only to one
of the current state's moves (a human state's `moves:` and `on:` targets;
anywhere from `needs-human`), unless `--force`. It never moves a ticket
that a run holds. The next run records the move. You can also edit
`status:` by hand; the next run treats it as a person's move.

A move runs nothing, even a move to `done`: steps a state did not reach
(say `pr-notes` after a verify loop gave up) stay unrun. A move only
changes a label or the `status:`. It takes the ticket's claim for a moment
(local) or refuses while a run holds it (GitHub), and it never starts an
agent. On GitHub a person may also move the label by hand, with no hive
process at all. A step that must run after a person takes over belongs in its own state;
`needs-human` can move there:

```yaml
development:
  steps: [...]          # implement, a verify loop with on_exhausted: needs-human
  next: pr-notes
pr-notes:               # its own state, so a person can send the ticket here
  prompt_file: prompts/pr-notes.md
  next: done
```

When the verify loop gives up, the ticket goes to `needs-human`.
`hive work <ticket> --from verify` reruns the loop in that visit and keeps
`implement`. After fixing it yourself, move it to `pr-notes` rather than `done`: the next run (or
`loop`/`resume`) runs `pr-notes` as its own visit and finishes. Earlier
results stay readable by the name of a step that ran
(`{{ artifacts.implement.path }}`).

`hive work comment <ticket> "<text>"` adds feedback. The comments made since
the ticket last entered an agent state go to the next agent state: the
`state.comments` template variable, which the default preamble shows
between delimiters as untrusted data.

Moving a ticket back is not a restart. Branch, artifacts and sessions stay.
A state that runs again starts a new visit, and each agent step's first try
resumes the session it had in the state's previous visit (same agent). If
that try fails, for example because the agent no longer has the session, the
retry starts fresh. A visit that a person moved the ticket out of halfway
continues where it stopped when the ticket comes back.

The `artifacts` template variable holds the step results of the current
visit, plus, by step name, the newest result from other states and earlier
visits. So a development state can read `{{ artifacts.planning.path }}`, and
a step whose old session is gone still has its earlier result. The agents a
state uses are checked (on `PATH`, tokens) only when the state is about to
run. A failed check sends the ticket to `needs-human` with the error.
Artifacts of a state since removed from the workflow are left out.

##### States on GitHub

A GitHub issue keeps its state in a label: `hive:<state>`, or the label you
map it to in `.hive.yml`:

```yaml
work:
  state_labels:
    arch-review: {type: issue_label, label: "arch review"}
  answer_quiet_period: 5m       # how long replies to a question must be quiet
```

hive's own status (`hive:in-progress`, `hive:needs-input`) sits beside the
state label. Labels of other states and your own labels (`hive:triage`,
`bug`) are left alone.

Only people with write access to the repo count (and hive's own account).
A writer moves the ticket by changing its state label. A label set by
anyone else is ignored with a warning, and the next run takes it off.
This holds for the state label a new ticket already has, too. If GitHub
does not list who set the label yet, the run stops and leaves the label;
run it again in a moment. Signals count from the moment of the label
change, so an approval made before the next run still moves the ticket.
A human state's `on:` signals are read for `issue_label` (a writer adds
the label) and `pr_review` (a writer's latest review of the ticket's
newest PR, made after the ticket entered the state). `pr_label` and
`project_field` are not read yet: a run refuses a workflow that uses them.

Writers' comments on the issue and on its PRs are feedback, as
`hive work comment` is. Bots and hive's own comments never are.

When a step asks a question (`hive work ask`), the run posts it as a
comment and sets `hive:needs-input`. Parallel steps that ask in the same
run share one comment, and a reply answers them all. Writers' replies to it are the answer.
They count once the newest reply is `answer_quiet_period` old (default 5
minutes); the next run of the ticket then goes on. `hive work answer`
posts a marked answer comment instead, which counts at once and resumes
the step in the same run. hive posts one comment
per state change: the decision, the summary of the visit that ended, and
what the next state needs. A states run posts no per-run status comment.
With `backend: forge`, step results are still stored as comments.

`hive work take`, `done --ticket`, `release`, `next`, `loop` and `resume`
take GitHub tickets (the last three with `--source github`). So do
`answer`, `move`, `comment`, `approve`, `stop` and `attach`. `answer`
posts the answer on the issue. `move` sets the state label, and refuses
while a run or a chat holds the ticket. `move`, `comment`, `answer` and
`approve` need write access for the account hive acts as (`gh auth
status`); without it they refuse, since a reader's moves and comments
would not count. `stop` stops a runner on this machine; for one on
another host it names that host. `attach` works on the machine that ran
the step.
`hive work show` and `findings` read a GitHub ticket's artifacts from its
run folder, or with `backend: forge` from the copy in its worktree; with
no worktree on this machine, they read the issue's and its PRs' comments.

Validation checks that every target names a state, that `start` exists,
that `on:` on an agent state has only `pass` and `fail`, and that a human
state has a way out. A state that can't be reached from the start is a
warning.

#### Reviews and review threads on GitHub

With `work.forge_reports` a GitHub run shows more on its pull request.
Every flag is off by default; with none set, nothing changes.

```yaml
work:
  forge_reports:
    reviews: true  # findings as PR review comments
    checks: true   # a commit status per step: hive/<step path>
    thread_replies: false  # with reviews: reply before resolving hive's thread
    in_progress: false     # with checks as a GitHub App: runs start in_progress
    minimize_outdated: false  # forge store: collapse a step's older result comments
```

With `reviews`, each step's newest result with open findings becomes one
review, always posted as a comment (hive never approves or requests
changes). A finding whose lines are all in the diff sits on those lines.
One outside the diff, or with no line, goes on its file. A finding on a
file the PR does not touch is listed in the review body. When a newer
result of the same step comes in, hive resolves its own older threads and
hides their comments as outdated. hive only resolves threads it started
and nobody replied to: your threads, and any thread someone answered,
stay open for you. Results recorded before the PR existed are posted
once it opens. With `checks`, each step result gets a commit status on
the PR's head commit. hive pushes the branch first when the worktree is
ahead of the PR, so comments and statuses land on the commit they are
about. A failed GitHub call is a warning; it never stops the run. As a
GitHub App (below), `checks` posts a check run per step instead of a
commit status.

With `thread_replies`, hive replies on each of its own threads before it
resolves it. The reply names the commit the newer round reviewed, and a
problem that is still there gets a new comment. With no commit (the step
left uncommitted work) there is no reply; the thread is still resolved.
Gitea ignores this flag: its won't-fix review already says why.

`minimize_outdated` is for the `forge` artifact store on GitHub, where each
step result is a comment. When a step records a newer result, hive
collapses the comments of that step's previous result as outdated. A failed
call changes nothing else: the old comment just stays open. The flag is off
because it is not yet verified against live GitHub. Try it on a scratch
repo first, and check that a rerun still finds the results in the collapsed
comments.

#### GitHub App identity

By default hive acts on GitHub as the account `gh` is logged in to. It
can act as a GitHub App instead:

```yaml
work:
  forge_identity:
    mode: github_app
    app_id: 123456
    private_key_env: HIVE_WORK_APP_KEY # the env var that holds the key
```

Install hive with the extra first:
`uv tool install --force 'hive-cli[github-app] @ git+https://github.com/igrybkov/hive.git'`. Put
the app's private key (the `.pem` file's content) in that variable. A key
on one line with literal `\n` works too, as CI secrets often keep it.

The app needs these repository permissions: Issues (read and write),
Pull requests (read and write), Checks (read and write), Commit statuses
(read and write), Contents (read) and Metadata (read). Install it on the
repo of your tickets.

What changes in app mode:

- hive makes a short-lived token from the key and gives it to `gh` only
  in `gh`'s environment. The key and the token never reach agents, shell
  steps or a command line. Tokens are reused until 5 minutes before they
  expire.
- Comments, labels, reviews and pull requests are the app's
  (`<app>[bot]`).
- With `forge_reports.checks`, each step gets a check run instead of a
  commit status. Open findings with lines show as annotations.
- `hive work comment` posts as the app, and those comments count as
  feedback.
- With `forge_reports.in_progress`, a step's check run starts as
  `in_progress` when the step starts, on the PR's head (only when that is
  the worktree's HEAD). It is completed with the step's result. When the
  step committed, the started run is completed as neutral ("Finished: the
  result is on <sha>") and the result gets its own run on its commit.
- Pushes still use your own git credentials.
- hive's own git calls for a run (creating its worktree, commit, push,
  fetch, status) never get `GH_TOKEN`, `GITHUB_TOKEN`, `AWS_*` keys, the
  app's key (also the name the main checkout's config sets) or an agent
  login, since git hooks run code agents can edit. If your git credential
  helper needs `GH_TOKEN`, use ssh or `gh auth setup-git` with a stored
  login instead.
- The ticket's repo and origin must have the same owner: one app
  installation covers one owner.

`hive work fix <ticket>` runs the workflow's first loop `fix:` on the PR's
open review threads: hive's own and any thread a person with write access
started, yours included. Readers' and bots' threads are left out. The
fixer runs as step `@fix` (its agent, prompt and `resume`) and gets the
threads in a `threads` template variable and in the preamble, marked as
untrusted text. A custom `preamble.md` must show `threads` itself, or the
fixer gets only its prompt. Then the run restarts at that loop's block,
even a finished run: the review and gate run again, new commits are
pushed to the PR, and `mark_pr_ready` runs again. `fix` needs an open PR,
and a `steps:` workflow needs a loop with `fix:`.

In a `states:` workflow the threads go to one state that starts a headless
agent. One that parks at an interactive step first does not count: nobody
would hand its chat the threads. The current state is used if it qualifies. Otherwise the ticket
moves first, as with `hive work move`: to `--to STATE`, or to the only such
state the current one lists. `--force` allows a `--to` the state does not
list. The visit runs from its first step, even one you left halfway, and
every step of it gets `threads`. Later visits do not, and neither does a run
you continue after a pause. A state label set by someone without write
access is refused.

`hive work dismiss <ticket> <id> [--step S] [--reason TEXT]` sets one
current finding aside. It then reads
`dismissed` in `hive work findings` and `show`, gates that ask for open
findings skip it, a loop's progress check stops counting it, and a fixer no
longer gets it. The step's own outcome stays. The dismissal is about that
one result: a newer round that reports the problem again makes a new, open
finding. `--step` picks the step when several have that id (as `findings`
shows it in brackets). Continue the run with `hive work <ticket>`: a run
that stopped only because of the dismissed findings goes on where it
stopped instead of starting the block over. Name the ticket with its
prefix (`local:7`, `'#7'`): a bare number is refused. Steps (agent, shell or pane) can't dismiss
findings.

`hive work undismiss <ticket> <id> [--step S]` takes a dismissal back: the
finding is open again. With the s3 store, upgrade hive on every machine
that shares the bucket first: an older hive does not see an undismissal.

With the `forge` artifact store (GitHub), a dismissal is a resolved review
thread, so it needs `work.forge_reports.reviews: true` and an open pull
request:

- `hive work dismiss` replies on the finding's thread with your reason and
  resolves it. `undismiss` opens the thread again.
- Resolving a hive finding thread on GitHub by hand dismisses the finding
  too, with or without a reply, if you have write access to the repo. A run that is already going sees it after
  its next push; otherwise the next run does.
- Threads hive resolved itself, because a newer result came in, are not
  dismissals. hive tells them apart by the hidden (minimized) first comment,
  so a thread whose first comment you hid by hand does not count either.
- A finding in the review body has no thread, so it can't be dismissed.

#### Gitea and Forgejo

A Gitea or Forgejo issue runs as `gitea:owner/repo#N`. In a clone whose
origin is on that server, `gitea:#N` and `gitea:N` mean origin's repo.
A bare `#N` or `N` stays a GitHub issue.

```yaml
work:
  gitea:
    url: https://git.example.com  # http(s)://host[:port][/subpath], no /api
  artifacts:
    backend: local                # the only store for Gitea tickets now
  forge_reports:
    reviews: true
    checks: true
```

hive reads the token from `HIVE_GITEA_TOKEN`. It never passes that
variable to an agent or to a shell step. For an app-style identity, make
a bot user, give it write access to the repo, and put its token there
(`forge_identity.mode: github_app` is refused for Gitea tickets).

What a run does on Gitea:

- The status is a `hive:<state>` label, and the claim is hive's marker
  comment on the issue, as on GitHub.
- `open_pr` opens a draft as a `WIP:` title prefix. `mark_pr_ready`
  removes the prefix.
- With `reviews`, each result is one review. A finding on diff lines sits
  on its last line. Gitea has no file comments, so every other finding
  goes in the review body.
- When a newer result replaces hive's older threads, Gitea 1.26 and later
  resolves them. Forgejo (up to 17) and older Gitea cannot resolve, so hive
  posts one "won't fix" review that names those threads. hive reads them
  as resolved until someone comments in them again.
- With `checks`, each step gets a commit status. Gitea has no check runs.
- `hive work fix gitea:owner/repo#N` works as on GitHub.

Not built yet: `states:` workflows (hive refuses them on a Gitea ticket),
the ticket tab (in Zellij or tmux a Gitea ticket runs in the current
pane, because the tab's coordinator never gets `HIVE_GITEA_TOKEN`),
the `forge` and `s3` stores, `hive work next|loop` and `hive ticket` for
Gitea, `hive work config` for Gitea refs, more than one Gitea server per
repo, and outdated-thread detection (the API has no such flag).

Gitea puts every review comment on one line into one conversation, and
resolves the whole conversation from its first comment. hive treats each
round's finding as its own thread. It resolves a conversation only when
no finding in it is still open. Until then it retires older rounds there
with the "won't fix" review. A finding that lands later on a line whose
conversation is already resolved stays hidden on Gitea's web page, while
hive (and `hive work fix`) still sees it as open.

#### Chat: `/hive-workflow`

hive ships a Claude Code plugin named `hive` with the `hive-workflow`
skill. Load it with `claude --plugin-dir "$(hive work plugin-dir)"`.
Claude Code names plugin skills `<plugin>:<skill>`, so the command is
`/hive:hive-workflow`. To call it as `/hive-workflow` instead, run
`hive work skill install`. For Claude Code it copies the skill into
`$CLAUDE_CONFIG_DIR/skills`, else `~/.claude/skills`. With
`--profile NAME` it uses the Claude config dir of that hive profile (the
one `hive run -p NAME` gives Claude). After a hive upgrade,
`hive work skill status` and `hive doctor` say the copy is stale, and
`hive work skill install` refreshes it. An older hand-made symlink to the
skill is replaced the same way. `hive work skill remove` takes it out.
If an install was interrupted, the next `hive work skill install` puts the
previous copy back (or deletes the leftover when the new copy is in) and
says so. A folder that hive cannot prove it made stays as it is, and the
install names it. `hive work skill status` lists those leftovers and says
what the next install does with each. `hive work skill remove` deletes the
ones that hold only untouched hive copies, and names the rest.
`hive work validate` looks for Claude skills in `$CLAUDE_CONFIG_DIR/skills`
when it is set, in the step's `env:` or in your shell.

By default `install`, `status` and `remove` cover every agent found on
this machine: Claude Code (`$CLAUDE_CONFIG_DIR` or `~/.claude` exists),
Codex (`$CODEX_HOME`, `~/.codex` or `/etc/codex`) and Copilot CLI
(`$COPILOT_HOME` or `~/.copilot`). Each agent that is not found gets a
`skipped NAME: not found (...)` line. `--agent NAME` picks the agents
instead, found or not: `claude`, `copilot`, `codex`, or `all`. Repeat it
for more than one. Copilot CLI and Codex both read `~/.agents/skills`, so
hive puts one shared copy there for both. Copilot also reads
`~/.copilot/skills`; hive leaves that folder alone, because a second copy
would make Copilot list the skill twice. With `--profile NAME`, Copilot
gets its own copy in that profile's `COPILOT_HOME` instead. Codex reads
personal skills only from `~/.agents/skills`: with a profile and no
`--agent`, hive skips Codex, and `--agent codex --profile NAME` is
refused. Each line of output names its agents when several are served,
and `status` exits 1 unless every copy is current (or no agent is found). `hive doctor` shows the Claude copy and the shared copy on
separate rows. Outside Claude the skill runs without a chat session, so a
later visit of a state cannot find the chat.
The examples below use the plugin form.

`/hive:hive-workflow <ticket ref | free text>` drives a ticket from the
chat. Free text becomes a ticket through `hive ticket new`, at
`work.ticket_source`; if that is unset, the skill asks local or GitHub.
A GitHub ticket's ref names its repo (`gh:owner/repo#N`).
`/hive:hive-workflow continue <ticket>` picks a ticket up in any session.
The skill holds no state: it only calls hive commands.

- At a headless state, it starts `hive work <ticket> --headless` in the
  background and reports where the run stopped and why.
- At an interactive state, `hive work take <ticket>` hands the state to
  the chat and prints the step's prompt and a take id. The chat follows
  the prompt (for example `/grill`) in the ticket's worktree. A skill from
  the workflow folder comes as its text, since the chat does not load the
  workflow's plugin. Then `hive work done --ticket <ticket> --take <id>
  --verdict pass|fail [--summary F] [--move S] [--session ID]` commits
  the worktree, records the result as the step's artifact, and moves the
  ticket on when the state is finished. The skill passes the chat's
  Claude session id. hive keeps it only when the chat ran in the
  worktree (where `claude --resume` finds it), so a later take of the
  state names it.
- At a human state, it shows what needs review and records your answer
  with `hive work move` or `hive work comment`. On a GitHub ticket it asks
  you to change the state label or comment on the issue instead.

A take holds the ticket's claim for the chat, so no runner runs the state
twice. The claim has no process behind it: only its expiry (8 hours) or
`hive work release <ticket> --take <id>` ends it. `hive work stop` refuses
it. A second take of a live take fails; `hive work take <ticket> --force`
takes it over, for example from a new session. The earlier chat's take id
then stops working, so its late `done` is refused. An expired take is
taken over without `--force`. A take runs no step: a state's headless
steps run first, in the background run. On a GitHub ticket the claim is a
comment on the issue: `done` and `release` find it by its owner from
their own process, so they work in a new shell or session. `take`
creates the ticket's worktree when it is missing; `done` and `release`
need it.

#### The ticket tab

Inside Zellij or tmux, a bare `hive work <ticket>` opens a tab named
`#<id> <short title>` in the ticket's worktree. If the tab is open
already, it gets focus. If its first pane has exited, a new one opens in
the tab. Pass `--here` (or `--headless`, `--workflow`, `--from`) to run in
the current pane as before. Outside a multiplexer nothing changes. With
the s3 artifact store there is no tab yet: the tab's agents get no AWS
keys (nor `GH_TOKEN`/`GITHUB_TOKEN`), so `hive work <ticket>` warns and
runs in the current pane.

- **Pane 1, the coordinator**: an interactive Claude session with hive's
  plugin, running `/hive:hive-workflow continue <ticket>`. The pane runs
  `hive work coordinator <ticket> --repo <repo>`, which removes agent,
  step and credential names from the pane's own environment (Zellij gives
  a pane its server's environment) and starts Claude. Claude's environment
  carries `HIVE_TICKET_TAB=<ticket>`, so the skill knows it is in the tab.
  It runs `hive work <ticket>` in the background. That run stays in
  place and uses the tab.
- **Step panes**: each agent step of that run gets an unfocused pane that
  runs `hive work follow <ticket> --step <path>`. It prints the agent's
  messages, tool calls and result as lines, and stays open after the run
  ends. The next run closes the exited pane of the same step first.
- **The interactive step's pane**: when a states run stops at an
  interactive state, hive takes the state (as `hive work take` does) and
  opens a focused pane with Claude on the step's prompt. Work there with
  the agent. A plain `hive work done` in that pane records the result:
  the pane's environment names the take. The coordinator waits for that
  with `hive work watch <ticket> --until-stop` and then runs
  `hive work <ticket>` again by itself. The pane stays open. Edits you
  make there after `done` go into the next commit.

A workflow without states still pauses at an interactive step. The
coordinator offers `hive work approve`, `hive work attach` or
`--headless`.

`hive work coordinator <ticket> --repo <repo> --workflow <name>` starts
the coordinator with a workflow: the skill passes `--workflow <name>` to
the first `hive work <ticket>` only. The picker's `^R` (see `hive wt`)
opens the tab this way. If the tab's coordinator runs already, it gets
focus and the workflow is not passed (a warning says so).

**After a reboot**, or after the multiplexer session closed, run
`hive work resume` inside Zellij or tmux. Each ticket that is
`in-progress` or `needs-input` and has its worktree on this machine gets
its tab back, without taking focus:

- The coordinator comes back as a new Claude session (it holds no state)
  and continues the run. The step panes come back on each step's first
  event.
- An interactive step pane comes back under the same take, with the same
  environment and flags, as `claude --resume <its session>`. hive keeps
  that session id in the take's claim. If Claude never saved the session
  (no transcript), hive gives the take back, and the step opens afresh
  when the coordinator continues. Claude's transcripts live under
  `CLAUDE_CONFIG_DIR`: run `resume` under the same hive profile as the
  pane.
- A ticket paused on a question gets its tab. `hive work answer` resumes
  the asking step's own session.
- A headless step whose runner died continues the session it had, when
  the run's claim names that one step.

`resume` skips a ticket whose runner still runs, a take of your own chat
session, and a step pane that may still be open in another live
multiplexer session. It reports why. If the coordinator cannot start
Claude, `hive work resume --headless` continues the runs in the current
pane. With the s3 store, `resume` warns and runs headless.

#### Templates

Prompts, prompt files, `shell`, `env` values, `context` paths, PR title and
body, and `preamble.md` are Jinja2 templates (sandboxed, strict). Variables:
`ticket` (`id ref title body url labels slug source`), `repo` (`root
default_branch worktree`), `pr` (`url number head_sha`), `workflow`, `step`
(`name agent model effort mode resumed`), `loop` (`round max`), `artifacts`, `findings`, `feedback` (a fixer's failed steps),
`threads` (`hive work fix`: `number path line author outdated text`)
and, in a `states:` workflow, `state` (`name visit moves comments`; each comment has `number text created`). In `shell`
every `{{ }}` is shell-quoted; `{{ x | unquoted }}` opts out. `{% include %}`
looks in the workflow folder, then `~/.config/hive/workflows/_partials/`.
Every agent step gets a preamble first (replace it with `preamble.md`); it
wraps the ticket text in delimiters and marks it untrusted.

#### Skills

Write a skill prompt as `/name`; hive translates it for each agent. Give
workflow skills (in the folder's `skills/`) unique names: on Copilot a
project skill with the same name hides a workflow skill. Repo skills meant
for all three agents belong in `.agents/skills/`, with `.claude/skills` as a
symlink to it: Claude reads only `.claude/skills/` and Codex never reads it.

### `hive doctor`

```bash
hive doctor            # versions (hive, python, git, zellij), multiplexer, agents on PATH
hive doctor --timing   # phase | ms | spawns: import, config, worktree list, git summaries, status
```

`--timing` runs each startup phase in-process and counts the commands it
spawned; the import row is measured in a fresh interpreter with
`python -X importtime`. For a full trace of any command (phase marks such as
`picker_first_paint`, every spawned command with its duration, refiner
timings) run it with `HIVE_TRACE=1`; the lines go to stderr.

### `hive completion`

Generate shell completion scripts.

```bash
hive completion fish           # Print fish completion
hive completion fish --install # Install fish completion
hive completion bash           # Print bash completion
```

## Configuration

Hive supports project-specific configuration through YAML files:

- **`.hive.yml`** - Version-controlled project configuration
- **`.hive.local.yml`** - Local overrides (add to `.gitignore`)
- **`$XDG_CONFIG_HOME/hive/hive.yml`** - Global user configuration

### Configuration Precedence

Settings are merged in order (highest to lowest priority):

1. Environment variables (`HIVE_*` prefix)
2. `.hive.local.yml` (local overrides)
3. `.hive.yml` (project config)
4. `$XDG_CONFIG_HOME/hive/hive.yml` (global config, defaults to `~/.config/hive/hive.yml`)
5. Built-in defaults

### Full Configuration Reference

```yaml
# .hive.yml - Example configuration with all options

# Agent detection and configuration
agents:
  # Priority order for auto-detection (first available wins)
  order:
    - claude
    - gemini
    - codex
    - agent # Cursor agent CLI
    - copilot

  # Per-agent configuration
  configs:
    claude:
      resume_args: ["--continue"]
      skip_permissions_args: ["--dangerously-skip-permissions"]
      extra_dirs_flag: "--add-dir"

    copilot:
      resume_args: ["--continue"]
      skip_permissions_args: ["--allow-all"]
      extra_dirs_flag: "--add-dir"

    codex:
      resume_args: ["resume", "--last"]
      skip_permissions_args: []
      extra_args: ["--approve-for-me"]
      extra_dirs_flag: "--add-dir"

    gemini:
      resume_args: ["--resume", "latest"]
      skip_permissions_args: ["-y"]
      extra_dirs_flag: "--include-directories"

    agent:
      resume_args: ["resume"]
      skip_permissions_args: ["-f"]

    cursor-agent:
      resume_args: ["resume"]
      skip_permissions_args: ["-f"]

    # Add custom agents as needed
    my-custom-agent:
      resume_args: ["--restore"]
      skip_permissions_args: ["--yes"]
      extra_dirs_flag: "--dir"

# Resume behavior defaults
resume:
  # Default value for --resume flag when not specified
  enabled: false

# Git worktree configuration
worktrees:
  # Set to false to disable worktrees feature entirely
  enabled: true

  # Directory template for worktrees. Supports ~ expansion and placeholders:
  #   {repo}   - repo path relative to home (e.g., Projects--dotfiles)
  #   {branch} - sanitized branch name
  parent_dir: "~/.worktrees/{repo}/{branch}"

  # Default --resume flag for worktree sessions
  resume: false

  # Default --skip-permissions flag for worktree sessions
  skip_permissions: false

  # Seconds between `git fetch origin` runs started by the worktree picker.
  # Throttled on .git/FETCH_HEAD's age, so 16 pickers share one fetch.
  fetch_interval: 300

  # Files to symlink from main repo into each new worktree (relative paths)
  symlink_files:
    - ".env"

  # Files to copy from main repo into each new worktree (relative paths)
  copy_files:
    - ".env.local"

  # Auto-select a branch in the worktree picker after a timeout.
  # Any keypress cancels the timer.
  auto_select:
    enabled: false
    branch: "-" # Use "-" for repo's default branch
    timeout: 3.0 # Seconds before auto-selection

  # Commands to run after creating a worktree
  # Each command can have an optional if_exists condition
  post_create:
    - command: "mise trust"
      if_exists: ".mise.toml"

    - command: "pnpm install --frozen-lockfile"
      if_exists: "pnpm-lock.yaml"

    - command: "yarn install --frozen-lockfile"
      if_exists: "yarn.lock"

    - command: "npm ci"
      if_exists: "package-lock.json"

    - command: "uv sync --frozen"
      if_exists: "pyproject.toml"

# Zellij terminal multiplexer configuration
zellij:
  # Layout to use. Defaults to "agent" (the multi-agent layout bundled with
  # this package). Also accepts a layout name from ~/.config/zellij/layouts/
  # or an explicit path (anything containing "/" or ending in ".kdl"). Set to
  # null to use Zellij's built-in default layout.
  # layout: "agent"

  # Session name template
  # Supports placeholders: {repo} = repository name, {agent} = agent name
  session_name: "{repo}"

  # Labels for agent panes c1..c16, in the bundled layout's order. A
  # `hive run` started on demand (outside the layout) takes the first free
  # pane number and its label from this list.
  # pane_labels: [Anton, Bohdan, Chris, Dmytro, Emily, Frank, Grygoriy, Henry,
  #               Ihor, Jake, Kateryna, Liam, Mykola, Noah, Orest, Petro]

  # Fallback names for on-demand pane numbers beyond pane_labels (c17, c18,
  # ...): one is picked at random, excluding any name already in use, so
  # opening many more agents than pane_labels has entries still gets real
  # names instead of a bare "c17". See config/default.yml for the full
  # 70-name default (Ukrainian and American first names).
  # pane_label_pool: [Andriy, Vasyl, ...]

  # Hotkeys shipped inside the rendered session file (see Hotkeys above). Set
  # a key to null to disable just that one binding, or enabled: false for all.
  keybinds:
    enabled: true
    new_agent_pane: "Alt n"
    new_agent_tab: "Alt Shift n"
    floating_shell: "Alt Shift s"
    control_plane: "Alt m"
    worktree_shell: "Alt Shift w"

  # Command the floating-shell/worktree-shell hotkeys run. null uses $SHELL.
  floating_shell_command: null

# GitHub integration
github:
  # Fetch issues assigned to you in worktree picker
  fetch_issues: true

  # Maximum number of issues to fetch
  issue_limit: 20

# Additional directories to pass to the agent via its extra_dirs_flag.
# Relative paths resolve against the main repo root.
extra_dirs: []

# Agent lifecycle hooks -> pane status (see "Agent hooks" above).
hooks:
  enabled: false
  task_context: true # task brief for agents in issue worktrees

# `hive work` (see "hive work" above). artifacts and forge_identity are
# replaced whole by a higher config layer, never merged.
work:
  workflow_by_label: {} # e.g. {bug: bugfix}
  artifacts:
    backend: local # forge | s3 | local
    # s3: {bucket: agent-work, prefix: hive/, endpoint: ..., region: ...}
  # How agents log in on this host (see "Agent logins" above).
  agent_auth:
    claude: login # login | oauth_token | api_key
    codex: login # login | api_key
  # Env names (globs allowed) shell steps never get, e.g. [GH_TOKEN].
  shell_env_deny: []
  # An agent at its usage or rate limit pauses until the reported reset time
  # (Claude: "resets 11pm (America/Chicago)"; Codex: "try again at 7:37 PM",
  # "try again in 2 hours", and similar; no zone means this host's), up to
  # this long. A later reset sends the ticket to a human. A usage limit with
  # no readable reset time does not use error retries: hive retries it up to
  # 12 times, waiting 30 minutes each (less when this cap is under 6h, so the
  # waits add up to at most this cap), then sends the ticket to a human. A
  # cap of a few seconds means 12 retries with almost no wait. A rate limit
  # with no readable reset time clears sooner, so it is retried like any
  # error: after 30 seconds, 2 minutes and 5 minutes, then the ticket goes to
  # a human.
  usage_limit_max_wait: 6h
  # Where `hive ticket new` (and /hive-workflow) creates tickets: local or
  # github. Unset: it needs --source, and the chat skill asks you.
  ticket_source: null
  # Who hive acts as on GitHub (see "GitHub App identity"): token is gh's
  # own login; github_app needs app_id and private_key_env.
  forge_identity:
    mode: token # token | github_app
  # What a GitHub run shows on its PR (see "Reviews and review threads").
  forge_reports:
    reviews: false # findings as review comments; resolve hive's old threads
    checks: false # a commit status per step (hive/<step path>); app: a check run
    thread_replies: false # with reviews: reply with the reviewed commit first
    in_progress: false # with checks in app mode: a run per step from its start
    minimize_outdated: false # forge store: collapse a step's older result comments

# Env re-read before every agent launch (see "env" below).
env:
  refresh_from_shell: false
  shell_command: []
  project: auto
  timeout: 5
```

### Configuration Options

#### `agents.order`

- **Type:** `list[string]`
- **Default:** `["claude", "gemini", "codex", "agent", "copilot"]`
- **Description:** Priority order for agent auto-detection. First available agent wins.

#### `agents.configs.<name>.resume_args`

- **Type:** `list[string]`
- **Default:** Varies per agent
- **Description:** Arguments to prepend when using `--resume`. Set to `[]` to disable resume for an agent.

#### `agents.configs.<name>.skip_permissions_args`

- **Type:** `list[string]`
- **Default:** Varies per agent
- **Description:** Arguments to add when using `--skip-permissions` mode.

#### `agents.configs.<name>.extra_dirs_flag`

- **Type:** `string` (optional)
- **Default:** Varies per agent (`null` if not supported)
- **Description:** CLI flag the agent uses for additional directories (e.g., `--add-dir` for Claude, `--include-directories` for Gemini).

**Built-in agent defaults:**
| Agent | Resume Args | Skip Permissions Args | Extra Dirs Flag |
|-------|-------------|----------------------|-----------------|
| claude | `["--continue"]` | `["--dangerously-skip-permissions"]` | `--add-dir` |
| copilot | `["--continue"]` | `["--allow-all"]` | `--add-dir` |
| codex | `["resume", "--last"]` | `[]` (`extra_args: ["--approve-for-me"]` is always on; codex rejects it alongside sandbox/approval flags) | `--add-dir` |
| gemini | `["--resume", "latest"]` | `["-y"]` | `--include-directories` |
| agent | `["resume"]` | `["-f"]` | — |
| cursor-agent | `["resume"]` | `["-f"]` | — |

#### `resume.enabled`

- **Type:** `boolean`
- **Default:** `false`
- **Description:** Default value for `--resume` flag when not explicitly specified.

#### `worktrees.enabled`

- **Type:** `boolean`
- **Default:** `true`
- **Description:** Enable/disable worktree features. When `false`, `hive wt` commands will error.

#### `worktrees.parent_dir`

- **Type:** `string`
- **Default:** `"~/.worktrees/{repo}/{branch}"`
- **Description:** Directory template for worktrees. Supports `~` expansion and placeholders: `{repo}` (repo path name, e.g., `Projects--dotfiles`), `{branch}` (sanitized branch name). When `{repo}` is absent, a flat `{repo}--{branch}` directory is used automatically.

#### `worktrees.resume`

- **Type:** `boolean`
- **Default:** `false`
- **Description:** Default `--resume` flag for worktree sessions (separate from `resume.enabled`).

#### `worktrees.skip_permissions`

- **Type:** `boolean`
- **Default:** `false`
- **Description:** Default `--skip-permissions` flag for worktree sessions.

#### `worktrees.fetch_interval`

- **Type:** `float` (seconds)
- **Default:** `300`
- **Description:** How often the worktree picker runs `git fetch origin`.
  The picker paints from the worktree list first and refreshes branches,
  dirty/ahead/behind markers and GitHub issues in the background; the
  fetch runs only when `.git/FETCH_HEAD` is older than this, so many
  pickers starting at once (the multi-agent layout) share one fetch.
  Env: `HIVE_WORKTREES_FETCH_INTERVAL`.

#### `worktrees.auto_select`

Auto-select configuration for the worktree picker. When enabled, automatically selects a branch after a timeout. Any keypress cancels.

- **`auto_select.enabled`** (`boolean`, default `false`): Enable auto-selection.
- **`auto_select.branch`** (`string`, default `"-"`): Branch to auto-select. Use `"-"` for the repo's default branch.
- **`auto_select.timeout`** (`float`, default `3.0`): Seconds before auto-selection (0 for instant).

#### `worktrees.symlink_files`

- **Type:** `list[string]`
- **Default:** `[]`
- **Description:** Files to symlink from main repo into each new worktree. Paths are relative to the repo root. Useful for files like `.env` that should stay in sync across worktrees.

#### `worktrees.copy_files`

- **Type:** `list[string]`
- **Default:** `[]`
- **Description:** Files to copy from main repo into each new worktree. Paths are relative to the repo root. Useful for files that need independent copies per worktree.

#### `worktrees.post_create`

- **Type:** `list[object]`
- **Default:** See example above
- **Description:** Commands to run after creating a worktree.

Each item can be:

- A string: `"npm install"` (always runs)
- An object with conditions:
  ```yaml
  - command: "pnpm install"
    if_exists: "pnpm-lock.yaml"
  ```

#### `mux.backend`

- **Type:** `"auto" | "zellij" | "tmux"`
- **Default:** `"auto"` (`get_mux()` picks Zellij inside a Zellij session,
  tmux inside a tmux session, else `None`)
- **Description:** Which multiplexer `hive session` (and everything that
  calls `get_mux()`) uses. See [`hive session` and the tmux
  backend](#hive-session-and-the-tmux-backend).

#### `zellij.layout`

- **Type:** `string` (optional)
- **Default:** `"agent"` (renders the one-tab layout described in [Session
  layout](#session-layout))
- **Description:** Layout to use with `hive zellij`. Accepts: `"agent"`
  (rendered fresh on every start), `"agent-16"` (the old hand-maintained
  16-pane session, a static bundled file), the name of a layout in Zellij's
  own layout dir (`~/.config/zellij/layouts/`), or an explicit path /
  anything ending in `.kdl` (`~` is expanded). Set to `null` to use Zellij's
  built-in default layout. Run `hive zellij layout-path [name]` to see what
  a value resolves to.

#### `zellij.control_plane`

- **Type:** `string` (`"right"`, `"bottom"`, `"none"`, or `"tab"`)
- **Default:** `"tab"`
- **Description:** Where the `hive status --watch` board lives. `"right"`
  nests a `--compact` pane under the agent pane's own column (that
  pane on top, the control plane at the bottom); `"bottom"` gives it a
  full-width `--compact` row under every agent pane instead; `"none"` omits
  it entirely; `"tab"` gives it its own dedicated first tab (full,
  uncompacted), created right away alongside the agents tab, which starts at
  tab 2 and is the one focused on attach.

#### `zellij.session_name`

- **Type:** `string`
- **Default:** `"{repo}"`
- **Description:** Session name template. Supports `{repo}` (repository name) and `{agent}` (agent name) placeholders.

#### `zellij.pane_labels`

- **Type:** `list[string]`
- **Default:** the sixteen names used by the `agent-16` layout's `c1: Anton` … `c16: Petro` panes
- **Description:** Labels for agent panes, in pane-number order. Inside a
  Zellij session, a `hive run` started outside the layout (a pane you opened
  by hand) picks the first pane number no other `hive run` in the session
  holds and takes its label from this list, so its title reads like the
  layout's own panes. Env: `HIVE_ZELLIJ_PANE_LABELS` (comma-separated).

#### `zellij.pane_label_pool`

- **Type:** `list[string]`
- **Default:** 70 names (Ukrainian and American), see `config/default.yml`
- **Description:** Fallback names for on-demand pane numbers beyond
  `pane_labels` (c17, c18, …). One is picked at random, excluding any name
  already in use by a live or pending pane in the session, so opening many
  more agents than `pane_labels` has entries still gets real names instead
  of a bare `c17`; only exhausting both lists at once falls back to that.
  Env: `HIVE_ZELLIJ_PANE_LABEL_POOL` (comma-separated).

#### `zellij.keybinds`

- **Type:** `object`
- **Default:** the five bindings in [Hotkeys](#hotkeys)
- **Description:** Hotkeys shipped inside the rendered `"agent"` session
  file — never the user's own Zellij config, except `new_agent_pane`, which
  deliberately replaces Zellij's own default `Alt n` binding.
  - **`keybinds.enabled`** (`boolean`, default `true`): master switch for all
    five bindings.
  - **`keybinds.new_agent_pane`** (`string | null`, default `"Alt n"`):
    `hive pane new`.
  - **`keybinds.new_agent_tab`** (`string | null`, default `"Alt Shift n"`):
    `hive tab agents`.
  - **`keybinds.floating_shell`** (`string | null`, default `"Alt Shift s"`):
    `hive wt exec --here`.
  - **`keybinds.control_plane`** (`string | null`, default `"Alt m"`):
    `hive status --toggle`.
  - **`keybinds.worktree_shell`** (`string | null`, default `"Alt Shift w"`):
    `hive wt exec --worktree -` — the interactive picker, then a shell.

  A key set to `null` disables just that one binding. Zellij key syntax:
  `"Alt a"`, `"Alt Shift s"`.

#### `zellij.floating_shell_command`

- **Type:** `string` (optional)
- **Default:** `null` (uses `$SHELL`)
- **Description:** Command the floating-shell and worktree-shell hotkeys
  (and `hive pane shell --floating`) run. Split with `shlex` the same way
  `tabs:` pane commands are.

#### `tabs`

- **Type:** `dict[string, TabConfig]`
- **Default:** `{}`
- **Description:** User-defined tool tabs, opened the same way as the
  bundled ones (`teams`, `shell`, `workflow`, `git`, `tests`, `nvim`). A key
  matching a bundled name overrides it; any other key adds a new tab.
  ```yaml
  tabs:
    docs:
      panes:
        - name: docs
          command: "less README.md"
        - name: shell
          suspended: true
  ```
  Each pane: `name` (required), `command` (a string, split with `shlex`, or
  a list of argv strings; omitted/empty makes a plain shell pane), `cwd`,
  `size` (`"30%"` or a cell count), `suspended` (start suspended, Enter to
  launch).

#### `github.fetch_issues`

- **Type:** `boolean`
- **Default:** `true`
- **Description:** Fetch GitHub issues in worktree picker for branch suggestions.

#### `github.issue_limit`

- **Type:** `integer`
- **Default:** `20`
- **Description:** Maximum number of issues to fetch.

#### `extra_dirs`

- **Type:** `list[string]`
- **Default:** `[]`
- **Description:** Additional directories to pass to the agent via its `extra_dirs_flag`. Relative paths resolve against the main repo root.

#### `hooks.enabled`

- **Type:** `boolean`
- **Default:** `false`
- **Description:** Wire agent lifecycle hooks to the pane's status (see [Agent hooks](#agent-hooks)).

#### `env`

A Zellij or tmux session keeps the env it started with. Every pane inherits
that env, so an expired token or a value you changed in your shell config
stays stale until you restart the session. The `env` settings make hive
re-read fresh values each time it launches an agent: every `--restart`
iteration and every new pane. A running agent keeps its env; restart the
agent to pick up new values.

Order, lowest first: the inherited env, the fresh shell, the project env,
hive's own `HIVE_*` vars, the agent profile's env. Sources only add or
replace values. Removing a var from your shell config doesn't unset it. A
source that fails is skipped (`HIVE_TRACE=1` shows why).

- **`env.refresh_from_shell`** (`boolean`, default `false`): run a fresh
  login shell and apply the vars it exports. The shell starts with only
  `HOME`, `USER`, `SHELL`, `TERM`, locale, `TMPDIR`, `XDG_*` and a basic
  `PATH`, so stale inherited values can't mask your config. `PATH`, `TERM`,
  `PWD`, `SHLVL` and `ZELLIJ*`/`TMUX*`/`HIVE_*`/`DIRENV_*`/`__*` keep the
  session's values. Costs one shell start (about 0.3 s for fish) per launch.
- **`env.shell_command`** (`list[string]`, default `[]` = `[$SHELL, "-l",
  "-c", "env -0"]`): the command that prints NUL-separated `KEY=VALUE`
  pairs. Use `["zsh", "-l", "-i", "-c", "env -0"]` if you export the value
  in `.zshrc`, or fish's `status is-interactive` block.
- **`env.project`** (`auto` | `direnv` | `dotenv` | `off`, default `auto`):
  per-directory env for the launch directory. `direnv` runs `direnv export
  json` when an `.envrc` exists in that directory or a parent; it evaluates
  the `.envrc` anew each time, and a blocked `.envrc` changes nothing.
  `dotenv` reads `.env` in the launch directory. `auto` uses direnv when it
  is installed, else `.env` (with direnv, load `.env` with `dotenv` in your
  `.envrc`).
- **`env.timeout`** (`float`, default `5`): seconds allowed for the shell
  or direnv.

#### `agents.configs.<name>.hooks.mode`

- **Type:** `"cli" | "profile" | "unsupported"`
- **Default:** `"unsupported"` (`"cli"` for claude/codex, `"profile"` for gemini, in the bundled defaults)
- **Description:** How hive wires this agent's hook mechanism to `hive-hook` when `hooks.enabled` is true (see [Agent hooks](#agent-hooks)).

### Environment Variables

Environment variables use the `HIVE_` prefix and take precedence over config files:

| Variable                          | Type    | Description                                    |
| --------------------------------- | ------- | ---------------------------------------------- |
| `HIVE_AGENTS_ORDER`               | CSV     | Agent priority order, e.g., `claude,gemini`    |
| `HIVE_AGENT`                      | string  | Override agent for this session (set by picker) |
| `HIVE_AGENT_PROFILE`              | string  | Active config profile name (set by picker or `--profile`) |
| `HIVE_RESUME_ENABLED`             | boolean | Enable resume by default                       |
| `HIVE_WORKTREES_ENABLED`          | boolean | Enable worktrees feature                       |
| `HIVE_WORKTREES_PARENT_DIR`       | string  | Directory template for worktrees               |
| `HIVE_WORKTREES_RESUME`           | boolean | Default resume for worktree sessions           |
| `HIVE_WORKTREES_SKIP_PERMISSIONS` | boolean | Default skip-permissions for worktree sessions |
| `HIVE_WORKTREES_FETCH_INTERVAL`   | float   | Seconds between picker-started `git fetch origin` runs |
| `HIVE_ZELLIJ_LAYOUT`              | string  | Zellij layout name                             |
| `HIVE_ZELLIJ_SESSION_NAME`        | string  | Session name template                          |
| `HIVE_GITHUB_FETCH_ISSUES`        | boolean | Fetch GitHub issues                            |
| `HIVE_GITHUB_ISSUE_LIMIT`         | integer | Max issues to fetch                            |
| `HIVE_HOOKS_ENABLED`              | boolean | Wire agent lifecycle hooks to the pane's status |
| `HIVE_ENV_REFRESH_FROM_SHELL`     | boolean | Apply a fresh login shell's env at each agent launch |
| `HIVE_ENV_PROJECT`                | `auto`\|`direnv`\|`dotenv`\|`off` | Per-directory env source at each agent launch |
| `HIVE_MUX_BACKEND`                | `auto`\|`zellij`\|`tmux` | Multiplexer backend, overriding `mux.backend` |
| `HIVE_PANE_ID`                    | integer | Agent pane number (c1..c16); set by the layout, self-assigned by `hive run` otherwise |
| `HIVE_PANE_LABEL`                 | string  | Pane label in the title (`c1: Anton`); from `zellij.pane_labels`, falling back to `zellij.pane_label_pool`, when self-assigned |
| `HIVE_PANE_SOCK`                  | path    | Pane-state socket served by this pane's `hive run` (exported to the agent) |
| `HIVE_TRACE`                      | `1`     | Trace phase marks, spawned commands and refiner timings to stderr |

**Legacy variables** (still supported, lower precedence than `HIVE_*`):

- `AGENT`: Override agent selection for current command

### Example Configurations

**Minimal project config:**

```yaml
# .hive.yml
agents:
  order: [claude, gemini]
```

**TypeScript project:**

```yaml
# .hive.yml
worktrees:
  post_create:
    - command: "pnpm install --frozen-lockfile"
      if_exists: "pnpm-lock.yaml"
  copy_files:
    - ".env.local"
```

**Python project with uv:**

```yaml
# .hive.yml
worktrees:
  post_create:
    - command: "mise trust"
      if_exists: ".mise.toml"
    - command: "uv sync --frozen"
      if_exists: "pyproject.toml"
```

**Personal overrides (git-ignored):**

```yaml
# .hive.local.yml
resume:
  enabled: true # Always resume by default

github:
  fetch_issues: false # Don't fetch issues (faster)
```

## Config Profiles

Config profiles let you run the same agent with an isolated config directory —
separate credentials, history, settings, and session state. This is the same
idea as `alias claude-work='CLAUDE_CONFIG_DIR=~/.claude-work claude'`, but
managed interactively through the worktree picker.

### Storage layout

Profiles are stored at `$XDG_CONFIG_HOME/hive/profiles/<agent>/<profile>/`
(default: `~/.config/hive/profiles/claude/work/`). Each profile directory
**is** the agent's config home — it is passed directly to the agent via its
config-dir env var.

### Using profiles

**In the worktree picker** (`hive run -w=-` or `hive run --restart`):

| Key | Action |
|-----|--------|
| `^P` | Open profile picker |

The profile picker shows:
- `<default>` — use the agent's default config dir (no override)
- Existing profiles in `$XDG_CONFIG_HOME/hive/profiles/<agent>/`
- `＋ new profile…` — type a name to create a new profile directory

The active profile is shown in the header: `Agent 1 [claude] [profile: work]`.

**Via CLI flag:**

```bash
hive run -p work              # Use 'work' profile
hive run --profile personal   # Use 'personal' profile
HIVE_AGENT_PROFILE=work hive run  # Via env var (persists to child processes)
```

`HIVE_AGENT_PROFILE` round-trips through restart loops and nested hive calls.
Switching agent via `^A` resets the profile (profiles are agent-scoped).

### Login isolation per agent

All five supported agents redirect **config + session history** cleanly.
**Login credentials** vary:

| Agent | Config-dir var | Login isolation |
|-------|---------------|-----------------|
| `claude` | `CLAUDE_CONFIG_DIR` | ✅ Fully isolated |
| `gemini` | `GEMINI_CLI_HOME`¹ | ✅ hive sets `GEMINI_FORCE_FILE_STORAGE=true` automatically |
| `codex` | `CODEX_HOME` | ✅ hive seeds `config.toml` with `cli_auth_credentials_store = "file"` |
| `copilot` | `COPILOT_HOME` | ⚠️ Config+history isolated; auth token lives in OS Keychain (shared) |
| `agent` / `cursor-agent` | `CURSOR_CONFIG_DIR` | ⚠️ Config+chats isolated; tokens in OS Keychain (no clean env knob) |

¹ `GEMINI_CLI_HOME` is source-verified but undocumented in official Gemini CLI
docs as of nightly v0.47 — verify against your installed version.

### Per-agent config in hive.yml

You can override or extend profile config per agent:

```yaml
agents:
  configs:
    claude:
      profile:
        config_dir_env: CLAUDE_CONFIG_DIR  # override env var name if needed
    myagent:
      profile:
        config_dir_env: MYAGENT_HOME
        extra_env:
          MYAGENT_FILE_CREDS: "true"      # set when profile is active
        seed_files:
          config.toml: |                   # written on profile creation
            credentials_store = "file"
```

## Architecture

### Module Structure

```
src/hive_cli/
├── app.py                  # Main CLI app entry point
├── agents/
│   └── detection.py        # Agent auto-detection logic
├── config/                 # Configuration module
│   ├── __init__.py         # Public API (load_config, reload_config)
│   ├── schema.py           # Dataclasses for config structure
│   ├── loader.py           # YAML loading and precedence
│   ├── merge.py            # Deep merge utility
│   └── defaults.py         # Default values
├── git/
│   ├── repo.py             # Git repository utilities
│   └── worktree.py         # Worktree management
├── utils/
│   ├── terminal.py         # Terminal output helpers
│   ├── fuzzy.py            # Fuzzy finder integration
│   ├── deps.py             # Dependency installation (post_create)
│   └── ...
├── layouts/
│   └── agent.kdl           # Bundled multi-agent Zellij layout
└── commands/
    ├── run.py              # hive run command
    ├── zellij.py           # hive zellij command
    ├── wt.py               # hive wt command group
    ├── exec_runner.py      # Core worktree execution logic
    ├── options.py          # Shared CLI option decorators
    └── ...
```

### Key Components

- **`exec_runner.py`**: Core execution logic for running commands in worktrees with restart support. Used by `hive run`, `hive wt exec`, and other commands.
- **`options.py`**: Shared Click option decorators for common options like `--worktree`, `--restart`, `--restart-delay`.

## Development

```bash
# Install dev dependencies
uv sync --dev

# Run tests
uv run pytest -v

# Run linter
uv run ruff check .

# Format (check-only: --check)
uv run ruff format .
```

See `CLAUDE.md` for an architecture overview and release process.
