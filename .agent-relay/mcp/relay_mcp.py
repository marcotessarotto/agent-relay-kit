#!/usr/bin/env python3
"""Agent Relay MCP server (spec: docs/mcp-spec.md, v0.1).

A stdio MCP server (newline-delimited JSON-RPC 2.0) that gives one coordinator
typed, validated access to the Agent Relay Redis stream described in
.agent-relay/PROTOCOL.md. Python 3.10+ standard library only.

Tools:
  relay_send   XADD a validated message; `from` is always AGENT_ID.
  relay_inbox  Return pending (delivered, unacked) messages, or read new ones.
  relay_ack    Acknowledge the oldest pending message and advance the cursor.
  relay_who    List presence keys (advisory).

Cursor rules: the saved cursor only moves forward, never past a pending
entry, and is only set to an acked entry, to the read position once nothing
is pending, or past a batch made only of entries for other agents. Pending
messages live in memory: after a restart they are delivered again from the
saved cursor (duplicates, never loss).

Every valid tool call refreshes `P:presence:<AGENT_ID>` (SET ... EX 120).
Calls rejected by validation return an error and write nothing to Redis.
Redis timeouts: connect 5 s, read wait_seconds + 5 s. If Redis is down the
tool returns an error and the next call reconnects. If the connection drops
after XADD was sent, the error says the message may have been stored.
Exactly one process (this server or watch.sh) may read for one AGENT_ID.

Environment: AGENT_ID (required), RELAY_REPO (default: from the `origin`
remote of the current directory), RELAY_REDIS_DB (5), RELAY_REDIS_HOST
(127.0.0.1), RELAY_REDIS_PORT (6379), RELAY_REDIS_SOCKET (overrides host/port).

Limits: one Redis connection, no consumer groups, no TLS or AUTH, stdio only.
Logs go to stderr; stdout carries only protocol messages.
"""
import datetime
import json
import os
import re
import socket
import subprocess
import sys
import time

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
TYPES = ("QUESTION", "ANSWER", "PROPOSAL", "HANDOFF", "REVIEW_REQUEST", "BLOCKED", "STATUS")
AGENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
REPO_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$")
ID_RE = re.compile(r"^[0-9]+-[0-9]+$")
FALLBACK_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9._-]+$")
UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def log(msg):
    print(f"agent-relay-mcp: {msg}", file=sys.stderr, flush=True)


class ToolError(Exception):
    """A one-line reason returned as an MCP tool error."""


class RedisError(Exception):
    """Connection-level failure; `sent` is True if the command reached the socket."""

    def __init__(self, text, sent=False):
        super().__init__(text)
        self.sent = sent


class ReplyError(RedisError):
    """An error reply from Redis (-ERR ...): the command was not applied."""


class Redis:
    """Minimal RESP2 client: one connection, reconnects after an error."""

    def __init__(self, host, port, sock_path, db):
        self.host, self.port, self.sock_path, self.db = host, port, sock_path, db
        self.sock = None
        self.buf = b""

    def _connect(self):
        if self.sock_path:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect(self.sock_path)
        else:
            s = socket.create_connection((self.host, self.port), timeout=5)
        self.sock, self.buf = s, b""
        try:
            if self._roundtrip(("SELECT", str(self.db)), 5) != "OK":
                raise RedisError("unexpected SELECT reply")
        except (OSError, RedisError, ValueError) as e:
            self.close()  # never keep a connection on the wrong DB
            raise RedisError(f"SELECT {self.db} failed: {e}") from None

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def call(self, *args, timeout=5):
        self.sent = connected = False
        try:
            if self.sock is None:
                self._connect()
            connected = True
            return self._roundtrip(args, timeout)
        except ReplyError as e:
            raise ReplyError(f"Redis error: {e}") from None
        except (OSError, RedisError, ValueError) as e:
            self.close()
            raise RedisError(f"Redis error: {e}", connected and self.sent) from None

    def _roundtrip(self, args, timeout):
        self.sent = False
        out = [b"*%d\r\n" % len(args)]
        for a in args:
            b = a if isinstance(a, bytes) else str(a).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(b), b))
        self.sock.settimeout(timeout)
        self.sent = True
        self.sock.sendall(b"".join(out))
        return self._read()

    def _line(self):
        while b"\r\n" not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RedisError("connection closed")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def _read(self):
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise ReplyError(rest.decode())
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            while len(self.buf) < n + 2:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise RedisError("connection closed")
                self.buf += chunk
            data, self.buf = self.buf[:n], self.buf[n + 2:]
            return data.decode("utf-8", "replace")
        if kind == b"*":
            n = int(rest)
            return None if n < 0 else [self._read() for _ in range(n)]
        raise RedisError(f"bad reply type {kind!r}")


