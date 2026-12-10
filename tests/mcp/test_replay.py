"""Replay tests for the Agent Relay MCP server (docs/mcp-spec.md).

Each test starts one or two real server processes over stdio and plays the
part of other agents by writing to Redis directly with redis-cli. Everything
runs in Redis DB 15 under a unique RELAY_REPO namespace per test, and every
key created is deleted afterwards.

Run from the repository root:
    python3 -m unittest discover -s tests/mcp -v
"""

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / ".agent-relay" / "mcp" / "relay_mcp.py"
DB = "15"
RPC_TIMEOUT = 15.0


def redis(*args):
    """Run redis-cli against the test DB and return stripped stdout."""
    out = subprocess.run(
        ["redis-cli", "-n", DB, *args],
        check=True, capture_output=True, text=True, timeout=10,
    )
    return out.stdout.strip()


def redis_available():
    if not shutil.which("redis-cli"):
        return False
    try:
        return redis("PING") == "PONG"
    except Exception:
        return False


def sid(stream_id):
    """Stream ID as a comparable tuple."""
    ms, seq = stream_id.split("-")
    return int(ms), int(seq)


class Namespace:
    """One RELAY_REPO namespace in DB 15, with helpers to act as other agents."""

    def __init__(self):
        self.repo = "test-org/w2-" + uuid.uuid4().hex[:12]
        self.prefix = "agent-relay:v1:" + self.repo
        self.stream = self.prefix + ":messages"

    def xadd(self, sender, to, body, type_="STATUS", issue="0", **extra):
        fields = ["from", sender, "to", to, "issue", str(issue),
                  "type", type_, "body", body]
        for key, value in extra.items():
            fields += [key, str(value)]
        return redis("XADD", self.stream, "*", *fields)

    def cursor(self, agent):
        value = redis("GET", f"{self.prefix}:cursor:{agent}")
        return value or None

    def entries(self):
        """All stream entries as (id, {field: value})."""
        raw = subprocess.run(
            ["redis-cli", "-n", DB, "--json", "XRANGE", self.stream, "-", "+"],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout
        result = []
        for entry_id, flat in json.loads(raw or "[]"):
            result.append((entry_id, dict(zip(flat[::2], flat[1::2]))))
        return result

    def cleanup(self):
        cursor = "0"
        while True:
            reply = redis("SCAN", cursor, "MATCH", self.prefix + ":*",
                          "COUNT", "1000").splitlines()
            cursor, keys = reply[0], [k for k in reply[1:] if k]
            if keys:
                redis("DEL", *keys)
            if cursor == "0":
                break


class Server:
    """A relay_mcp.py subprocess spoken to over newline-delimited JSON-RPC."""

    def __init__(self, agent_id, repo):
        env = dict(os.environ)
        env.update(AGENT_ID=agent_id, RELAY_REPO=repo, RELAY_REDIS_DB=DB)
        self.agent_id = agent_id
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)], cwd=str(ROOT), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.next_id = 0
        init = self.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "relay-replay-tests", "version": "0"},
        })
        assert "result" in init, init
        self.notify("notifications/initialized")

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=RPC_TIMEOUT):
        self.next_id += 1
        req_id = self.next_id
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no reply to {method} within {timeout}s")
            line = self.lines.get(timeout=left)
            if line is None:
                raise RuntimeError(f"server exited during {method}")
            reply = json.loads(line)
            if reply.get("id") == req_id:
                return reply

    def call(self, tool, args=None):
        """Call a tool; return (parsed JSON payload or raw text, isError)."""
        reply = self.request("tools/call",
                             {"name": tool, "arguments": args or {}})
        assert "result" in reply, reply
        result = reply["result"]
        text = result["content"][0]["text"]
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        return payload, bool(result.get("isError"))

    def ok(self, tool, args=None):
        payload, is_error = self.call(tool, args)
        assert not is_error, f"{tool} failed: {payload}"
        return payload

    def inbox(self, **args):
        return self.ok("relay_inbox", args)

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=10)
        for stream in (self.proc.stdin, self.proc.stdout):
            try:
                stream.close()
            except Exception:
                pass

    def stop(self):
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=5)
            except Exception:
                pass
        self.kill()


