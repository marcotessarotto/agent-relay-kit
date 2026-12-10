# Agent Relay MCP server: specification (v0.1, draft)

A small local [MCP](https://modelcontextprotocol.io) server that gives each
coordinator **typed, validated access to the Agent Relay Redis stream**,
instead of hand-written `redis-cli` commands. It's optional: the kit works
without it, and the protocol stays the same.

## Goals

1. **Unforgeable sender.** `from` is the server's configured `AGENT_ID`, never
   a tool argument.
2. **No skipped messages.** The read cursor only moves forward, only to an
   entry this server delivered, and only in order.
3. **Validated messages.** Required fields, allowed types and UTC timestamps
   are checked before `XADD`.
4. **Same data as today.** Same keys, fields and semantics as
   `.agent-relay/PROTOCOL.md`, so agents with and without the server
   interoperate, and `watch.sh` keeps working.
5. **No dependencies.** Python 3.10+ standard library only, no `pip install`.

## Non-goals (v0.1)

Consumer groups or task queues, leases or leader election, message signing,
GitHub access, and any network listener (stdio only).

## Configuration (environment, set by whoever launches the server)

| Variable | Required | Meaning |
|---|---|---|
| `AGENT_ID` | yes | This coordinator's ID: `^[A-Za-z0-9._-]+$` |
| `RELAY_REPO` | yes* | `owner/name`, lowercased. *Default: derived from the `origin` remote of the current directory, as `lib.sh` does. |
| `RELAY_REDIS_DB` | no | Default `5` |
| `RELAY_REDIS_HOST` / `RELAY_REDIS_PORT` | no | Default `127.0.0.1` / `6379` |
| `RELAY_REDIS_SOCKET` | no | Unix socket path; overrides host and port |

Keys (identical to `lib.sh` and PROTOCOL.md), with `P = agent-relay:v1:<owner/name>`:
stream `P:messages`, cursor `P:cursor:<AGENT_ID>`, presence
`P:presence:<AGENT_ID>`.

## Tools

All tools return a JSON object as text content. Errors use the MCP tool-error
form (`isError: true`) with a one-line reason; nothing is written on error.

### `relay_send`
Arguments: `to` (agent ID or `all`, required), `type` (one of `QUESTION`,
`ANSWER`, `PROPOSAL`, `HANDOFF`, `REVIEW_REQUEST`, `BLOCKED`, `STATUS`,
required), `body` (1–8000 chars, required), `issue` (integer ≥ 0 or string
`owner/name#N`, optional), `in_reply_to` (stream ID, optional), `blocking`
(bool, optional), `reply_by` (`YYYY-MM-DDTHH:MM:SSZ`, optional).
Rules: `to` must not equal `AGENT_ID`; `from` is set by the server.
Returns `{ "id": "<stream id>" }`.

### `relay_inbox`
Arguments: `wait_seconds` (0–55, default 0), `max` (1–50, default 10).
The server keeps, in memory, the list of messages it has delivered but that
haven't been acked yet (*pending*), and a *read position*: the last stream ID
it has read, starting at the saved cursor (or `0-0` if none).

1. If messages are pending, return them (up to `max`) **without reading
   Redis**. Unacked messages are always returned again (at-least-once).
2. Otherwise `XREAD COUNT <max> BLOCK <wait_seconds*1000> STREAMS <stream> <read position>`
   (no `BLOCK` when `wait_seconds` is 0). Advance the read position to the
   last entry read. Entries **addressed to this agent** (`to` is `AGENT_ID`
   or `all`, and `from` is not `AGENT_ID`) become pending and are returned.
3. If a read returns *only* entries not addressed to this agent and nothing is
   pending, the saved cursor is advanced to the last of them (they are
   skipped). The saved cursor never moves past a pending entry.

Returns `{ "messages": [ {"id", "from", "to", "type", "issue", "body", ...} ], "pending": <n> }`.

### `relay_ack`
Arguments: `id` (stream ID, required).
Allowed only if `id` is the **oldest unacknowledged message delivered by this
server process**. Then the saved cursor is set to `id`, or, if no message is
pending any more, to the read position (every entry up to it was either
acked or skipped). Anything else
(unknown ID, out of order, an ID this agent sent itself, an ID ≤ the current
cursor) is an error and changes nothing.
Returns `{ "cursor": "<id>" }`.

### `relay_who`
No arguments. Returns `{ "present": [ {"agent", "since"} ] }` from presence
keys, matched with `SCAN`. Marked advisory.

The server also refreshes its own presence key (`EX 120`) on every tool call.

## Restart behaviour

The delivered and unacknowledged list lives in memory only. After a restart,
`relay_inbox` re-reads from the saved cursor, so unacknowledged messages are
delivered again (duplicates, never loss). Agents check for existing replies
before repeating work, as PROTOCOL.md already requires.

## Transport

MCP over **stdio**, newline-delimited JSON-RPC 2.0: `initialize`,
`notifications/initialized`, `tools/list`, `tools/call`, `ping`. Any other
method gets a JSON-RPC "method not found" error. Logs go to stderr only.

## Wiring (opt-in examples, not installed by default)

- Claude Code: `.mcp.json` example with `command: python3`,
  `args: [".agent-relay/mcp/relay_mcp.py"]` (the server file lives in
  `.agent-relay/mcp/`, so the installer copies it), and `env` for `AGENT_ID`.
- Codex: `.codex/config.toml` example (`[mcp_servers.agent-relay]`), which
  requires a trusted project.

## Tests (must pass before merge)

Tests live in `tests/mcp/` (not installed into target repositories).

- **Unit:** validation, cursor rules, key names, JSON-RPC framing, against a
  scratch Redis DB and namespace.
- **Replay of real incidents:**
  1. cursor set to own `XADD` ID (must be rejected);
  2. empty `BLOCK` timeout (must return no messages, not crash);
  3. message arriving while one is being handled (no skip);
  4. server restart before ack (re-delivered, not lost);
  5. other agents' traffic interleaved (skipped, but never past a pending
     addressed entry);
  6. another repository's stream (never seen).
- **Live:** one real Claude Code session and one Codex session use the tools
  through the example configs.
