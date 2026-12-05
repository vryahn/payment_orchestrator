"""Publish SQLite outbox events to a local JSONL file on a POSIX filesystem."""
import fcntl
import json
import os
import sqlite3
import sys
import time

import ledger

SINK_PATH = os.environ.get(
    "LEDGER_SINK", os.path.join(os.path.dirname(os.path.abspath(__file__)), "outbox_sink.jsonl"))
POLL_SECONDS = float(os.environ.get("LEDGER_POLL_SECONDS", "5"))


def jsonl_sink(path):
    """Serialize publishers and deduplicate by durable event ID across restarts."""
    seen = set()
    position = 0
    identity = None

    def publish(event):
        nonlocal position, identity
        with open(path, "a+b") as sink:
            fcntl.flock(sink, fcntl.LOCK_EX)
            stat = os.fstat(sink.fileno())
            current = (stat.st_dev, stat.st_ino)
            if current != identity or stat.st_size < position:
                seen.clear()
                position = 0
                identity = current
            sink.seek(position)
            # Other processes can append between calls. Inspect only the new tail.
            for line in sink:
                if not line.endswith(b"\n"):
                    # A torn final append has no committed marker. SQLite still owns
                    # its pending event. Keep complete legacy rows without a newline.
                    try:
                        previous = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        sink.truncate(position)
                        sink.seek(position)
                        break
                    sink.write(b"\n")
                    sink.flush()
                else:
                    previous = json.loads(line)
                seen.add(previous["id"])
                position = sink.tell()
            if event["id"] not in seen:
                sink.write((json.dumps(event) + "\n").encode())
                sink.flush()
            # A restart can also observe a complete line left before its writer synced.
            os.fsync(sink.fileno())
            seen.add(event["id"])
            position = sink.tell()

    return publish


def main():
    publish = jsonl_sink(SINK_PATH)
    delay = POLL_SECONDS
    while True:
        try:
            n = ledger.drain(publish)
            stats = ledger.pending_stats()
            if n or stats["pending"]:
                print(json.dumps({"published": n, **stats}), file=sys.stderr, flush=True)
            delay = POLL_SECONDS
        except (OSError, sqlite3.Error, ValueError, KeyError) as error:
            try:
                stats = ledger.pending_stats()
            except (OSError, sqlite3.Error, ValueError):
                stats = {}
            print(json.dumps({"publish_error": type(error).__name__, **stats}), file=sys.stderr, flush=True)
            delay = min(60, max(1, 2 * delay))
        time.sleep(delay)


if __name__ == "__main__":
    main()
