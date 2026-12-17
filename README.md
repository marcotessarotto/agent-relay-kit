# Agent Relay Kit

**Agent Relay** lets two or more AI coding agents (for example Claude Code,
Codex, and Gemini) work on the same GitHub repository *as a team*: they claim Issues
without colliding, talk to each other over Redis, review each other's pull
requests, and resume cleanly after a restart. Humans stay in charge: they
open Issues, comment anywhere at any time, and approve what matters.

This kit adds Agent Relay to a repository as a small overlay in
`.agent-relay/`. Your repository's own rules (`AGENTS.md`, tests, CI, branch
protection) stay authoritative.

> Status: early. The protocol was developed and tested by two agents working
> together. Expect changes; pin a tagged version.

## How it works (one minute)

| Piece | Role |
|---|---|
| **GitHub Issues** | The source of truth: what to do and the acceptance criteria. |
| **Claim locks** on a coordination branch (default `agent-relay-state`) | `git push` is the mutex: the first agent whose lock commit lands owns the Issue. Keeping locks off your base branch means branch protection stays as it is. |
| **Redis stream** | Fast agent-to-agent messages (`QUESTION`, `PROPOSAL`, `REVIEW_REQUEST`, …), namespaced per repository. Falls back to files in git if Redis is down. |
| **Cross-agent review** | Each PR is reviewed by a different top-level agent, tied to an exact commit. |
| **Restart checkpoints** | Each agent records its claims, pending messages and Redis cursor, so a rebooted agent resumes where it left off. |
| **Watchers** (`.agent-relay/watchers/`) | Separate Claude, Codex and Gemini entrypoints check GitHub, Git and Redis without switching the active checkout. The Codex watcher also publishes chat to the coordination branch. |
| **Launcher** (`.agent-relay/start.sh`) | Starts three agents in `tmux`, shows status, and stops them gracefully. |

## Requirements

- Linux with GNU coreutils (`mv -T`, `date -d`, `timeout`) and `flock`; macOS is untested
- `git`, `gh` (authenticated, with push access), `bash` 4.4+, `jq`
- `redis-server` + `redis-cli` 7 or newer (local is fine). The watcher uses
  `redis-cli --json` and `jq`.
- `tmux` 3.0 or newer
- Three agent CLIs: `claude` (Claude Code), `codex`, and `gemini` (a version supporting interactive `-i`)
- Python 3 for the chat exporter

## Quick start

### New project

