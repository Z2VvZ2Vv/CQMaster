import sqlite3
from contextlib import closing
from datetime import date
from operator import add

from . import config


def token_counts(payload):
    """Prefer full prompt usage over timings, which can exclude cached tokens."""
    usage = payload.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    timings = payload.get("timings")
    timings = timings if isinstance(timings, dict) else {}

    def valid(value):
        return type(value) is int and 0 <= value < 2**53

    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    output = usage.get("completion_tokens", usage.get("output_tokens"))
    total = usage.get("total_tokens")
    if valid(total):
        if valid(prompt) and prompt <= total and not valid(output):
            output = total - prompt
        if valid(output) and output <= total and not valid(prompt):
            prompt = total - output
    if valid(prompt) and valid(output):
        return prompt, output, 0, 0
    if valid(total):
        return 0, 0, total, 0
    if valid(timings.get("prompt_n")) and valid(timings.get("predicted_n")):
        return timings["prompt_n"], timings["predicted_n"], 0, 0
    return 0, 0, 0, 1


class Usage:
    """Shared by the runtime's inference queue. Store only aggregate counts."""

    def __init__(self):
        self.path = config.DATA_DIR / "usage.sqlite3"
        self.current = (0, 0, 0, 0, 0)
        self.total = self.current
        self.pending = self.current
        self.since = None
        self.saved = True
        if self.path.exists():
            self._sync()

    def _sync(self, delta=None):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS usage (
                    id INTEGER PRIMARY KEY, since TEXT, prompt INTEGER, output INTEGER,
                    unsplit INTEGER, missing INTEGER, requests INTEGER)""")
                if delta:
                    db.execute("""INSERT INTO usage VALUES (1, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                        prompt=prompt+excluded.prompt, output=output+excluded.output,
                        unsplit=unsplit+excluded.unsplit, missing=missing+excluded.missing,
                        requests=requests+excluded.requests""", (self.since, *delta))
                row = db.execute("SELECT * FROM usage WHERE id=1").fetchone()
            if row:
                self.since, self.total = row[1], row[2:]
            self.pending = (0, 0, 0, 0, 0)
            self.saved = True
        except (OSError, sqlite3.Error):
            self.saved = False

    def record(self, payload):
        counts = token_counts(payload)
        delta = (*counts, 1)
        self.since = self.since or date.today().isoformat()
        self.current = tuple(map(add, self.current, delta))
        self.total = tuple(map(add, self.total, delta))
        self.pending = tuple(map(add, self.pending, delta))
        self._sync(self.pending)
        return counts

    def snapshot(self):
        fields = ("input", "output", "unsplit", "missing", "requests")
        return {"since": self.since, "saved": self.saved,
                "current": dict(zip(fields, self.current)), "total": dict(zip(fields, self.total))}
