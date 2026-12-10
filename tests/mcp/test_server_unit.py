"""Unit tests for .agent-relay/mcp/relay_mcp.py.

Run from the repository root:  python3 -m unittest discover -s tests/mcp -v

Uses Redis DB 15 only, with a fresh `test-org/w1-<random>` namespace per test,
and deletes every key under that namespace afterwards. Needs `redis-cli` and a
local Redis; tests are skipped otherwise.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
import uuid

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SERVER = os.path.join(ROOT, ".agent-relay", "mcp", "relay_mcp.py")
DB = "15"


def rcli(*args):
    out = subprocess.run(["redis-cli", "-n", DB, "--raw", *args],
                         capture_output=True, text=True, timeout=10)
    return out.stdout.rstrip("\n")


def redis_ok():
    try:
        return shutil.which("redis-cli") and rcli("PING") == "PONG"
    except Exception:
        return False


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """An MCP server subprocess spoken to over newline-delimited JSON-RPC."""

    def __init__(self, agent, repo, **env):
        e = dict(os.environ, AGENT_ID=agent, RELAY_REPO=repo, RELAY_REDIS_DB=DB)
        e.pop("RELAY_REDIS_SOCKET", None)
        e.update(env)
        self.p = subprocess.Popen([sys.executable, SERVER], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, env=e, cwd=ROOT)
        self.next_id = 0

    def send(self, obj):
        self.p.stdin.write(json.dumps(obj) + "\n")
        self.p.stdin.flush()

    def recv(self):
        line = self.p.stdout.readline()
        if not line:
            raise AssertionError("server closed stdout: " + self.p.stderr.read())
        return json.loads(line)

    def request(self, method, params=None):
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        reply = self.recv()
        assert reply["id"] == self.next_id, reply
        return reply

    def tool(self, name, **args):
        result = self.request("tools/call", {"name": name, "arguments": args})["result"]
        text = result["content"][0]["text"]
        return (text if result["isError"] else json.loads(text)), result["isError"]

    def ok(self, name, **args):
        value, err = self.tool(name, **args)
        assert not err, f"{name} failed: {value}"
        return value

    def close(self):
        if self.p.poll() is None:
            self.p.stdin.close()
            try:
                self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self.p.stdout.close()
        self.p.stderr.close()


@unittest.skipUnless(redis_ok(), "local Redis with redis-cli is required")
class RelayServerTest(unittest.TestCase):
    def setUp(self):
        self.repo = f"test-org/w1-{uuid.uuid4().hex[:12]}"
        self.prefix = f"agent-relay:v1:{self.repo}"
        self.stream = f"{self.prefix}:messages"
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()
        keys = rcli("--scan", "--pattern", self.prefix + ":*").split()
        if keys:
            rcli("DEL", *keys)

    def start(self, agent="alice", **env):
        s = Server(agent, self.repo, **env)
        self.servers.append(s)
        return s

    def xadd(self, frm, to, body="hi", mtype="STATUS"):
        return rcli("XADD", self.stream, "*", "from", frm, "to", to,
                    "issue", "0", "type", mtype, "body", body)

    def cursor(self, agent="alice"):
        return rcli("GET", f"{self.prefix}:cursor:{agent}")

    def xlen(self):
        return int(rcli("XLEN", self.stream))

    # --- JSON-RPC framing ------------------------------------------------
    def test_initialize_version_negotiation(self):
        s = self.start()
        for asked, expected in (("2025-03-26", "2025-03-26"), ("2024-11-05", "2024-11-05"),
                                ("2025-06-18", "2025-06-18"), ("1999-01-01", "2025-06-18")):
            r = s.request("initialize", {"protocolVersion": asked, "capabilities": {},
                                         "clientInfo": {"name": "t", "version": "0"}})["result"]
            self.assertEqual(r["protocolVersion"], expected)
            self.assertEqual(r["capabilities"], {"tools": {}})
            self.assertEqual(r["serverInfo"], {"name": "agent-relay", "version": "0.1.0"})

    def test_tools_list(self):
        s = self.start()
        tools = {t["name"]: t for t in s.request("tools/list")["result"]["tools"]}
        self.assertEqual(set(tools), {"relay_send", "relay_inbox", "relay_ack", "relay_who"})
        for t in tools.values():
            self.assertEqual(t["inputSchema"]["type"], "object")
        send = tools["relay_send"]["inputSchema"]
        self.assertNotIn("from", send["properties"])
        self.assertEqual(set(send["required"]), {"to", "type", "body", "issue"})

    def test_notification_gets_no_reply_and_unknown_method(self):
        s = self.start()
        s.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        s.send({"jsonrpc": "2.0", "method": "no/such/notification"})
        self.assertEqual(s.request("ping")["result"], {})  # first reply is the ping's
        r = s.request("no/such/method")
        self.assertEqual(r["error"]["code"], -32601)

    def test_stdout_is_protocol_only(self):
        s = self.start()
        s.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        s.ok("relay_send", to="bob", type="STATUS", body="x", issue=0)
        s.p.stdin.close()
        s.p.wait(timeout=5)
        self.assertEqual(s.p.stdout.read(), "")

    # --- relay_send --------------------------------------------------------
    def test_send_validation(self):
        s = self.start()
        good = {"to": "bob", "type": "QUESTION", "body": "hello", "issue": 3}
        bad = [
            {"to": "bob smith"}, {"to": ""}, {"to": 5}, {"to": "alice"},
            {"type": "CHAT"}, {"type": "question"}, {"type": None},
            {"body": ""}, {"body": "x" * 8001}, {"body": 7},
            {"issue": -1}, {"issue": "3"}, {"issue": True}, {"issue": None},
            {"reply_by": "2026-12-10 09:00:00"}, {"reply_by": "2026-12-10T09:00:00+00:00"},
            {"reply_by": "2026-13-40T09:00:00Z"},
            {"in_reply_to": "abc"}, {"in_reply_to": "12-"}, {"in_reply_to": "20261210T0915Z-x"},
            {"blocking": "yes"},
            {"from": "mallory"}, {"extra": 1},
        ]
        for change in bad:
            with self.subTest(change=change):
                value, err = s.tool("relay_send", **dict(good, **change))
                self.assertTrue(err, value)
                self.assertNotIn("\n", value)
        for missing in ("to", "type", "body", "issue"):
            args = dict(good)
            del args[missing]
            self.assertTrue(s.tool("relay_send", **args)[1], missing)
        self.assertEqual(self.xlen(), 0)
        self.assertEqual(rcli("EXISTS", f"{self.prefix}:presence:alice"), "0")

    def test_send_stores_string_fields_with_server_from(self):
        s = self.start()
        sid = s.ok("relay_send", to="all", type="REVIEW_REQUEST", body="b" * 8000, issue=12,
                   in_reply_to="1700000000000-0", blocking=True,
                   reply_by="2026-12-10T09:15:00Z")["id"]
        s.ok("relay_send", to="bob", type="ANSWER", body="y", issue=0,
             in_reply_to="20261210T091500Z-codex-7c41")
        entries = json.loads(subprocess.run(
            ["redis-cli", "-n", DB, "--json", "XRANGE", self.stream, "-", "+"],
            capture_output=True, text=True).stdout)
        self.assertEqual(entries[0][0], sid)
        f = dict(zip(entries[0][1][0::2], entries[0][1][1::2]))
        self.assertEqual(f, {"from": "alice", "to": "all", "type": "REVIEW_REQUEST",
                             "issue": "12", "body": "b" * 8000,
                             "in_reply_to": "1700000000000-0", "blocking": "true",
                             "reply_by": "2026-12-10T09:15:00Z"})

    # --- relay_inbox / relay_ack -------------------------------------------
    def test_inbox_filters_by_recipient_and_sender(self):
        alice = self.start("alice")
        bob = self.start("bob")
        m1 = bob.ok("relay_send", to="alice", type="QUESTION", body="q", issue=1)["id"]
        self.xadd("bob", "carol")
        alice.ok("relay_send", to="all", type="STATUS", body="mine", issue=0)
        m2 = self.xadd("carol", "all")
        rcli("XADD", "agent-relay:v1:test-org/other:messages", "*", "from", "bob",
             "to", "alice", "issue", "0", "type", "STATUS", "body", "x")
        try:
            got = alice.ok("relay_inbox")
        finally:
            rcli("DEL", "agent-relay:v1:test-org/other:messages")
        self.assertEqual([m["id"] for m in got["messages"]], [m1, m2])
        self.assertEqual(got["pending"], 2)
        self.assertEqual(got["messages"][0]["from"], "bob")
        self.assertEqual(got["messages"][0]["issue"], "1")

    def test_pending_redelivered_until_acked_and_ack_rules(self):
        s = self.start()
        own = s.ok("relay_send", to="bob", type="STATUS", body="own", issue=0)["id"]
        m1 = self.xadd("bob", "alice", "one")
        m2 = self.xadd("bob", "all", "two")
        tail = self.xadd("bob", "carol", "other")
        first = s.ok("relay_inbox", max=10)
        self.assertEqual([m["id"] for m in first["messages"]], [m1, m2])
        m3 = self.xadd("bob", "alice", "three")
        again = s.ok("relay_inbox", max=10)  # pending: returned again, Redis not read
        self.assertEqual([m["id"] for m in again["messages"]], [m1, m2])
        self.assertEqual([m["id"] for m in s.ok("relay_inbox", max=1)["messages"]], [m1])
        self.assertEqual(self.cursor(), "")

        for bad in (m2, m3, own, "1-0", "99999999999999-0", "nonsense"):
            with self.subTest(bad=bad):
                value, err = s.tool("relay_ack", id=bad)
                self.assertTrue(err, value)
                self.assertEqual(self.cursor(), "")
        self.assertEqual(s.ok("relay_inbox")["pending"], 2)

        self.assertEqual(s.ok("relay_ack", id=m1), {"cursor": m1})
        self.assertEqual(self.cursor(), m1)
        # older ID not acked by this process is still an error
        self.assertTrue(s.tool("relay_ack", id=own)[1])
        # last pending ack: cursor jumps to the read position (past skipped `tail`)
        self.assertEqual(s.ok("relay_ack", id=m2), {"cursor": tail})
        self.assertEqual(self.cursor(), tail)
        got = s.ok("relay_inbox")
        self.assertEqual([m["id"] for m in got["messages"]], [m3])

    def test_idempotent_ack_retry(self):
        s = self.start()
        m1 = self.xadd("bob", "alice", "one")
        m2 = self.xadd("bob", "alice", "two")
        s.ok("relay_inbox")
        self.assertEqual(s.ok("relay_ack", id=m1), {"cursor": m1})
        self.assertEqual(s.ok("relay_ack", id=m1), {"cursor": m1, "already_acked": True})
        self.assertEqual(self.cursor(), m1)
        self.assertEqual(s.ok("relay_inbox")["pending"], 1)
        s.ok("relay_ack", id=m2)
        self.assertEqual(s.ok("relay_ack", id=m1), {"cursor": m2, "already_acked": True})
        self.assertEqual(self.cursor(), m2)

    def test_skip_only_batch_advances_cursor_but_not_past_pending(self):
        s = self.start()
        o1 = self.xadd("bob", "carol")
        o2 = self.xadd("carol", "bob")
        self.assertEqual(s.ok("relay_inbox", max=5), {"messages": [], "pending": 0})
        self.assertEqual(self.cursor(), o2)
        mine = self.xadd("bob", "alice")
        self.xadd("bob", "carol")
        got = s.ok("relay_inbox", max=5)
        self.assertEqual([m["id"] for m in got["messages"]], [mine])
        self.assertEqual(self.cursor(), o2)  # never past the pending entry
        self.assertNotEqual(o1, o2)

    def test_restart_redelivers_from_saved_cursor(self):
        s = self.start()
        m1 = self.xadd("bob", "alice", "one")
        m2 = self.xadd("bob", "alice", "two")
        s.ok("relay_inbox")
        s.ok("relay_ack", id=m1)
        s.close()
        s2 = self.start()
        self.assertEqual([m["id"] for m in s2.ok("relay_inbox")["messages"]], [m2])

    def test_wait_timeout_returns_no_messages(self):
        s = self.start()
        t0 = time.monotonic()
        self.assertEqual(s.ok("relay_inbox", wait_seconds=1), {"messages": [], "pending": 0})
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)
        for bad in ({"wait_seconds": 56}, {"wait_seconds": -1}, {"max": 0}, {"max": 51},
                    {"max": "5"}):
            self.assertTrue(s.tool("relay_inbox", **bad)[1], bad)

    # --- presence ------------------------------------------------------------
    def test_presence_refreshed_with_ttl_and_who(self):
        s = self.start()
        key = f"{self.prefix}:presence:alice"
        s.ok("relay_inbox")
        ttl = int(rcli("TTL", key))
        self.assertTrue(0 < ttl <= 120, ttl)
        rcli("EXPIRE", key, "10")
        s.ok("relay_who")
        self.assertGreater(int(rcli("TTL", key)), 100)
        rcli("SET", f"{self.prefix}:presence:bob", "2026-12-10T09:00:00Z", "EX", "60")
        rcli("SET", "agent-relay:v1:test-org/elsewhere:presence:eve", "x", "EX", "60")
        try:
            who = s.ok("relay_who")
        finally:
            rcli("DEL", "agent-relay:v1:test-org/elsewhere:presence:eve")
        self.assertEqual([p["agent"] for p in who["present"]], ["alice", "bob"])
        self.assertEqual(who["present"][1]["since"], "2026-12-10T09:00:00Z")

    # --- failures --------------------------------------------------------------
    def test_redis_down_is_tool_error_and_server_stays_up(self):
        s = self.start(RELAY_REDIS_PORT=str(free_port()))
        for name, args in (("relay_inbox", {}), ("relay_who", {}),
                           ("relay_send", {"to": "bob", "type": "STATUS", "body": "x", "issue": 0})):
            value, err = s.tool(name, **args)
            self.assertTrue(err)
            self.assertIn("Redis", value)
            self.assertNotIn("MAY have been stored", value)  # never reached Redis
        self.assertEqual(s.request("ping")["result"], {})

    def test_missing_agent_id_exits(self):
        env = dict(os.environ, RELAY_REPO=self.repo, RELAY_REDIS_DB=DB)
        env.pop("AGENT_ID", None)
        r = subprocess.run([sys.executable, SERVER], input="", capture_output=True,
                           text=True, env=env, timeout=10)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("AGENT_ID", r.stderr)
        self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