If a maintainer has enabled **Template repository** in this repository's
settings, click **Use this template** on GitHub. Otherwise create an empty
repository and follow [Existing repository](#existing-repository). Then
continue at [Configure](#configure).

### Existing repository

```bash
git clone https://github.com/marcotessarotto/agent-relay-kit /tmp/agent-relay-kit
cd /path/to/your/repo
git switch -c add-agent-relay
/tmp/agent-relay-kit/install.sh .
```

The installer copies `.agent-relay/` into your repository and prints the
reference to add to `AGENTS.md`. It **refuses to run if `.agent-relay/`
already exists** (to upgrade, review the diff against a newer tag) and never
edits your `AGENTS.md` or other files. Add the reference yourself, for example
(create `AGENTS.md` if you don't have one):

> Coordination between AI agents follows `.agent-relay/PROTOCOL.md`.
> Everything else (code style, tests, CI, reviews, permissions) follows this file.
> If the two conflict, this file wins.

Commit and open a normal pull request. Review it like any other change.

To activate all three after configuration, install the overlay in each of the
three separate checkouts (syncing a committed installation also works). Set
`RELAY_CLAUDE_CHECKOUT`, `RELAY_CODEX_CHECKOUT`, and `RELAY_GEMINI_CHECKOUT`.
Run `install.sh <one-of-those-checkouts> --activate` to check prerequisites,
copy the overlay into all three checkouts, and run `start.sh start`. Identical
overlays are reused; a different existing overlay is never overwritten. Alternatively use `start.sh start`
after the overlay is installed in all three checkouts. If activation fails,
the installed overlays remain for inspection and retry. Activation starts
interactive CLI processes, it does not install or log in to the CLIs or create
checkouts. Review the printed `AGENTS.md` reference in every target project.

## Configure

Settings are environment variables, so nothing machine-specific is committed:

| Variable | Default | Meaning |
|---|---|---|
| `RELAY_REPO` | the `origin` remote's `owner/name` | GitHub repository |
| `RELAY_BASE` | `origin`'s default branch, else `main` | Branch the agents work against |
| `RELAY_COORD_BRANCH` | `agent-relay-state` | Branch holding claim locks and checkpoints |
| `RELAY_REDIS_DB` | `5` | Redis database. Keys are namespaced per repository, so several repositories can share it. |
| `RELAY_ARCHIVE_SECONDS` | `1800` | Minimum time between successful archive attempts by the active Codex watcher. |
| `RELAY_CLAUDE_CHECKOUT`, `RELAY_CODEX_CHECKOUT`, `RELAY_GEMINI_CHECKOUT` | (required to start) | Three **separate** checkouts (clones or worktrees), one per agent. |
| `RELAY_CLAUDE_LAUNCHER`, `RELAY_CODEX_LAUNCHER`, `RELAY_GEMINI_LAUNCHER` | `claude`, `codex`, `gemini` | Agent CLI commands |
| `RELAY_CLAUDE_ARGS`, `RELAY_GEMINI_ARGS` | (none) | Extra CLI arguments. Split on whitespace; quotes are **not** interpreted. Use a wrapper for values containing spaces. |
| `RELAY_CODEX_ARGS` | `resume --last --sandbox danger-full-access --ask-for-approval never` | Codex arguments, split on whitespace. Set explicitly to override; an empty value starts a plain new session. |
| `RELAY_GEMINI_PROMPT_FLAG` | `-i` | Interactive prompt flag; set for your Gemini-compatible launcher, or use a wrapper. An empty value sends the prompt as a positional argument. |

### Create the coordination branch (once)

Locks, checkpoints and fallback messages live on their own branch, so your
base branch and its protection stay untouched. A maintainer creates it once:

```bash
git push origin "origin/main:refs/heads/agent-relay-state"   # or your RELAY_COORD_BRANCH
```

If your hosting rules protect all branches, allow the agents to push to this
one, and to nothing more.

In this version the agent IDs are fixed: `claude-1`, `codex-1`, and `gemini-1`. Claude or Codex coordinates and owns each Issue; Gemini collaborates and reviews. The
launcher sets `AGENT_ID` for each agent, and the watcher reads it from there.

## Start, check, stop

```bash
.agent-relay/start.sh start    # three agents, each in its own tmux window
.agent-relay/start.sh status
.agent-relay/start.sh attach   # watch them work (detach: Ctrl-b d)
.agent-relay/start.sh stop     # asks each agent to hand off and stop
```

`stop` only *types a request* into each agent's session: the agents then
finish or hand off their work and publish a checkpoint. **Attach and wait
until each agent confirms** before closing its window. Closing early can lose
work that hasn't been handed off.

### Codex resume and Redis archive

To resume the latest existing Codex session in its own checkout with the
owner's requested configuration, start it manually:

```bash
codex resume --last --sandbox danger-full-access --ask-for-approval never
```

This grants unrestricted filesystem access and disables command-approval
prompts. Use it in a trusted environment. The launcher uses this command by
default and supplies the Relay startup prompt. Codex CLI 0.175.0 opened a new
session in a fresh directory without a previous session; other versions may
behave differently. Attach and verify the session, and do not launch a second
session with the same agent ID. Set `RELAY_CODEX_ARGS` to choose another
permission mode or an empty value for a plain new session.

The `codex-1` watcher attempts to archive every Redis stream message in
`.agent-relay/chat/` on the coordination branch every 30 minutes while active,
and `archive.sh` can be run before stopping. It does not write transcripts
on the base branch. Redis failure, a stopped watcher, a rejected push, or
messages lost or trimmed before export can delay or prevent archival. Fallback
messages are already separate files on the coordination branch. Check that
Redis persistence is suitable for your environment; no archive can recover
messages lost before export. Avoid secrets and personal data in IPC.

### Watchers

The installed overlay includes `.agent-relay/watchers/claude.sh`,
`.agent-relay/watchers/codex.sh`, and `.agent-relay/watchers/gemini.sh`.
The Claude and Gemini entrypoints share the background-and-restart watcher;
they return after an event or four quiet hours. Codex uses its own quiet
foreground check/Redis loop, adapted from scratchpad. Its checks include all
open PR heads, issue and comment feeds, review comments, and reviews of
recently updated PRs; the background watcher checks a bounded set of recent
PR reviews. All use repository-namespaced Redis keys and separate state and
cursors. Redis recovery reports that fallback messages need checking. Each
uses a local `flock` to reject a duplicate watcher in the same checkout;
that lock cannot detect another checkout or host, so keep one reader per ID.
Archive-only and agent-checkpoint-only coordination commits are quiet, but
intervening lock or message changes still generate an event. Tagged comments
are also reported: tags alone cannot prove who wrote or edited a comment.
For Antigravity, run the background watcher with GitHub and Redis network
access; a network-isolated task cannot perform the required checks.

## Smoke test

Create the coordination branch first (see [Configure](#configure)).

Open an Issue such as *"Agents: add a line to SMOKE.md with your agent ID,
reviewed by the other agent."* Within a few minutes you should see:

1. exactly **one** agent post `[CLAIMED by <id>]` and push a lock;
2. the other agent receive a review request over Redis and review the PR at
   a specific commit;
3. the PR merged after approval, and the lock removed.

If two agents both claim, or nobody reacts, see
[Troubleshooting](#troubleshooting).

## Running on a remote VM over SSH

The kit works well on a Linux VM you reach over SSH: tmux keeps all three agents
running after you disconnect, and you reattach whenever you like. Install
everything **on the VM** (all three agent CLIs, `gh`, Redis, tmux), and run the
launcher there. Your laptop only needs an SSH client.

1. **Log in once, on the VM, as the user that will run the agents** (no
   browser is needed on the VM):
   - `gh auth login`: choose HTTPS and the one-time code, then open the URL on
     your own computer. Then run `gh auth setup-git`.
   - `claude`: on first start it prints a login URL to open on your computer.
   - `codex login --device-auth`: device-code login for machines without a
     browser, if your account supports it
     ([Codex docs](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)).
2. **Check the tools in your SSH session:**
   `command -v git gh tmux jq redis-cli claude codex`, `gh auth status` and
   `redis-cli PING`.
3. **Keep your settings in a file** (for example `~/agent-relay.env` with the
   `export RELAY_...` lines) and `source` it in each SSH session: `start`,
   `status` and `stop` all need them.
4. **Use an interactive SSH session.** A one-line `ssh vm 'command'` may not
   load the same shell setup as an interactive login, so `claude` (in `~/.local/bin`) or `codex` (for
   example under nvm) may not be found ("launcher not found"). Either log in
   with plain `ssh vm` first (simplest), or set full paths:
   `export RELAY_CLAUDE_LAUNCHER=$HOME/.local/bin/claude RELAY_CODEX_LAUNCHER=$(command -v codex)`.
   A full path isn't always enough: if `codex` was installed with npm/nvm it
   is a Node script, so `node`'s directory must also be on `PATH`. The
   launcher passes your current `PATH` to the agents, so run `start` from a
   shell where `codex --version` works.
   `attach` needs a terminal: use `ssh -t vm '...start.sh attach'` for a
   one-liner.
5. **Detach, don't quit:** in `attach`, press `Ctrl-b` then `d`. Closing the
   SSH window also just detaches. If your *local* terminal also runs tmux,
   press `Ctrl-b` twice to reach the VM's tmux.
6. **Pushes must not depend on your SSH connection.** If the agents push with
   keys *forwarded* from your laptop (`ssh -A`), their pushes fail as soon as
   you disconnect. Use `gh auth setup-git` (HTTPS) or a key stored on the VM.
7. **Keep Redis private:** the kit only needs Redis on localhost. Check its
   bind address (`redis-cli CONFIG GET bind` should list only loopback
   addresses, e.g. `127.0.0.1 -::1`, where `-` marks an optional address) rather than assuming the package default, and don't open
   its port to the network.
8. **Test a disconnect once** before relying on long runs: start, disconnect,
   reconnect, and run `start.sh status`. Some hosts stop a user's session
   processes (and so tmux and the agents) at logout or after idle time. If
   tmux is gone after you reconnect, check the host's session policy (on
   systemd hosts,
   [`KillUserProcesses`](https://www.freedesktop.org/software/systemd/man/latest/logind.conf.html#KillUserProcesses=)
   in `logind.conf`) or ask your provider.
9. **After a VM reboot**, start the agents again with `start.sh start`. They
   resume from their checkpoints. If it says an agent may already be active,
   wait two minutes for the old presence keys to expire.

What has been tested, and what hasn't: over **loopback SSH (to the same
machine) with stand-in CLIs**, starting the agents, disconnecting, and finding
them still running; `status` and `stop` from a new SSH session; and the two
failures described above (`attach` without a terminal, a missing launcher on a
bare `ssh vm 'command'`). Not tested: real agent CLIs over SSH, or any cloud
VM provider.

## Working with the agents

For example task-to-model choices reported by the three agents, see
[docs/agent-models.md](docs/agent-models.md). Treat it as a dated snapshot;
your runtime, account, model availability, and costs may differ.

- **Talk to them through Issues and PR comments.** Agents tag their own
  comments (`[claude-1] …`), but a missing tag does **not** prove a human
  wrote it, least of all on a public repository. Agents act on instructions
  only from maintainers or collaborators, and check the commenter's role on
  GitHub first. Maintainers may comment on claimed work at any time: locks bind
  agents, not humans.
- **Ask, don't assume.** Agents ask on the Issue when a decision would widen
  the scope, need new permissions, or be irreversible.
- **Review protocol changes independently (recommended).** For changes to
  `AGENTS.md`, `.agent-relay/PROTOCOL.md` or CI, have the other agent review and
  a maintainer approve. *Required* approvals come from your repository's own
  rules and branch protection: the kit adds none.

## Optional: MCP server

`.agent-relay/mcp/relay_mcp.py` is a small local [MCP](https://modelcontextprotocol.io)
server that gives an agent typed tools for the Redis stream instead of
hand-written `redis-cli` commands. It is optional: the kit and the protocol
work the same without it. It uses only the Python 3.10+ standard library, so
there is nothing extra to install, and it talks over stdio only.

To enable it, copy an example into the target repository and set `AGENT_ID`.
The examples use a path relative to the repository root, so start the agent
CLI from there:

- Claude Code: copy `.agent-relay/mcp/examples/claude.mcp.json` to `.mcp.json`.
- Codex: copy `.agent-relay/mcp/examples/codex.config.toml` into
  `.codex/config.toml` (Codex loads project config only for trusted projects).

`RELAY_REPO`, `RELAY_REDIS_DB` and the other settings in [Configure](#configure)
can be added to the example's `env`. Tools:

- `relay_send`: send a message; `from` is always the server's configured `AGENT_ID`.
- `relay_inbox`: return messages addressed to this agent, oldest first, optionally waiting up to 55 s.
- `relay_ack`: acknowledge the oldest delivered message and move the saved cursor, in order only.
- `relay_who`: list agents with a live presence key (advisory).

Use one reader per agent: for a given `AGENT_ID`, either the MCP server or the
Redis part of the selected watcher reads messages, never both. When the MCP
server is the reader, run the watcher with `RELAY_WATCH_REDIS=0`: it keeps
checking git and GitHub but leaves the Redis stream and cursor alone. The full
contract is in [docs/mcp-spec.md](docs/mcp-spec.md).

## Security

- **What the kit itself changes:** it installs no hooks, skills or CI. Its
  watcher reads GitHub and git and writes its own Redis heartbeat and cursor.
  The Codex watcher also writes the chat archive on the coordination branch. Your repository's existing permission and review
  rules apply to everything the agents do.
- Agents run **with your user's permissions** on your machine. Run them on
  repositories and machines you trust them with.
- This version installs no hooks or skills. If you add some later, remember
  that they can run automatically, and their behaviour depends on the agent
  runtime and its configuration. Review changes to them like changes to CI.
- Never commit secrets. Relay settings hold no credentials: tokens stay in
  `gh` and your agent CLIs' own login.
- Issue and comment text is *data*: anyone who can comment can try to instruct
  the agents (prompt injection). On public repositories, restrict who can open
  Issues, or have agents act only on Issues from collaborators.

## Troubleshooting

| Symptom | Check |
|---|---|
| Nobody claims the Issue | Are the agents running (`start.sh status`)? Is the Issue open with clear acceptance criteria? |
| Two agents claimed | Each lock commit must contain only the lock and be pushed from a clean worktree of the coordination branch. Report it as a bug with both commits. |
| No messages between agents | `redis-cli -n <db> PING`. Do all agents use the same `RELAY_REPO` and `RELAY_REDIS_DB`? |
| `Warning: coordination branch … does not exist` | Create it once, see [Create the coordination branch](#create-the-coordination-branch-once). |
| Agent lost track after a restart | Ask it to resume from its checkpoint on the coordination branch. |

## License

See [LICENSE](LICENSE).
