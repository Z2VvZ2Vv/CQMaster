import hashlib
import json
import logging
import re
import unicodedata

from . import config


def keywords(text):
    normalized = unicodedata.normalize("NFKD", text.casefold())
    words = re.findall(r"[^\W_]{3,}", "".join(c for c in normalized if not unicodedata.combining(c)))
    return set(words).difference("les des une est que qui pour dans sur par avec quelle quel question the and for from which what".split())


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class QuestionMemory:
    """One local journal per mission, alongside its browser profiles."""

    def __init__(self, mission):
        self.path = config.DATA_DIR / "profils" / mission.id / "questions.json"
        self.offsets = {}
        try:
            self.records = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.records = {}

    def reset_context(self):
        # Keep the submission journal intact, including across restarts.
        self.offsets = {key: len(rows) for key, rows in self.records.items()}

    def recent(self, key):
        rows = self.records.get(key, [])
        return rows[max(self.offsets.get(key, 0), len(rows) - 12):]

    def record(self, key, event):
        if not key:
            return
        entries = self.records.setdefault(key, [])
        if len(entries) > self.offsets.get(key, 0) and entries[-1] == event:
            return
        entries.append(event)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.records, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)


class CourseNotes:
    """Bounded local excerpts, isolated by mission and starting course address."""

    def __init__(self, mission):
        self.path = config.DATA_DIR / "profils" / mission.id / ("lessons-" + digest(mission.url)[:16] + ".json")
        self.entries = []
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                self.entries = [row for row in rows if isinstance(row, dict)
                                and all(isinstance(row.get(k), str) for k in ("section", "passage"))][-500:]
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            logging.getLogger(__name__).warning("Could not read lesson notes.")
        self.index = [keywords(row["section"] + " " + row["passage"]) for row in self.entries]

    def remember(self, excerpts):
        known = {row["passage"] for row in self.entries}
        added = 0
        for row in excerpts:
            if row["passage"] in known:
                continue
            known.add(row["passage"])
            self.entries.append(row)
            self.index.append(keywords(row["section"] + " " + row["passage"]))
            added += 1
        if added:
            self.entries = self.entries[-500:]
            self.index = self.index[-500:]
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.path.with_suffix(".tmp")
                temp.write_text(json.dumps(self.entries, ensure_ascii=False), encoding="utf-8")
                temp.replace(self.path)
            except OSError:
                logging.getLogger(__name__).warning("Lesson notes are only available in memory.")
        return added

    def relevant(self, question):
        terms = keywords(question)
        ranked = sorted(((len(words & terms), i) for i, words in enumerate(self.index)), reverse=True)
        return [self.entries[i] for score, i in ranked[:3] if score]