@unittest.skipUnless(SERVER.is_file(), f"server not found: {SERVER}")
@unittest.skipUnless(redis_available(), "redis-cli / Redis DB 15 not available")
class ReplayIncidents(unittest.TestCase):

    def setUp(self):
        self.ns = Namespace()
        self.addCleanup(self.ns.cleanup)
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.stop()

    def start(self, agent_id, ns=None):
        server = Server(agent_id, (ns or self.ns).repo)
        self.servers.append(server)
        return server

    def ids(self, inbox_result):
        return [m["id"] for m in inbox_result["messages"]]

    # 1. Cursor set to own XADD ID must be rejected.
    def test_1_ack_own_sent_id_rejected(self):
        a = self.start("agent-a")
        incoming = self.ns.xadd("agent-b", "agent-a", "hello")
        self.assertEqual(self.ids(a.inbox()), [incoming])
        self.assertEqual(a.ok("relay_ack", {"id": incoming})["cursor"], incoming)
        before = self.ns.cursor("agent-a")

        own = a.ok("relay_send", {"to": "agent-b", "type": "STATUS",
                                  "issue": 0, "body": "my own message"})["id"]
        payload, is_error = a.call("relay_ack", {"id": own})
        self.assertTrue(is_error, f"ack of own ID accepted: {payload}")
        self.assertEqual(self.ns.cursor("agent-a"), before)

        # Own message is never delivered back. Reading it may skip the cursor
        # past it (spec rule 3), but acking it is still rejected and the ack
        # itself changes nothing.
        self.assertEqual(a.inbox()["messages"], [])
        before = self.ns.cursor("agent-a")
        _, is_error = a.call("relay_ack", {"id": own})
        self.assertTrue(is_error)
        self.assertEqual(self.ns.cursor("agent-a"), before)

    # 2. Empty BLOCK timeout must return no messages, not crash.
    def test_2_empty_block_timeout(self):
        a = self.start("agent-a")
        self.ns.xadd("agent-b", "agent-c", "not for a")
        started = time.monotonic()
        result = a.inbox(wait_seconds=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["pending"], 0)
        # Still alive and still working after the empty wait.
        result = a.inbox(wait_seconds=1)
        self.assertEqual(result["messages"], [])
        self.assertIn("result", a.request("ping"))
        later = self.ns.xadd("agent-b", "agent-a", "now something")
        self.assertEqual(self.ids(a.inbox(wait_seconds=1)), [later])

    # 3. A message arriving while one is pending is not skipped.
    def test_3_second_message_while_first_pending(self):
        a = self.start("agent-a")
        m1 = self.ns.xadd("agent-b", "agent-a", "first", type_="QUESTION")
        result = a.inbox()
        self.assertEqual(self.ids(result), [m1])
        self.assertEqual(result["pending"], 1)

        m2 = self.ns.xadd("agent-b", "agent-a", "second", type_="QUESTION")
        # Pending messages come back first; nothing is lost or reordered.
        self.assertEqual(self.ids(a.inbox()), [m1])

        _, is_error = a.call("relay_ack", {"id": m2})
        self.assertTrue(is_error, "out-of-order ack accepted")
        self.assertIsNone(self.ns.cursor("agent-a"))

        self.assertEqual(a.ok("relay_ack", {"id": m1})["cursor"], m1)
        self.assertEqual(self.ns.cursor("agent-a"), m1)

        self.assertEqual(self.ids(a.inbox()), [m2])
        self.assertEqual(a.ok("relay_ack", {"id": m2})["cursor"], m2)
        self.assertEqual(self.ns.cursor("agent-a"), m2)
        self.assertEqual(a.inbox()["messages"], [])

    # 4. Server restart before ack: delivered again, not lost.
    def test_4_restart_before_ack_redelivers(self):
        a = self.start("agent-a")
        m1 = self.ns.xadd("agent-b", "agent-a", "handle me")
        self.assertEqual(self.ids(a.inbox()), [m1])
        a.kill()
        self.assertIsNone(self.ns.cursor("agent-a"))

        a2 = self.start("agent-a")
        self.assertEqual(self.ids(a2.inbox()), [m1])
        self.assertEqual(a2.ok("relay_ack", {"id": m1})["cursor"], m1)
        a2.kill()

        # After an acked restart, the message is not delivered a third time.
        a3 = self.start("agent-a")
        self.assertEqual(a3.inbox()["messages"], [])

    # 5. Other agents' traffic interleaved with addressed entries.
    def test_5_interleaved_traffic(self):
        a = self.start("agent-a")
        o1 = self.ns.xadd("agent-b", "agent-c", "before")
        a1 = self.ns.xadd("agent-b", "agent-a", "first for a")
        o2 = self.ns.xadd("agent-c", "agent-b", "between")
        a2 = self.ns.xadd("agent-c", "all", "broadcast")
        o3 = self.ns.xadd("agent-a", "all", "sent by a itself")
        o4 = self.ns.xadd("agent-b", "agent-c", "after")

        result = a.inbox(max=10)
        self.assertEqual(self.ids(result), [a1, a2])
        self.assertEqual(result["pending"], 2)
        bodies = [m["body"] for m in result["messages"]]
        self.assertEqual(bodies, ["first for a", "broadcast"])

        def assert_not_past(pending_id):
            cursor = self.ns.cursor("agent-a")
            self.assertTrue(cursor is None or sid(cursor) < sid(pending_id),
                            f"cursor {cursor} passed pending {pending_id}")

        assert_not_past(a1)
        self.assertEqual(a.ok("relay_ack", {"id": a1})["cursor"], a1)
        self.assertEqual(self.ns.cursor("agent-a"), a1)
        assert_not_past(a2)

        # All acked: the cursor jumps to the read position.
        self.assertEqual(a.ok("relay_ack", {"id": a2})["cursor"], o4)
        self.assertEqual(self.ns.cursor("agent-a"), o4)

        # A read of only foreign entries with nothing pending skips them.
        o5 = self.ns.xadd("agent-b", "agent-c", "later")
        self.assertEqual(a.inbox()["messages"], [])
        self.assertEqual(self.ns.cursor("agent-a"), o5)
        del o1, o2, o3  # referenced for readability only

    # 6. Another repository's stream is never seen.
    def test_6_other_repository_never_seen(self):
        other = Namespace()
        self.addCleanup(other.cleanup)
        other.xadd("agent-b", "agent-a", "wrong repository")
        other.xadd("agent-b", "all", "wrong repository broadcast")

        a = self.start("agent-a")
        self.assertEqual(a.inbox(wait_seconds=1)["messages"], [])
        mine = self.ns.xadd("agent-b", "agent-a", "right repository")
        result = a.inbox()
        self.assertEqual(self.ids(result), [mine])
        self.assertEqual(result["messages"][0]["body"], "right repository")
        a.ok("relay_ack", {"id": mine})
        self.assertIsNone(other.cursor("agent-a"))
        self.assertEqual(len(other.entries()), 2)

    # 7. Ack reply lost, agent retries the same ack: idempotent.
    def test_7_ack_retry_is_idempotent(self):
        a = self.start("agent-a")
        m1 = self.ns.xadd("agent-b", "agent-a", "first")
        m2 = self.ns.xadd("agent-b", "agent-a", "second")
        self.assertEqual(self.ids(a.inbox()), [m1, m2])

        self.assertEqual(a.ok("relay_ack", {"id": m1})["cursor"], m1)
        # The reply above is "lost"; the agent sends the same ack again.
        retry = a.ok("relay_ack", {"id": m1})
        self.assertTrue(retry.get("already_acked"), retry)
        self.assertEqual(retry["cursor"], m1)
        self.assertEqual(self.ns.cursor("agent-a"), m1)

        # Nothing lost: m2 is still pending and acks normally.
        result = a.inbox()
        self.assertEqual(self.ids(result), [m2])
        self.assertEqual(result["pending"], 1)
        self.assertEqual(a.ok("relay_ack", {"id": m2})["cursor"], m2)
        retry = a.ok("relay_ack", {"id": m1})
        self.assertTrue(retry.get("already_acked"), retry)
        self.assertEqual(retry["cursor"], m2)
        self.assertEqual(self.ns.cursor("agent-a"), m2)
        self.assertEqual(a.inbox()["messages"], [])

    # Two servers, two agents: question and answer with in_reply_to.
    def test_8_two_agents_question_and_answer(self):
        a = self.start("agent-a")
        b = self.start("agent-b")

        q = a.ok("relay_send", {"to": "agent-b", "type": "QUESTION",
                                "issue": 7, "body": "Which port?",
                                "blocking": True,
                                "reply_by": "2030-01-01T00:00:00Z"})["id"]
        got = b.inbox(wait_seconds=1)["messages"]
        self.assertEqual([m["id"] for m in got], [q])
        self.assertEqual(got[0]["from"], "agent-a")
        self.assertEqual(got[0]["to"], "agent-b")
        self.assertEqual(got[0]["type"], "QUESTION")
        self.assertEqual(got[0]["body"], "Which port?")
        b.ok("relay_ack", {"id": q})

        ans = b.ok("relay_send", {"to": "agent-a", "type": "ANSWER",
                                  "issue": 7, "body": "6379",
                                  "in_reply_to": q})["id"]
        got = a.inbox(wait_seconds=1)["messages"]
        self.assertEqual([m["id"] for m in got], [ans])
        self.assertEqual(got[0]["from"], "agent-b")
        self.assertEqual(got[0]["in_reply_to"], q)
        a.ok("relay_ack", {"id": ans})

        stored = dict(self.ns.entries())
        self.assertEqual(stored[q]["from"], "agent-a")
        self.assertEqual(stored[ans]["from"], "agent-b")
        self.assertEqual(stored[ans]["in_reply_to"], q)

        # A caller cannot choose "from": it is rejected or ignored.
        payload, is_error = a.call("relay_send", {
            "to": "agent-b", "type": "STATUS", "issue": 0, "body": "forged",
            "from": "agent-z"})
        if not is_error:
            self.assertEqual(dict(self.ns.entries())[payload["id"]]["from"],
                             "agent-a")
        self.assertNotIn("agent-z",
                         [f["from"] for _, f in self.ns.entries()])


if __name__ == "__main__":
    unittest.main()
