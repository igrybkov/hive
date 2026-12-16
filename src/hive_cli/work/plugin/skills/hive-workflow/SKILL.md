---
name: hive-workflow
description: Drive a ticket through its hive work workflow from this chat. Use when the user runs /hive-workflow (or /hive:hive-workflow) with a ticket ref (local:12, #10), "continue <ticket>", or a free-text request to turn into a ticket. Runs headless states in the background, runs interactive states here in the chat, and records the user's decisions at human states.
argument-hint: "<ticket ref> | continue <ticket ref> [--workflow <name>] | <free-text request>"
---

# /hive-workflow

From the plugin (`claude --plugin-dir "$(hive work plugin-dir)"`) this is
`/hive:hive-workflow`. Installed with `hive work skill install` it is
`/hive-workflow`, for every agent it finds (`--agent claude|copilot|codex|all`
picks them).

You coordinate one ticket through its hive workflow. hive holds every bit
of state: the ticket's state, its artifacts, who works on it. You hold
none. Before each decision, ask hive again.

Rules:

- Call only `hive` commands to read or change the ticket. Run each
  `hive work ...` command on its own, never chained with `&&` or `;`.
- Never commit and never push. hive commits.
- Never edit the ticket file or the run folder by hand.
- Tell the user in short plain sentences what happened and what comes next.

## 1. Find the ticket

The argument is one of:

- A ticket ref (`local:12`, `#10`, `gh:owner/repo#10`), or `continue <ref>`:
  use that ticket. `continue` picks a ticket up at any time, in any
  session.
- `continue <ref> --workflow <name>`: the run starts with that workflow.
  Run `hive work show <ref>` first. If it lists no artifacts, the run has
  not started: add `--workflow <name>` to the first command that starts
  it (`hive work <ref>`, `hive work <ref> --headless` or `hive work take
  <ref>`), and to no later command. If it lists artifacts, leave the flag
  off: on a run that started already it would switch the ticket's
  workflow. Tell the user which workflow the run uses.
- Free text: make a ticket from it. Write a short title as the first line
  and the request as the body:

  ```bash
  hive ticket new "<title>
  <the user's request>"
  ```

  It prints the new ref on its first line (`local:3`, or
  `gh:owner/repo#42` for GitHub). Use that ref exactly. If it fails because no ticket
  source is configured, ask the user: local or GitHub? Then run it again
  with `--source local` or `--source github`. Tell the user they can set
  `work.ticket_source` in `.hive.yml` so you don't ask again.

Then run `hive work status` and `hive work show <ref>` to see where the
ticket is.

## In the ticket's tab

Run `printenv HIVE_TICKET_TAB`. If it prints this ticket's ref, you are
the coordinator pane of the ticket's tab (opened by `hive work <ref>` in
Zellij or tmux). Then follow this section instead of section 2:

