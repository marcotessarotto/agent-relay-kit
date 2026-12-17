#!/usr/bin/env python3
"""Export the shared Redis IPC stream to daily Markdown transcripts."""

import argparse
import json
import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

STREAM = os.environ["RELAY_ARCHIVE_STREAM"]
DB = os.environ.get("RELAY_REDIS_DB", "5")
ARCHIVE = Path(os.environ["RELAY_ARCHIVE_TARGET"])
LAST_ENTRY = re.compile(r"\n<!-- redis: (\d+-\d+) -->\n\Z")
DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.md")


def redis(*args):
    result = subprocess.run(
        ["redis-cli", "-n", DB, "--json", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return json.loads(result.stdout)


def stream_order(entry_id):
    return tuple(map(int, entry_id.split("-")))


def read_cursor():
    days = sorted(path for path in ARCHIVE.glob("*.md") if DAY_FILE.fullmatch(path.name))
    if not days:
        return "0-0"
    last_entry = LAST_ENTRY.search(days[-1].read_text(encoding="utf-8"))
    if not last_entry:
        raise ValueError(f"No Redis entry marker in {days[-1]}")
    return last_entry[1]


def code_span(value):
    delimiter = "`" * (1 + max(map(len, re.findall(r"`+", value)), default=0))
    value = value.replace("\n", " ").replace("\r", " ")
    return f"{delimiter} {value} {delimiter}"


def format_entry(entry_id, fields):
    milliseconds, _ = stream_order(entry_id)
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=milliseconds)
    sender = code_span(fields.get("from", "(missing)"))
    recipient = code_span(fields.get("to", "(missing)"))
    issue = code_span(fields.get("issue", "(missing)"))
    message_type = code_span(fields.get("type", "(missing)"))
    body = fields.get("body", "").replace("\r\n", "\n").replace("\r", "\n")
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", body)), default=0))
    header = f"### {moment:%H:%M:%S}.{milliseconds % 1000:03d} UTC · {sender} → {recipient}"
    details = f"Issue {issue} · {message_type} · ID {code_span(entry_id)}"
    for field in ("in_reply_to", "blocking", "reply_by"):
        if field in fields:
            details += f" · {field} {code_span(fields[field])}"
    extra = {key: value for key, value in fields.items() if key not in
             {"from", "to", "issue", "type", "body", "in_reply_to", "blocking", "reply_by"}}
    if extra:
        details += " · extra " + code_span(json.dumps(extra, ensure_ascii=False, sort_keys=True))
    return moment.date().isoformat(), (
        f"{header}\n\n{details}\n\n{fence}\n{body}\n{fence}\n"
        f"<!-- redis: {entry_id} -->\n"
    )


def append_day(day, entries):
    path = ARCHIVE / f"{day}.md"
    original = path.read_text(encoding="utf-8") if path.exists() else f"# Redis IPC chat · {day} UTC\n"
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=ARCHIVE, delete=False) as file:
        temporary = Path(file.name)
        file.write(original.rstrip("\n") + "\n\n" + "\n".join(entries))
    temporary.replace(path)


def export():
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    cursor = read_cursor()
    total = 0
    newest = redis("XREVRANGE", STREAM, "+", "-", "COUNT", "1")
    if not newest:
        return total, cursor
    end = newest[0][0]
    while stream_order(cursor) < stream_order(end):
        entries = redis("XRANGE", STREAM, f"({cursor}", end, "COUNT", "200")
        if not entries:
            raise ValueError(f"Redis stream changed before export reached {end}")
        days = defaultdict(list)
        for entry_id, pairs in entries:
            if stream_order(entry_id) <= stream_order(cursor) or len(pairs) % 2:
                raise ValueError(f"Unexpected Redis entry {entry_id}")
            fields = dict(zip(pairs[::2], pairs[1::2]))
            day, entry = format_entry(entry_id, fields)
            days[day].append(entry)
            cursor = entry_id
        for day, messages in days.items():
            append_day(day, messages)
        total += len(entries)
    return total, cursor


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    count, last_id = export()
    print(f"Exported {count} messages through {last_id}.")