def id_key(stream_id):
    a, b = stream_id.split("-")
    return int(a), int(b)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repo_from_git():
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    for prefix in ("https://github.com/", "ssh://git@github.com/", "git@github.com:"):
        if url.startswith(prefix):
            slug = url[len(prefix):].rstrip("/")
            return slug[:-4] if slug.endswith(".git") else slug
    return ""


def int_arg(args, name, default, lo, hi):
    v = args.get(name, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ToolError(f"'{name}' must be an integer from {lo} to {hi}")
    return v


def check_keys(args, allowed):
    extra = sorted(set(args) - set(allowed))
    if extra:
        raise ToolError(f"unknown argument(s): {', '.join(extra)}")


class Relay:
    def __init__(self, agent, repo, redis):
        self.agent, self.redis = agent, redis
        prefix = f"agent-relay:v1:{repo}"
        self.prefix = prefix
        self.stream = f"{prefix}:messages"
        self.cursor_key = f"{prefix}:cursor:{agent}"
        self.presence_key = f"{prefix}:presence:{agent}"
        self.pending = []      # [(id, fields)] delivered, not acked, in stream order
        self.acked = set()     # IDs acked by this process (idempotent retry)
        self.cursor = None     # saved cursor as known to this process
        self.read_pos = None   # last stream ID read by this process

    def load_cursor(self):
        if self.cursor is None:
            saved = self.redis.call("GET", self.cursor_key) or "0-0"
            if not ID_RE.match(saved):
                raise ToolError(f"saved cursor {saved!r} is not a stream ID; reconcile it first")
            self.cursor = self.read_pos = saved

    def save_cursor(self, new):
        """Set the saved cursor, forward only."""
        if id_key(new) > id_key(self.cursor):
            self.redis.call("SET", self.cursor_key, new)
            self.cursor = new

    def heartbeat(self):
        self.redis.call("SET", self.presence_key, utc_now(), "EX", "120")

    # --- tools ---------------------------------------------------------
    def relay_send(self, args):
        check_keys(args, ("to", "type", "body", "issue", "in_reply_to", "blocking", "reply_by"))
        to, mtype, body, issue = args.get("to"), args.get("type"), args.get("body"), args.get("issue")
        if not isinstance(to, str) or not (to == "all" or AGENT_RE.match(to)):
            raise ToolError("'to' must be an agent ID ([A-Za-z0-9._-]+) or 'all'")
        if to == self.agent:
            raise ToolError("'to' must not be this agent's own ID")
        if mtype not in TYPES:
            raise ToolError(f"'type' must be one of {', '.join(TYPES)}")
        if not isinstance(body, str) or not 1 <= len(body) <= 8000:
            raise ToolError("'body' must be a string of 1 to 8000 characters")
        if isinstance(issue, bool) or not isinstance(issue, int) or issue < 0:
            raise ToolError("'issue' is required: an integer >= 0 (0 = not about one issue)")
        fields = {"from": self.agent, "to": to, "type": mtype, "issue": str(issue), "body": body}
        if "in_reply_to" in args:
            irt = args["in_reply_to"]
            if not isinstance(irt, str) or not (ID_RE.match(irt) or FALLBACK_ID_RE.match(irt)):
                raise ToolError("'in_reply_to' must be a stream ID (<ms>-<seq>) "
                                "or a fallback ID (YYYYMMDDTHHMMSSZ-<agent>)")
            fields["in_reply_to"] = irt
        if "blocking" in args:
            if not isinstance(args["blocking"], bool):
                raise ToolError("'blocking' must be a boolean")
            fields["blocking"] = "true" if args["blocking"] else "false"
        if "reply_by" in args:
            rb = args["reply_by"]
            try:
                if not isinstance(rb, str) or not UTC_RE.match(rb):
                    raise ValueError
                datetime.datetime.strptime(rb, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                raise ToolError("'reply_by' must be a UTC time YYYY-MM-DDTHH:MM:SSZ") from None
            fields["reply_by"] = rb
        self.heartbeat()
        flat = [x for kv in fields.items() for x in kv]
        try:
            return {"id": self.redis.call("XADD", self.stream, "*", *flat)}
        except RedisError as e:
            if e.sent and not isinstance(e, ReplyError):
                raise RedisError(f"{e}; the message MAY have been stored: "
                                 "check the stream before resending") from None
            raise

    def relay_inbox(self, args):
        check_keys(args, ("wait_seconds", "max"))
        wait = int_arg(args, "wait_seconds", 0, 0, 55)
        limit = int_arg(args, "max", 10, 1, 50)
        self.heartbeat()
        self.load_cursor()
        if not self.pending:
            self._read_new(wait, limit)
        return {"messages": [dict(m, id=i) for i, m in self.pending[:limit]],
                "pending": len(self.pending)}

    def _read_new(self, wait, limit):
        deadline = time.monotonic() + wait
        while True:
            cmd = ["XREAD", "COUNT", str(limit)]
            timeout = 5
            if wait:
                block_ms = int((deadline - time.monotonic()) * 1000)
                if block_ms <= 0:
                    return
                cmd += ["BLOCK", str(block_ms)]
                timeout = block_ms / 1000 + 5
            reply = self.redis.call(*cmd, "STREAMS", self.stream, self.read_pos, timeout=timeout)
            if not reply:
                return  # nil: BLOCK timed out or nothing new
            entries = reply[0][1]
            if not entries:
                return
            mine = []
            for eid, flat in entries:
                f = dict(zip(flat[0::2], flat[1::2]))
                if f.get("to") in (self.agent, "all") and f.get("from") != self.agent:
                    mine.append((eid, f))
            last = entries[-1][0]
            if mine:
                self.pending.extend(mine)
                self.read_pos = last
                return
            self.save_cursor(last)  # only others' traffic and nothing pending: skip it
            self.read_pos = last
            if not wait and len(entries) < limit:
                return

    def relay_ack(self, args):
        check_keys(args, ("id",))
        mid = args.get("id")
        if not isinstance(mid, str) or not ID_RE.match(mid):
            raise ToolError("'id' must be a stream ID like 1700000000000-0")
        if mid in self.acked:
            self.heartbeat()
            return {"cursor": self.cursor, "already_acked": True}
        if self.cursor is not None and id_key(mid) <= id_key(self.cursor):
            raise ToolError(f"{mid} is not after the current cursor {self.cursor}")
        if not self.pending or self.pending[0][0] != mid:
            if any(i == mid for i, _ in self.pending):
                raise ToolError(f"{mid} is not the oldest pending message ({self.pending[0][0]})")
            raise ToolError(f"{mid} is not a pending message delivered by this server")
        self.heartbeat()
        # Write the cursor first: if that fails, the entry stays pending.
        self.save_cursor(mid if len(self.pending) > 1 else self.read_pos)
        self.pending.pop(0)
        self.acked.add(mid)
        return {"cursor": self.cursor}

    def relay_who(self, args):
        check_keys(args, ())
        self.heartbeat()
        head = f"{self.prefix}:presence:"
        pattern = re.sub(r"([*?\[\]\\])", r"\\\1", head) + "*"
        keys, cur = set(), "0"
        while True:
            cur, batch = self.redis.call("SCAN", cur, "MATCH", pattern, "COUNT", "200")
            keys.update(batch)
            if cur == "0":
                break
        present = []
        for k in sorted(keys):
            since = self.redis.call("GET", k)
            if since is not None:
                present.append({"agent": k[len(head):], "since": since})
        return {"present": present, "advisory": True}


STR = {"type": "string"}
TOOLS = [
    {"name": "relay_send",
     "description": "Send a message on the Agent Relay stream. 'from' is set by the server.",
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "required": ["to", "type", "body", "issue"], "properties": {
                         "to": {"type": "string", "pattern": AGENT_RE.pattern,
                                "description": "Recipient agent ID or 'all' (not yourself)"},
                         "type": {"type": "string", "enum": list(TYPES)},
                         "body": {"type": "string", "minLength": 1, "maxLength": 8000},
                         "issue": {"type": "integer", "minimum": 0,
                                   "description": "Issue number, 0 = not about one issue"},
                         "in_reply_to": {"type": "string",
                                         "pattern": f"{ID_RE.pattern}|{FALLBACK_ID_RE.pattern}"},
                         "blocking": {"type": "boolean"},
                         "reply_by": {"type": "string", "pattern": UTC_RE.pattern,
                                      "description": "UTC, YYYY-MM-DDTHH:MM:SSZ"}}}},
    {"name": "relay_inbox",
     "description": "Return messages for this agent. Unacked messages are returned again "
                    "until relay_ack; ack them in order after handling.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
         "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 55, "default": 0},
         "max": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}}},
    {"name": "relay_ack",
     "description": "Acknowledge the oldest pending message after handling it; advances the cursor.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"],
                     "properties": {"id": {"type": "string", "pattern": ID_RE.pattern}}}},
    {"name": "relay_who",
     "description": "List agents with a live presence key (advisory only).",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}}},
]


