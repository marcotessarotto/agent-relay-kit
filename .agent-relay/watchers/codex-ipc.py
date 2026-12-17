import json
import os
import pathlib
import subprocess
import sys
import time
from datetime import datetime, timezone

agent = os.environ["AGENT_ID"]
stream = os.environ["RELAY_STREAM"]
prefix = os.environ["RELAY_PREFIX"]
cursor_key = f"{prefix}:cursor:{agent}"
outage_file = pathlib.Path(os.environ["RELAY_WATCH_STATE_DIR"]) / "redis-unavailable"

def redis(*args, json_output=False, timeout=5):
    mode = "--json" if json_output else "--raw"
    result = subprocess.run(
        ["redis-cli", "-n", os.environ["RELAY_REDIS_DB"], mode, "-e", *args],
        check=True, capture_output=True, text=True, timeout=timeout,
    ).stdout.strip()
    return json.loads(result) if json_output else result

def fields(pairs):
    return dict(zip(pairs[::2], pairs[1::2]))

def read_messages(block_ms):
    """Return True if something was printed."""
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    redis("SET", f"{prefix}:presence:{agent}", stamp, "EX", "120")
    recovered = outage_file.exists()
    if recovered:
        print("Redis is available again. Read any pending fallback messages.", flush=True)
        outage_file.unlink()
        block_ms = 0
    cursor = redis("GET", cursor_key)
    if not cursor:
        cursor = "0-0"

    batches = 0
    while True:
        if block_ms:
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                return recovered
            read_options = ["BLOCK", str(max(1, remaining_ms))]
        else:
            read_options = []
        response = redis(
            "XREAD", "COUNT", "100", *read_options, "STREAMS", stream, cursor,
            json_output=True, timeout=block_ms / 1000 + 5,
        )
        if not response:
            return recovered
        batch_start = cursor
        for entry_id, pairs in response[stream]:
            message = fields(pairs)
            sender = message.get("from")
            to = message.get("to")
            if sender != agent and to in {agent, "all"}:
                # Keep the cursor behind this event until the coordinator handles it.
                if cursor != batch_start:
                    redis("SET", cursor_key, cursor)
                print(json.dumps({**message, "id": entry_id}), flush=True)
                return True
            cursor = entry_id
        if cursor != batch_start:
            redis("SET", cursor_key, cursor)
        batches += 1
        if not block_ms and batches >= 10:
            print(json.dumps({"redis_backlog": True, "last_skipped": cursor}), flush=True)
            return True

block_ms = int(sys.argv[1])
deadline = time.monotonic() + block_ms / 1000
try:
    printed = read_messages(block_ms)
except (OSError, subprocess.SubprocessError, ValueError) as error:
    # Report an outage once. Later runs wait here, so the GitHub checks keep their schedule.
    printed = not outage_file.exists()
    if printed:
        detail = (getattr(error, "stderr", None) or str(error)).strip()
        print(f"Redis unavailable, use the fallback inbox: {detail}", flush=True)
        outage_file.touch()
    else:
        time.sleep(max(0, deadline - time.monotonic()))
sys.exit(10 if printed else 0)
