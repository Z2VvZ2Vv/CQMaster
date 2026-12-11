import hashlib
import json

from . import config


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class QuestionMemory:
    """One local journal per mission, alongside its browser profiles."""

    def __init__(self, mission):
        self.path = config.DATA_DIR / "profils" / mission.id / "questions.json"
        try:
            self.records = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.records = {}

    def record(self, key, event):
        if not key:
            return
        entries = self.records.setdefault(key, [])
        if entries and entries[-1] == event:
            return
        entries.append(event)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.records, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)
