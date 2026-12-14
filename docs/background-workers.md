# Background workers (k8s)

This page shows how to run `hive work loop` in a container, for example
as a Kubernetes Deployment. Each pod takes GitHub issues from one repo
and runs their headless agent states. Interactive and human states stay
for people.

Each item below is marked **verified** (checked in hive's code or tests)
or **unverified** (not tried in a real pod yet). Try the unverified items
in a test pod before you depend on them.

## What a worker does

- `hive work loop --source github --max N` keeps up to N tickets running.
  It takes `hive:ready` issues, issues in a headless agent state, and
  needs-input issues whose question has a settled reply. It never takes a
  human or interactive state, with or without `--interactive`.
  **Verified** (tests: `test_work_github_backlog.py`).
- A claim is a marker comment on the issue. Two pods that race for one
  issue: the oldest claim comment wins, and the other pod backs off.
  **Verified** (tests: `test_work_cross_host.py`, with fakes).
- A claim on another host is never judged by its pid, only by its expiry
  (15 minutes, renewed while the run lives). **Verified.**
- `loop` exits when nothing is left to take. The entrypoint below starts
  it again after a pause. **Verified.**
- With the s3 store, pods count and claim in turn: each pass holds a lease
  in the bucket (`<prefix>/.hive-admission/<owner>--<repo>.json`). The
  lease lists the tickets started under it until a pass sees them end (or
  finds the issue deleted), so a pod counts them even when GitHub's search
  has not caught up or shows them on a later page. Each claim is written
  to the lease before its run starts; if that write fails (another pod
  took the lease over, or the bucket refused it), the ticket goes back and
  no run starts. A long pass renews the lease before each claim, and
  claims nothing more once another pod took it over.
  **Verified** (tests: `test_work_cross_host.py`,
  `test_services_work_s3_lock.py`, with fakes).
- The first SIGTERM drains: hive stops its running agents, stores their
  steps as stopped, sets the tickets back and releases their claims, so
  another pod can take them at once. A SIGTERM that lands while `next`
  lets go of the lease hands its claim back before the run starts.
  **Verified** (with fakes).

## What a pod needs

Environment variables, by name. Put the values in a Secret.

| Name | For | Notes |
|---|---|---|
| `GH_TOKEN` | hive: `gh api` calls and `git push` | Never passed to agents. List it in `work.shell_env_deny` so shell steps do not see it either. Use a fine-grained token scoped to one repo. |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | hive: the s3 artifact store | `AWS_SESSION_TOKEN` too, if your keys need it. Never passed to agents or shell steps. |
| `CLAUDE_CODE_OAUTH_TOKEN` | Claude, with `work.agent_auth.claude: oauth_token` | Make it with `claude setup-token`. |
| `ANTHROPIC_API_KEY` | Claude, with `work.agent_auth.claude: api_key` | Billed per use. |
| `CODEX_API_KEY` | Codex, with `work.agent_auth.codex: api_key` | |
| `CLAUDE_CONFIG_DIR`, `CODEX_HOME` | optional: where the agents keep state | Point them at an emptyDir or a PVC. |

hive passes an agent only the login name its `work.agent_auth` mode
names, and fails before any step when that name is not set. Shell steps
never get those login names. **Verified.**

For Codex with `login`, mount `auth.json` into `$CODEX_HOME`. Codex
refreshes that file, so the folder must be writable, and a PVC keeps the
refreshed file across restarts. `OPENAI_API_KEY` is never passed.

## hive.yml

Mount it as a ConfigMap at `$XDG_CONFIG_HOME/hive/hive.yml` (for example
`/etc/xdg/hive/hive.yml` with `XDG_CONFIG_HOME=/etc/xdg`).

```yaml
work:
  artifacts:
    backend: s3
    s3: {bucket: agent-work, prefix: hive/, region: us-east-1}
  agent_auth:
    claude: oauth_token
    codex: api_key
  # Shell steps run code the agents wrote: keep the forge token from them.
  shell_env_deny: [GH_TOKEN, GITHUB_TOKEN]
```

`shell_env_deny` is empty by default, also in pods. hive cannot tell
reliably that it runs in a pod, and local shell steps that call `gh` need
the token. The shipped default workflow's only shell step is
`hive work findings`, which needs no token. Set it as above unless a
shell step of yours calls `gh`.

The s3 store lets every pod see one ticket's artifacts, so a ticket that
one pod started can go on in another. A GitHub ticket's artifacts live
under `hive/gh-<owner>--<repo>-<N>/`. **Verified.**

## Handing a ticket from pod to pod

- **Commits go to origin before results go to the bucket.** With the s3
  store, the runner pushes the ticket's branch after each commit, and only
  then stores the step's results. A chat's `hive work done` pushes too.
  So a pod that reads a result from the bucket can always fetch the
  commits it describes. Each push can start your CI on that branch.
  **Verified** (`test_work_github_s3.py`, two clones of one origin).
- **A run first brings its branch up to origin's,** once it holds the
  claim, so no other pod pushes meanwhile. It fetches the branch and
  moves the local branch or worktree to it. It never drops a local
  commit that origin lacks, an uncommitted change in the worktree, or an
  untracked or ignored file that a new commit would overwrite: each stops
  the run with an error. **Verified.**
- **The branch is found by the ticket's prefix** (`gh-<N>-`), fetched
  from origin, so a renamed issue keeps its branch on every pod. A
  branch origin holds wins over a local one. If
  origin got the ticket's branch under another name after the run named
  its own, the run stops, and the next run takes that branch.
  **Verified.**
- **An agent session lives in one pod.** Each result records the host
  whose agent state holds its session. When a reply to a question
  arrives at another pod, that pod starts a new session with the answer
  and the stored artifacts, and does not try to resume the old one. The
  same holds for `resume: self`, a fixer's `resume` and a state's
  earlier visit. **Verified.**

## Sample image

There is no Dockerfile in the repo, because nothing would test it. Treat
this one as a starting point.

```dockerfile
FROM python:3.15-slim

# git and gh for hive; procps for `ps` (hive reads a claim's process start
# time); tini as PID 1 so signals reach hive and zombies are reaped.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git gh procps tini ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# Node for the agent CLIs.
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && npm install -g @anthropic-ai/claude-code @openai/codex \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv \
 && uv tool install --from git+https://github.com/igrybkov/hive.git 'hive-cli[s3]'
ENV PATH="/root/.local/bin:${PATH}"

COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
```

## Entrypoint

**Unverified** in a real pod. tini sends SIGTERM to its child only, which
is `sh`. So `sh` must pass it on to hive and then wait while hive hands
its tickets back. `run` starts each command in the background and waits.
When SIGTERM comes, the trap forwards it, and the first `wait` returns at
once. The second `wait` waits out hive's drain. Do not use `tini -g` to
signal the whole group instead: `sh` would die first, PID 1 would exit,
and the kernel would kill hive in the middle of its drain.

```sh
#!/bin/sh
set -u

child=
stop=
trap 'stop=1; [ -n "$child" ] && kill -TERM "$child"' TERM INT
run() { "$@" & child=$!; wait "$child"; wait "$child" 2>/dev/null; child=; }

# The runner commits each step with this identity.
git config --global user.name "hive worker"
git config --global user.email "hive-worker@example.com"

# Signed commits: if the repo requires them, mount a signing key and set
#   git config --global commit.gpgsign true
#   git config --global gpg.format ssh
#   git config --global user.signingkey /keys/signing.pub
# Otherwise leave signing off. Never work around a signing requirement.

# git push goes through gh, with GH_TOKEN.
gh auth setup-git

cd /work
[ -d repo ] || git clone "https://github.com/$REPO.git" repo || exit 1
cd repo || exit 1

while [ -z "$stop" ]; do
  git fetch --prune origin || true
  # Tickets whose runner died (another pod's claim expired): go on with them.
  [ -z "$stop" ] && run hive work resume --source github
  # New work, up to MAX at a time. Exits when nothing is left.
  [ -z "$stop" ] && run hive work loop --source github --max "${MAX:-2}"
  [ -z "$stop" ] && run sleep 60
done
```

## Deployment

```yaml
apiVersion: v1
kind: Secret
metadata: {name: hive-worker}
stringData:
  GH_TOKEN: "..."
  AWS_ACCESS_KEY_ID: "..."
  AWS_SECRET_ACCESS_KEY: "..."
  CLAUDE_CODE_OAUTH_TOKEN: "..."
  CODEX_API_KEY: "..."
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: hive-worker}
spec:
  replicas: 2
  selector: {matchLabels: {app: hive-worker}}
  template:
    metadata: {labels: {app: hive-worker}}
    spec:
      terminationGracePeriodSeconds: 120  # time to hand tickets back
      containers:
        - name: worker
          image: registry.example.com/hive-worker:latest
          env:
            - {name: REPO, value: acme/widgets}
            - {name: MAX, value: "2"}
            - {name: XDG_CONFIG_HOME, value: /etc/xdg}
            - {name: CLAUDE_CONFIG_DIR, value: /state/claude}
            - {name: CODEX_HOME, value: /state/codex}
          envFrom:
            - secretRef: {name: hive-worker}
          volumeMounts:
            - {name: config, mountPath: /etc/xdg/hive}
            - {name: state, mountPath: /state}
            - {name: work, mountPath: /work}
      volumes:
        - name: config
          configMap: {name: hive-worker-config}  # holds hive.yml
        - name: state
          emptyDir: {}
        - name: work
          emptyDir: {}
```

## Limits

- **SIGTERM hands tickets back; it does not finish the step.** For
  `hive work next|loop|resume`, the first SIGTERM stops the running
  agents, stores their steps as stopped, sets the tickets back and
  releases the claims. A step that already finished still gets its
  commit and push. The uncommitted work of a stopped step is lost with
  the pod, and that step runs again elsewhere. A second SIGTERM (or
  SIGHUP) ends hive at once: then the ticket stays in progress until its
  claim expires (15 minutes), and `hive work resume --source github` in
  any pod goes on with it. **Verified** (with fakes).
- **Runs started outside the lease are not in its list.** A run from
  `hive work <ticket>`, or one started before this version, counts only
  while the search shows it in progress on the page a loop reads.
- **The admission lock needs a bucket that honors `If-Match`.** If the
  probe shows the bucket ignores or rejects it, hive warns once per loop
  and runs with no lock. A probe that gets no clear answer (a 5xx, no
  access, a timeout or throttling code even as a 400) ends the loop with
  an error instead; the entrypoint tries
  again. With no lock, two pods can each start `--max` runs at the same
  moment, so the total can overshoot for a while. A pod killed while it holds the
  lease (SIGKILL) blocks the others for at most 2 minutes, then they take
  it over. Pod clocks must agree within seconds (NTP). **Verified** (with
  fakes).
- **The s3 probes run again after a restart.** There are two: one for
  `If-None-Match` (every s3 user) and one for `If-Match` (the admission
  lock, on the first `loop` or `next`). Their cache
  (`$XDG_STATE_HOME/hive/s3-probes.json`) is on the pod's disk.
  **Verified.**
- **Shell steps get the runner's environment,** minus `AWS_*`, the
  agents' login names and the names in `work.shell_env_deny` (also when
  the step's own `env:` sets them). Without
  that setting they see `GH_TOKEN`. With it, a shell step that runs `gh`
  has no token. **Verified.**
- **`hive work show|findings <ticket>` copy the bucket into the run
  folder first** when the s3 store is set and the shell has the S3 keys
  (a pod's shell does). They only read the bucket. Inside a step, and
  without keys, they read the run folder as it is. **Verified.**
- **Codex `auth.json` must be writable.** Codex refreshes it.
- **Unverified:** whether `codex exec --ignore-user-config` (hive passes
  it) still reads `auth.json` from `$CODEX_HOME`.
- **Unverified:** whether a first `claude -p` with only
  `CLAUDE_CODE_OAUTH_TOKEN` and an empty `CLAUDE_CONFIG_DIR` needs
  onboarding state.