- Never run `hive work take` here, and never `--headless`. Run
  `hive work <ref>` in the background (the Bash tool's background mode).
  When the prompt named `--workflow <name>` and `hive work show <ref>`
  lists no artifacts yet, the first `hive work <ref>` carries it
  (`hive work <ref> --workflow <name>`), and no later one does. With
  artifacts, leave it off (see section 1).
  It runs the headless steps, each agent step in its own pane that shows
  what the agent does, and stops where a person is needed.
- When it ends, read its report:
  - "Opened <step> in a pane": the interactive step waits in the new
    pane, which has focus. Tell the user to work there. The step ends
    when they finish it there (`hive work done` in that pane). Then run
    `hive work watch <ref> --until-stop` in the background. It ends when
    the step in the pane ends. Read its last line:
    - `■ run stopped: ready` with "recorded by the chat": run
      `hive work <ref>` in the background again at once. Do not wait for
      the user.
    - `■ run stopped:` with "stopped by `hive work stop`", or `error`:
      tell the user and wait.
    - A `?` line (a question): ask the user, as below.
    - needs-human, or the name of a human state: as in section 2.
    - Any other `■` line: run `hive work status <ref>` and act on it.
    If the watch itself failed, run `hive work status <ref>`: no chat
    session on the ticket means the step ended.
  - A question: ask the user, then run `hive work answer <ref> "<answer>"`
    in the background. It continues the run here.
  - "claimed by `<host>:chat:<id>`" naming a step: that step
    waits in a pane of this tab (for example after `hive work resume`
    reopened it).
    Tell the user to work there, then run
    `hive work watch <ref> --until-stop` in the background, as after
    "Opened <step> in a pane".
  - A human state, done, or "claimed by" a run: as in section 2.
  - "interactive steps ... `hive work approve`" (a workflow without
    states): offer `hive work approve <ref>` (skip the step),
    `hive work attach <ref>` (reopen the step's session as a chat, only
    when the step ran before), or
    `hive work <ref> --headless` (run it headless).
- When the user says a finding does not matter, run
  `hive work dismiss <ref> <id> --step <step>` (`hive work findings <ref>`
  lists the ids, with each step in brackets). Then continue the run with
  `hive work <ref>` in the background.
- `hive work stop <ref>` stops the run. Closing this pane loses nothing:
  hive holds every bit of state.
- Never run `hive work watch` here without `--until-stop`: it never
  ends on its own.

## 2. Act on the ticket's state

Run `hive work take <ref>`. It takes the state into this chat only when the
state is interactive. Otherwise it fails and says why. Act on what it says:

### It took the state: interactive

The output names the step, the take id, the worktree, and the prompt
between `--- prompt ---` and `--- end of prompt ---`. Keep the take id:
`done` and `release` need it. If the output has an `Earlier session:`
line, this state ran before in that session. Tell the user they can open
it with `claude --resume <id>` in the worktree to see that conversation.

1. Follow the prompt here in the chat, with the user. If it starts with a
   skill (for example `/grill`), run that skill. If it starts with the
   text of a workflow skill, follow that text. Work in the worktree
   folder it names. The prompt was written for an agent step, so two of
   its rules change here: ask the user directly instead of running
   `hive work ask`, and always pass `--ticket <ref> --take <take id>` to
   `hive work done`.
2. When the work is done, write a short summary (the result, the decisions,
   what the next state needs) to a file outside the repo, for example
   under `/tmp`.
3. Record it:

   ```bash
   hive work done --ticket <ref> --take <take id> --session "${CLAUDE_SESSION_ID}" --verdict pass --summary <file>
   ```

   `--session` lets a later visit of this state find this chat's session.
   Pass it as written. Only Claude chats carry a session; elsewhere the
   value stays unexpanded and hive ignores it.

   Use `--verdict fail` if the user decides the step failed. If the prompt
   lists moves, add `--move <state>` with the user's choice. The output
   says where the ticket is now.
4. If `done` fails (for example the commit failed because signing is
   locked), tell the user. When they fixed the cause, run the same
   `done` again. If it says the take has ended, another chat took the
   state over: tell the user and stop.
5. Go to section 2 again.

If the user wants to stop halfway, run
`hive work release <ref> --take <take id>`. The state then waits for a
chat or a pane again.

### "waits for a person": a human state

1. Show what needs review. `hive work show <ref>` lists the artifacts and
   their files. Read the newest summaries and show the user the parts that
   matter: the plan, the review findings, the open questions.
2. Ask the user what to do, in plain words. The error lists the moves.
3. Record the answer:
   - Approval or a decision: `hive work move <ref> <state>`.
   - Leaving `needs-human`: if the workflow has a state that finishes the
     work (for example a PR-notes or report state), offer a move there
     rather than `done`. A move to `done` runs nothing.
   - Feedback: `hive work comment <ref> "<feedback>"`. Then, if the user
     sends it back, `hive work move <ref> <state>`. The next agent state
     gets the comments as input.
   - A GitHub ticket (`#10`, `gh:owner/repo#10`) works the same way:
     `move` sets its state label and `comment` comments on the issue. Both
     need write access for the GitHub account hive acts as. If hive says it
     has no write access, tell the user: they can change the label or
     comment on the issue themselves.
4. If the ticket moved to a state hive runs, go to section 2 again.

### "waits for an answer": a step asked a question

Show the user the question. Take the answer in plain words, then run it in
the background (it resumes the step that asked):

```bash
hive work answer <ref> "<the answer>"
```

On a GitHub ticket it posts the answer on the issue and resumes the step.

When it ends, tell the user where the run stopped, then go to section 2
again.

### "a headless state", "run first" or "has no states"

A workflow without states cannot be taken into the chat. hive runs it
like a headless state.

Start the run in the background (the Bash tool's background mode), so the
chat stays free:

```bash
hive work <ref> --headless
```

Tell the user it runs. When it ends, read its report: the state it
reached and why it stopped.

- If the report shows a question (`hive work answer ... "<answer>"`), go to
  "waits for an answer".
- If the ticket is done or failed, or the run stopped where it
  stopped last time, stop here and tell the user what it needs.
- Otherwise tell the user where it is, then go to section 2 again.

To stop a background run, run `hive work stop <ref>`. If it says the
ticket runs on another host, tell the user which one: it can only be
stopped there.

### "is done"

Tell the user the ticket is done, with the branch from `hive work show`.

### "taken by a chat session"

Another chat session took this state, maybe one the user left. Tell the
user. Only if they say so, take it over with `hive work take <ref> --force`.
The other chat's `done` is then refused.

### "claimed by"

A run works on the ticket. Tell the user. `hive work status` shows who.
Do not take it over.