def handle(relay, msg):
    """Return a JSON-RPC response dict, or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        if isinstance(msg, dict) and "id" in msg and "method" not in msg:
            return None  # a response from the client; ignore
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    method, params, notify = msg["method"], msg.get("params") or {}, "id" not in msg
    if notify:
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": msg["id"], "result": result}
    err = lambda code, text: {"jsonrpc": "2.0", "id": msg["id"],
                              "error": {"code": code, "message": text}}
    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        return ok({"protocolVersion": version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                   "capabilities": {"tools": {}},
                   "serverInfo": {"name": "agent-relay", "version": "0.1.0"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method != "tools/call":
        return err(-32601, f"Method not found: {method}")
    name = params.get("name") if isinstance(params, dict) else None
    if name not in {t["name"] for t in TOOLS}:
        return err(-32602, f"Unknown tool: {name}")
    args = params.get("arguments") or {}
    try:
        if not isinstance(args, dict):
            raise ToolError("arguments must be an object")
        result, is_error = json.dumps(getattr(relay, name)(args)), False
    except (ToolError, RedisError) as e:
        result, is_error = str(e).replace("\n", " "), True
        log(f"{name}: {result}")
    return ok({"content": [{"type": "text", "text": result}], "isError": is_error})


def main():
    agent = os.environ.get("AGENT_ID", "")
    if not AGENT_RE.match(agent):
        log("set AGENT_ID to this coordinator's ID ([A-Za-z0-9._-]+)")
        sys.exit(2)
    repo = (os.environ.get("RELAY_REPO") or repo_from_git()).lower()
    if not REPO_RE.match(repo):
        log("set RELAY_REPO to the GitHub owner/name slug (could not derive it from origin)")
        sys.exit(2)
    db = os.environ.get("RELAY_REDIS_DB", "5")
    if not db.isdigit():
        log("RELAY_REDIS_DB must be numeric")
        sys.exit(2)
    try:
        port = int(os.environ.get("RELAY_REDIS_PORT", "6379"))
    except ValueError:
        log("RELAY_REDIS_PORT must be numeric")
        sys.exit(2)
    redis = Redis(os.environ.get("RELAY_REDIS_HOST", "127.0.0.1"), port,
                  os.environ.get("RELAY_REDIS_SOCKET"), int(db))
    relay = Relay(agent, repo, redis)
    log(f"started for {agent} on {repo} (db {db})")
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            reply = handle(relay, msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    redis.close()


if __name__ == "__main__":
    main()
