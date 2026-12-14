import asyncio
import base64
from collections import Counter, defaultdict
import hashlib
from contextlib import suppress
from io import BytesIO
import json
import logging
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image, ImageChops

from .chrome import BrowserError, VIEWPORT
from .model import InvalidAction
from .memory import digest


SNAPSHOT = Path(__file__).with_name("observe.js").read_text(encoding="utf-8")
CLICK_HOLD = 0.08
CHOICE_SETTLE = 0.35


class NeedUser(Exception):
    pass


class BrowserIntervention(NeedUser):
    pass


class NoVisibleEffect(InvalidAction):
    pass


class PageChanged(InvalidAction):
    pass


SUBMIT_LABEL = re.compile(
    r"^(?:valider|soumettre|envoyer|confirmer|submit|confirm|check|vérifier|terminer|finish|send)"
    r"(?:\s|$|[.!?])", re.IGNORECASE,
)
ANSWER_CONTROLS = {"radio", "checkbox", "option", "combobox", "select", "textbox"}
QUESTION_HEADING = re.compile(r"\b(?:question|qcm|quiz|association|appariement)\b", re.IGNORECASE)
WRONG_ANSWER = re.compile(
    r"^(?:incorrect(?: answer| response)?|wrong(?: answer| response)?|"
    r"your (?:answer|response) (?:is |was )?(?:incorrect|wrong)|"
    r"(?:(?:votre )?réponses? (?:est |était )?|association )?(?:incorrecte?s?|fausses?|erronées?)|faux)"
    r"(?=$|\s*[.!:–—(])",
    re.IGNORECASE,
)


def readable_url(url):
    parts = urlsplit(url)
    return parts._replace(query="", fragment="").geturl()


def clean_text(text):
    return re.sub(r"\s+", " ", text).strip().casefold()


def picture_changed(before, after, *, minimum=150, point=None):
    if not before or not after:
        return False
    with Image.open(BytesIO(before)) as first, Image.open(BytesIO(after)) as second:
        if point:
            x, y = map(round, point)
            box = (max(0, x - 40), max(0, y - 18), min(first.width, x + 40), min(first.height, y + 18))
            first, second = first.crop(box), second.crop(box)
        size = (320, 200)
        change = ImageChops.difference(first.convert("RGB").resize(size), second.convert("RGB").resize(size))
        red, green, blue = change.split()
        return sum(ImageChops.lighter(ImageChops.lighter(red, green), blue).histogram()[22:]) >= minimum


class Observation:
    def __init__(self, tab, mission, pointer=None):
        self.tab = tab
        self.mission = mission
        self.frames = {}
        self.readings = {}
        self.targets = {}
        self.regions = {}
        self.group = uuid4().hex
        self.pointer = pointer

    async def allowed_frames(self, frames):
        found = {}
        for frame in frames.values():
            if not self.mission.allows(frame.url):
                continue
            if frame.parent:
                parent = found.get(frame.parent)
                if parent is None:
                    continue
                owner = await parent.frame_owner(frame, self.group)
                visible = owner and await parent.call(owner, """function () {
                    if (!this.isConnected || this.closest('[hidden],[inert],[aria-hidden=true]')) return false;
                    const box = this.getBoundingClientRect();
                    return box.width > 0 && box.height > 0 && getComputedStyle(this).visibility === 'visible';
                }""")
                if not visible:
                    continue
            found[frame.id] = frame
            if len(found) == 8:
                break
        return list(found.values())

    @staticmethod
    def expression(frame, expression):
        return f"location.href === {json.dumps(frame.url)} ? ({expression}) : null"

    async def read(self):
        started = time.monotonic()
        self.frames = await self.tab.frames()
        logging.getLogger(__name__).info("[%s] frame discovery %.0f ms (%d frames)", self.mission.id,
                                         (time.monotonic() - started) * 1000, len(self.frames))
        if not self.frames or next(iter(self.frames.values())).url != self.tab.url:
            raise PageChanged("The page is still loading.")
        areas = []
        for frame in await self.allowed_frames(self.frames):
            started = time.monotonic()
            world = await frame.world()
            try:
                root = await frame.evaluate(self.expression(frame, f"({SNAPSHOT})()"), world, group=self.group)
            except BrowserError:
                logging.getLogger(__name__).warning("[%s] frame %s (%s) snapshot failed after %.0f ms",
                    self.mission.id, frame.id, urlsplit(frame.url).hostname, (time.monotonic() - started) * 1000)
                raise
            if not root:
                raise PageChanged("The displayed area changed. Reading the quiz again.")
            data = await frame.call(root, "function () { return this.data; }")
            self.readings[frame] = world, root, data
            if data["auth"]:
                raise BrowserIntervention("Complete the sign-in or verification in the Chrome panel.")
            controls = []
            for index, control in enumerate(data["controls"]):
                address = control["href"]
                if address and not self.mission.allows(address):
                    continue
                number = len(self.targets) + 1
                self.targets[number] = frame, root, index, control
                controls.append({"id": number, **{key: value for key, value in control.items() if key != "href"}})
            areas.append({"page": readable_url(frame.url), "title": data["title"], "scroll": data["scroll"],
                          "text": data["text"], "controls": controls})
            if data.get("activeQuestion"):
                areas[-1]["activeQuestion"] = data["activeQuestion"]
            if data.get("videos"):
                areas[-1]["videos"] = data["videos"]
            regions = []
            for index, region in enumerate(data["scrollRegions"]):
                number = len(self.regions) + 1
                self.regions[number] = frame, root, index
                regions.append({"id": number, **region})
            if regions:
                areas[-1]["scrollRegions"] = regions
            if data["matching"]:
                areas[-1]["interaction"] = "category and possibility"
            if data["progress"]:
                areas[-1]["progressIndicators"] = data["progress"]
        if not areas:
            raise InvalidAction("The page is still loading.")
        return areas

    def question_key(self, illustrations=()):
        readings = sorted(reversed(self.readings.items()), key=lambda item: not item[1][2].get("activeQuestion"))
        for frame, (_, _, data) in readings:
            choices = sorted((c["kind"], c["label"], tuple(o["label"] for o in c.get("options", [])))
                             for c in data["controls"] if c.get("matchSide") or c["kind"] in ANSWER_CONTROLS)
            if not (choices or data["questionId"] or data["controls"] or data["headings"] or data["text"].strip()):
                continue
            prompt = [re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "<time>", clean_text(line))
                      for line in data["prompt"] if not WRONG_ANSWER.match(line)]
            identity = data["questionId"] or [data.get("activeQuestion"), prompt or data["text"].splitlines()[:1], choices,
                                               data["images"], [hashlib.sha256(img).hexdigest() for img in illustrations]]
            return digest([self.mission.url, readable_url(frame.url), identity])
        return None

    def active_question(self):
        return next((data["activeQuestion"] for _, _, data in self.readings.values() if data.get("activeQuestion")), None)

    def action_choices(self, action):
        def label(number):
            target = self.targets.get(number) if type(number) is int else None
            return target[-1]["label"] if target else None

        if action["action"] == "batch":
            return [self.action_choices(item) for item in action["actions"] if not self.submits_answer(item)]
        if action["action"] in {"match", "pair", "drag"}:
            return [[label(pair.get("source")), label(pair.get("destination"))]
                    for pair in action.get("pairs", [action])]
        target = self.targets.get(action.get("target"))
        if target and action["action"] == "choose":
            return [target[-1]["label"], action.get("option")]
        return [label(action.get("target"))] if target else []

    async def close(self):
        for session in {frame.session for frame in self.frames.values()}:
            with suppress(BrowserError):
                await self.tab.chrome.command("Runtime.releaseObjectGroup", {"objectGroup": self.group}, session,
                                              timeout=0.6)

    async def illustrations(self):
        for frame, (_, root, data) in self.readings.items():
            if not data["matching"]:
                continue
            with suppress(BrowserError):
                pictures = await frame.call(root, """function () {
                    return this.figures.flatMap(image => {
                        const width = image.naturalWidth ?? image.width;
                        const height = image.naturalHeight ?? image.height;
                        if (!width || !height) return [];
                        const scale = Math.min(1, 1200 / Math.max(width, height));
                        const canvas = document.createElement('canvas');
                        canvas.width = Math.max(1, Math.round(width * scale));
                        canvas.height = Math.max(1, Math.round(height * scale));
                        try {
                            const context = canvas.getContext('2d');
                            context.fillStyle = '#fff';
                            context.fillRect(0, 0, canvas.width, canvas.height);
                            context.drawImage(image, 0, 0, canvas.width, canvas.height);
                            return [canvas.toDataURL('image/jpeg', 0.88).split(',')[1]];
                        } catch { return []; }
                    });
                }""")
                if pictures:
                    return [base64.b64decode(image) for image in pictures]
        return []

    def has_evidence(self, evidence):
        return isinstance(evidence, str) and 4 <= len(evidence.strip()) <= 240 and any(
            clean_text(evidence) in clean_text(data["text"]) for _, _, data in self.readings.values()
        )

    def has_question(self):
        return any(data["matching"] or any(QUESTION_HEADING.search(title) for title in data["headings"]) or
                   any(control["kind"] in ANSWER_CONTROLS for control in data["controls"])
                   for _, _, data in self.readings.values())

    def has_selected_answer(self):
        return any(control["kind"] in {"radio", "checkbox", "option"}
                   and control.get("state") in (True, "true")
                   for _, _, data in self.readings.values() for control in data["controls"])

    def incorrect_feedback(self):
        return {clean_text(line)[:180] for _, _, data in self.readings.values()
                for line in (*data["headings"], *data["feedback"], *data["text"].splitlines())
                if WRONG_ANSWER.match(line.strip())}

    def submission_feedback(self):
        signals = self.incorrect_feedback()
        verdict = re.compile(r"^(?:(?:réponse|answer)\s+(?:correcte?|accepted)|correct(?: answer)?|"
                             r"score(?: final)?\s*[:\d]|résultat\b|result\b|quiz (?:completed|réussi))", re.I)
        for _, _, data in self.readings.values():
            lines = (*data["headings"], *data["feedback"], *data["text"].splitlines())
            signals.update(clean_text(line)[:180] for line in lines if verdict.match(line.strip()))
        return signals

    def selected_choices(self):
        selected = []
        active = {frame for frame, (_, _, data) in self.readings.items() if data.get("activeQuestion")}
        for frame, _, _, control in self.targets.values():
            if active and frame not in active:
                continue
            if control.get("state") in (True, "true") and control["kind"] in ANSWER_CONTROLS:
                selected.append(control["label"])
            selected.extend(option["label"] for option in control.get("options", []) if option["selected"])
        return selected

    @staticmethod
    def page_content(data):
        question = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "<time>", clean_text(data["text"]))
        controls = [control for control in data["controls"] if control.get("matchSide") or control.get("submit") or
                    control["kind"] in {"radio", "checkbox", "option", "select", "combobox"}]
        # Layout, scrolling, timer ticks and transient ARIA states in course navigation
        # do not change the question read by the model.
        return data["auth"], data.get("activeQuestion"), question, data["images"], sorted(
            (control["label"], control["kind"], control.get("matchSide", ""),
             tuple(option["label"] for option in control.get("options", []))) for control in controls)

    async def changed(self, *, effect=False):
        current_frames = await self.tab.frames()
        if await self.allowed_frames(current_frames) != list(self.readings):
            return True
        comparison_only = "false" if effect else "true"
        for frame, (world, _, data) in self.readings.items():
            current = await frame.evaluate(self.expression(frame, f"({SNAPSHOT})({comparison_only}).data"), world)
            if not current or (data != current if effect else self.page_content(data) != self.page_content(current)):
                return True
        return False

    async def verify_effect(self, before, message, *, pair=None, point=None):
        for delay in (0.10, 0.18, 0.32):
            await asyncio.sleep(delay)
            if pair:
                # Highlighting the destination and an explicit assignment in the page
                # are both used by matching widgets. Ignore unrelated repainting.
                frame, root, _, _ = pair[1]
                labels = [target[-1]["label"] for target in pair]
                verified = await frame.call(root, """function (left, right) {
                    return Array.from(document.querySelectorAll('p,output,[role=status],li')).some(el =>
                        el.innerText?.split(/\\n| · /).some(line =>
                            line.includes(left) && line.includes(right)) && el.getBoundingClientRect().height > 0);
                }""", *labels)
                if verified or picture_changed(before, await self.tab.screenshot(), point=point):
                    return
            elif await self.changed(effect=True) or picture_changed(before, await self.tab.screenshot()):
                return
        raise NoVisibleEffect(message)

    def matching_ids(self, action):
        source, destination = action.get("source"), action.get("destination")
        if any(type(number) is not int or number not in self.targets for number in (source, destination)):
            return None
        left, right = self.targets[source], self.targets[destination]
        if left[0] != right[0]:
            return None
        sides = (left[-1].get("matchSide"), right[-1].get("matchSide"))
        if sides == ("category", "possibility"):
            return source, destination
        if sides == ("possibility", "category"):
            return destination, source
        return None

    def native_drag(self, action):
        source = action.get("source")
        target = self.targets.get(source) if type(source) is int else None
        return bool(target and target[-1].get("draggable"))

    def matching_target(self, action):
        number = action.get("target")
        target = self.targets.get(number) if type(number) is int else None
        return bool(target and target[-1].get("matchSide"))

    def submits_answer(self, action):
        target = self.targets.get(action.get("target")) if type(action.get("target")) is int else None
        if action["action"] != "click" or target is None:
            return False
        control = target[-1]
        return bool(control.get("submit") or
                    (control["kind"] in {"button", "a", "link"} and SUBMIT_LABEL.match(control["label"])))

    def resolve_submission(self, action):
        if action.get("submit") is not True:
            return action
        if self.submits_answer(action):
            return action
        if action["action"] == "point":
            candidates = [number for number, (*_, control) in self.targets.items()
                          if control["visible"] and not control.get("disabled")
                          and self.submits_answer({"action": "click", "target": number})]
            if len(candidates) == 1:
                return {**{key: value for key, value in action.items() if key not in {"x", "y"}},
                        "action": "click", "target": candidates[0]}
        raise InvalidAction("Use the ID of an enabled Submit or Validate button. "
                            "If it is disabled, verify the current question and its selected choices.")

    def show_pointer(self, point, gesture):
        if self.pointer:
            self.pointer(*point, gesture)

    def is_answer_action(self, action):
        kind = action["action"]
        if kind in {"batch", "choose", "pair", "match", "drag"}:
            return True
        if kind not in {"click", "point"}:
            return False
        number = action.get("target")
        target = self.targets.get(number) if type(number) is int else None
        return bool(self.submits_answer(action) or action.get("answer") or
                    (target and (target[-1]["kind"] in ANSWER_CONTROLS or target[-1].get("matchSide"))))

    async def act(self, action, can_continue=None, before_click=None):
        kind = action["action"]
        if kind == "wait":
            await asyncio.sleep(0.8)
        elif kind == "back":
            await self.tab.back()
        elif kind == "point":
            point = await self.position(action)
            if can_continue and not can_continue():
                raise PageChanged("Control changed before the click.")
            if before_click:
                before_click()
            self.show_pointer(point, "click")
            await self.tab.click(*point, hold=CLICK_HOLD)
        elif kind == "drag":
            await self.drag(action.get("source"), action.get("destination"))
        elif kind == "pair":
            await self.pairs([action], can_continue)
        elif kind == "match":
            await self.pairs(action.get("pairs"), can_continue, batch=True)
        elif kind == "scroll":
            return await self.scroll_action(action, can_continue)
        else:
            target = self.get_target(action.get("target"))
            if kind == "choose":
                await self.choose(target, action.get("option"))
                return
            point = await self.stable_point(target)
            if can_continue and not can_continue():
                raise PageChanged("Control changed before the click.")
            if before_click:
                before_click()
            self.show_pointer(point, "click")
            await self.tab.click(*point, hold=CLICK_HOLD)
            await self.verify_selection(target)

    @staticmethod
    def choice_key(target):
        frame, _, _, control = target
        return frame, control["label"], control.get("matchSide")

    @staticmethod
    def matching_question(data):
        return data["headings"], data["images"], sorted({
            (control["label"], control["matchSide"]) for control in data["controls"] if control.get("matchSide")
        })

    async def pairs(self, actions, can_continue, *, batch=False):
        if not isinstance(actions, list) or not 1 <= len(actions) <= 16:
            raise InvalidAction("Provide between one and 16 distinct pairs.")
        pairs = []
        used = set()
        for action in actions:
            if not isinstance(action, dict):
                raise InvalidAction("Provide a source and destination ID for each pair.")
            identified = self.matching_ids(action)
            if batch and not identified:
                raise InvalidAction("Use only category and possibility IDs from the current question for a batch.")
            source, destination = identified or (action.get("source"), action.get("destination"))
            start, end = self.get_target(source), self.get_target(destination)
            if (source == destination or start[0] != end[0] or {source, destination} & used or
                    any(target[-1]["href"] or target[-1].get("submit") for target in (start, end))):
                raise InvalidAction("Each pair must use distinct choices in the same quiz area.")
            if start[-1].get("matchSide") == "possibility" or end[-1].get("matchSide") == "category":
                raise InvalidAction("Select a category first, then its possibility.")
            used.update((source, destination))
            pairs.append((start, end))
        tab_ids = {tab.target for tab in await self.tab.chrome.tabs()}
        current = self
        try:
            for index, (start, end) in enumerate(pairs):
                if index:
                    current = await self.refresh_pair(start, tab_ids)
                if not await current.click_choice(start, can_continue):
                    return
                if current is not self:
                    await current.close()
                current = await self.refresh_pair(end, tab_ids)
                point = await current.choice_point(end)
                image = await self.tab.screenshot()
                if can_continue and not can_continue():
                    return
                self.show_pointer(point, "click")
                await self.tab.click(*point, hold=CLICK_HOLD)
                await self.tab.mouse("mouseMoved", 0, 0)
                await current.verify_effect(image, "The two clicks produced no visible pairing. Inspect the selected category and try another method.",
                                            pair=(start, end), point=point)
                await current.close()
                current = self
        finally:
            if current is not self:
                await current.close()

    async def refresh_pair(self, target, tab_ids):
        refreshed = Observation(self.tab, self.mission)
        try:
            await refreshed.read()
            frame = target[0]
            if (frame not in refreshed.readings or
                    self.matching_question(self.readings[frame][2]) !=
                    self.matching_question(refreshed.readings[frame][2]) or
                    tab_ids != {tab.target for tab in await self.tab.chrome.tabs()}):
                raise PageChanged("The matching question changed. Reading the current question.")
        except BaseException:
            await refreshed.close()
            raise
        return refreshed

    async def choice_point(self, choice):
        options = [target for target in self.targets.values() if
                   self.choice_key(target) == self.choice_key(choice) and
                   not target[-1]["href"] and not target[-1].get("submit")]
        if len(options) != 1:
            raise InvalidAction("The matching choice cannot be identified uniquely. Read the current question.")
        return await self.stable_point(options[0])

    async def click_choice(self, choice, can_continue):
        point = await self.choice_point(choice)
        if can_continue and not can_continue():
            return False
        self.show_pointer(point, "click")
        await self.tab.click(*point, hold=CLICK_HOLD)
        await self.tab.mouse("mouseMoved", 0, 0)
        await asyncio.sleep(CHOICE_SETTLE)
        return True

    def region_score(self, number, action):
        frame, _, index = self.regions[number]
        region = self.readings[frame][2]["scrollRegions"][index]
        available = region["position"] if action.get("direction") == "up" else region["remaining"]
        matching = self.readings[frame][2]["matching"]
        current = bool(region.get("currentQuestion"))
        return (available > 0, bool(region["answers"]), current, matching, not region["page"],
                region["answers"], region["choices"], available)

    async def scroll_action(self, action, can_continue=None):
        if action.get("direction") not in ("up", "down"):
            has_up = any(region["position"] > 0 for _, _, data in self.readings.values()
                         for region in data["scrollRegions"] if data["matching"])
            action = {**action, "direction": "up" if has_up else "down"}
        region = action.get("region")
        target = action.get("target")
        if region is None and (type(target) is int or "x" in action and "y" in action):
            point = (await self.control_point(self.get_target(target)) if type(target) is int
                     else await self.position(action))
            frame, x, y = await self.frame_at(*point)
            root = self.readings[frame][1]
            index = await frame.call(root, "function (x,y) { return this.scrollIndexAt(x,y); }", x, y)
            for number, binding in self.regions.items():
                if binding == (frame, root, index):
                    return await self.scroll_region(number, action, can_continue)
            await self.scroll(*point, self.scroll_distance(action), can_continue)
            return
        if type(region) is int and region in self.regions and self.region_score(region, action)[0]:
            return await self.scroll_region(region, action, can_continue)
        if self.regions:
            best = max(self.regions, key=lambda n: self.region_score(n, action))
            if not self.region_score(best, action)[0]:
                raise NoVisibleEffect("No panel can scroll farther in that direction.")
            return await self.scroll_region(best, action, can_continue)
        await self.scroll(VIEWPORT["width"] * 0.72, VIEWPORT["height"] / 2,
                          self.scroll_distance(action), can_continue)

    async def scroll_region(self, number, action, can_continue):
        frame, root, index = self.regions[number]
        region = self.readings[frame][2]["scrollRegions"][index]
        distance = self.scroll_distance(action, region["height"])
        if can_continue and not can_continue():
            raise PageChanged("Control changed before scrolling.")
        before = await frame.call(root, """function (index, distance) {
            const el = this.scrollElements[index];
            if (!el.isConnected) return null;
            const before = el.scrollTop;
            el.scrollBy({top: distance, behavior: 'instant'});
            return before;
        }""", index, distance)
        if before is None:
            raise PageChanged("The quiz panel was replaced before scrolling.")
        # A site can reset scrollTop on the next render. Check the same panel
        # after it settles, and try a real wheel event there if needed.
        for wheel in (False, True):
            if wheel:
                if await self.changed():
                    raise PageChanged("The question changed while scrolling.")
                point = await frame.call(root, """function (index) {
                    const el = this.scrollElements[index];
                    if (!el.isConnected) return null;
                    const box = el.getBoundingClientRect();
                    const left = Math.max(0, box.left), top = Math.max(0, box.top);
                    const right = Math.min(innerWidth, box.right), bottom = Math.min(innerHeight, box.bottom);
                    for (const fraction of [.5, .25, .75]) {
                        const x = left + (right-left)*fraction, y = (top+bottom)/2;
                        if (this.scrollIndexAt(x, y) === index) return [x, y];
                    }
                    return null;
                }""", index)
                if not point:
                    break
                await self.scroll(*await self.frame_point(frame, *point), distance, can_continue)
            await asyncio.sleep(.2 if wheel else .14)
            after = await frame.call(root, """function (index) {
                const el = this.scrollElements[index];
                return el.isConnected ? el.scrollTop : null;
            }""", index)
            if after is None:
                raise PageChanged("The quiz panel was replaced during scrolling.")
            if (after - before) * distance > 0:
                method = "wheel" if wheel else "panel"
                return f"Scroll region {number} · {before:.0f} → {after:.0f} px ({method})"
        raise NoVisibleEffect(f"Scroll region {number} did not move. Try another panel or direction.")

    def get_target(self, number):
        if type(number) is not int or number not in self.targets:
            raise InvalidAction("Use a control ID from the current observation.")
        return self.targets[number]

    async def choose(self, target, option):
        frame, root, index, control = target
        if "options" not in control:
            raise InvalidAction("Use click with the answer's own control ID. Choose only works on controls with an options list.")
        options = {row["index"]: row["label"] for row in control.get("options", []) if not row["disabled"]}
        if type(option) is not int or option not in options:
            raise InvalidAction("Choose an option index offered by this list.")
        changed = await frame.call(root, r"""function (index, option, label) {
            const el = this.elements[index].control;
            const choice = el.options?.[option];
            if (!el.isConnected || el.matches(':disabled,[aria-disabled=true]') || !choice ||
                choice.matches(':disabled') || choice.label.replace(/\s+/g, ' ').trim().slice(0, 130) !== label) {
                return false;
            }
            el.selectedIndex = option;
            el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        }""", index, option, options[option])
        if not changed:
            raise InvalidAction("The list options changed. Read the quiz again.")
        await asyncio.sleep(CHOICE_SETTLE)
        fresh = Observation(self.tab, self.mission)
        try:
            await fresh.read()
            if self.question_key() == fresh.question_key():
                matches = [item[-1] for item in fresh.targets.values() if item[0].id == frame.id and
                           all(item[-1].get(k) == control.get(k) for k in ("kind", "group", "label"))]
                if len(matches) != 1 or not any(opt["selected"] and opt["label"] == options[option]
                                                 for opt in matches[0].get("options", [])):
                    raise InvalidAction("The current list did not retain the selected option.")
        finally:
            await fresh.close()

    async def verify_selection(self, target):
        frame, root, index, control = target
        kind, state = control["kind"], control.get("state")
        if kind not in {"checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"} or state is None:
            return
        if kind in {"radio", "menuitemradio"} and state in (True, "true"):
            return
        # A browser can toggle the native input immediately, before the site
        # finishes its change handler or renders the final state.
        for delay in (CHOICE_SETTLE, 0.20, 0.35, 0.50):
            await asyncio.sleep(delay)
            with suppress(BrowserError):
                updated = await frame.call(root, """function (index) {
                    const el = this.elements[index].control;
                    if (!el.isConnected) return null;
                    return el.matches('input[type=checkbox],input[type=radio]') ? el.checked :
                        el.getAttribute('aria-checked');
                }""", index)
                expected = state not in (True, "true")
                if updated is not None and (updated in (True, "true")) == expected:
                    return
                if updated is None:
                    fresh = Observation(self.tab, self.mission)
                    try:
                        await fresh.read()
                        if fresh.question_key() != self.question_key():
                            raise PageChanged("The question changed while checking the selection.")
                        matches = [item[-1] for item in fresh.targets.values() if item[0].id == frame.id
                                   and all(item[-1].get(k) == control.get(k) for k in ("kind", "group", "label"))]
                        if len(matches) == 1 and matches[0].get("state") is not None and (
                                matches[0]["state"] in (True, "true")) == expected:
                            return
                    finally:
                        await fresh.close()
        if (await self.tab.frames()).get(frame.id) == frame:
            raise InvalidAction("The choice did not change after clicking. The site may have rejected the click.")

    @staticmethod
    def scroll_distance(action, height=800):
        direction = action.get("direction")
        if direction not in ("up", "down"):
            raise InvalidAction("The scroll direction must be 'up' or 'down'.")
        amount = min(560, round(height * .75))
        return amount if direction == "down" else -amount

    async def scroll(self, x, y, distance, can_continue):
        await self.hit_frame(x, y)
        if can_continue and not can_continue():
            raise PageChanged("Control changed before scrolling.")
        self.show_pointer((x, y), "scroll")
        await self.tab.mouse("mouseWheel", x, y, deltaX=0, deltaY=distance)

    async def position(self, target):
        if isinstance(target, dict):
            x, y = target.get("x"), target.get("y")
            if any(type(n) is not int or not 0 <= n < 1000 for n in (x, y)):
                raise InvalidAction("Use coordinates between 0 and 999.")
            point = x * VIEWPORT["width"] / 1000, y * VIEWPORT["height"] / 1000
            await self.hit_frame(*point)
            return point
        return await self.control_point(self.get_target(target))

    async def stable_point(self, target):
        point = await self.control_point(target, scroll=True)
        for _ in range(3):
            await asyncio.sleep(.09)
            current = await self.control_point(target)
            if max(abs(a - b) for a, b in zip(point, current)) <= 2:
                return current
            point = current
        raise PageChanged("The control is still moving. Reading the quiz again.")

    async def control_point(self, target, *, scroll=False):
        frame, root, index, _ = target
        if scroll:
            ancestors = []
            child = frame
            while child.parent:
                parent = self.frames[child.parent]
                ancestors.append((parent, child))
                child = parent
            for parent, child in reversed(ancestors):
                if not await parent.frame_owner(child, self.group, scroll=True):
                    raise PageChanged("The embedded quiz moved before the click.")
        point = await frame.call(root, """function (index, scroll) {
            const {control, active} = this.elements[index];
            if (!control.isConnected || control.matches(':disabled,[aria-disabled=true]') ||
                active.closest('[inert],[aria-hidden=true]')) return null;
            for (const el of new Set([active, ...Array.from(control.labels || [])])) {
                if (scroll) el.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'instant'});
                const box = el.getBoundingClientRect();
                const [left, right] = [Math.max(0, box.left), Math.min(innerWidth, box.right)];
                const [top, bottom] = [Math.max(0, box.top), Math.min(innerHeight, box.bottom)];
                if (left >= right || top >= bottom) continue;
                for (const [px, py] of [[.5, .5], [.25, .5], [.75, .5], [.5, .25], [.5, .75]]) {
                    const x = left + (right - left) * px, y = top + (bottom - top) * py;
                    if (el.contains(el.getRootNode().elementFromPoint(x, y))) return [x, y];
                }
            }
            return null;
        }""", index, scroll)
        if point is None:
            raise InvalidAction("The control is hidden or covered. Use the current screenshot.")
        return await self.frame_point(frame, *point)

    async def frame_point(self, frame, x, y):
        current = frame
        while current.parent:
            parent = self.frames[current.parent]
            owner = await parent.frame_owner(current, self.group)
            if not owner:
                raise PageChanged("The question panel changed. Reading the quiz again.")
            left, top = await parent.call(owner, """function () {
                const box = this.getBoundingClientRect();
                return [box.x + this.clientLeft, box.y + this.clientTop];
            }""")
            x, y = x + left, y + top
            current = parent
        if not (0 <= x < VIEWPORT["width"] and 0 <= y < VIEWPORT["height"]):
            raise InvalidAction("Scroll until the control is visible.")
        if await self.hit_frame(x, y) != frame:
            raise InvalidAction("Another area covers the control in the screenshot.")
        return x, y

    async def hit_frame(self, x, y):
        frame, _, _ = await self.frame_at(x, y)
        return frame

    async def frame_at(self, x, y):
        frame = next(iter(self.frames.values()))
        while frame and frame in self.readings:
            world, _, _ = self.readings[frame]
            hit = await frame.evaluate(self.expression(frame, f"""(() => {{
                let el = document.elementFromPoint({x}, {y});
                while (el?.shadowRoot) {{
                    const inner = el.shadowRoot.elementFromPoint({x}, {y});
                    if (!inner || inner === el) break;
                    el = inner;
                }}
                return el;
            }})()"""),
                                       world, group=self.group)
            if not hit:
                break
            target = await frame.call(hit, """function () {
                const box = this.getBoundingClientRect();
                return {frame: this.matches('iframe, frame'), x: box.x + this.clientLeft, y: box.y + this.clientTop,
                        blocked: Boolean(this.closest('input[type=password], object, embed')),
                        href: this.closest('a[href]')?.href || ''};
            }""")
            if target["blocked"] or (target["href"] and not self.mission.allows(target["href"])):
                break
            if not target["frame"]:
                return frame, x, y
            frame = self.frames.get(await frame.child_context(hit))
            x, y = x - target["x"], y - target["y"]
        raise InvalidAction("This point is outside the permitted quiz area.")

    async def drag(self, source, destination):
        x, y = await self.position(source)
        end_x, end_y = await self.position(destination)
        if abs(x - end_x) + abs(y - end_y) < 8:
            raise InvalidAction("The drag source and destination overlap.")
        self.show_pointer((x, y), "drag")
        await self.tab.drag(x, y, end_x, end_y)
        self.show_pointer((end_x, end_y), "drop")
        with suppress(BrowserError):
            await self.tab.mouse("mouseMoved", 0, 0)


class AnswerBatch:
    """Validate the entire plan up front and bind each action to the latest DOM."""

    def __init__(self, observation, actions):
        self.actions = actions
        self.submit = observation.submits_answer(actions[-1])
        self.screen = self.snapshot(observation)
        self.frame, _, _, first = observation.get_target(actions[0]["target"])
        self.targets = []
        for index, item in enumerate(actions):
            target = observation.get_target(item["target"])
            control = target[-1]
            if (target[0] != self.frame or control.get("form") != first.get("form")
                    or control.get("href") or control.get("matchSide")):
                raise InvalidAction("Batch only answers and their submit button in a single quiz area.")
            if observation.submits_answer(item):
                if index != len(actions) - 1:
                    raise InvalidAction("Submission must be the last action in a batch.")
            elif control.get("disabled") or control.get("submit"):
                raise InvalidAction("Use enabled answer controls before submitting.")
            elif item["action"] == "choose":
                if not any(opt["index"] == item["option"] and not opt["disabled"]
                           for opt in control.get("options", [])):
                    raise InvalidAction("Choose an available option from this list.")
            elif (control["kind"] not in {"radio", "checkbox"} or
                  control.get("state") not in (True, False, "true", "false") or
                  control["kind"] == "radio" and control["state"] in (True, "true")):
                raise InvalidAction("Batch clicks require a checkbox or an unselected radio answer.")
            self.targets.append(control)
        self.planned = {self.identity(control) for control in self.targets}
        self.untouched = self.other_selections(observation)
        self.resolve(observation, 0)

    @staticmethod
    def snapshot(observation):
        areas = {frame: (data["questionId"], observation.page_content(data))
                 for frame, (_, _, data) in observation.readings.items()}
        return areas, observation.submission_feedback()

    @staticmethod
    def identity(control):
        return (control["kind"], control["label"], control.get("form"), control.get("group"), control.get("href"),
                control.get("submit"), tuple(opt["label"] for opt in control.get("options", [])))

    def other_selections(self, observation):
        # A radio click may clear its previous answer. Independent checkboxes
        # and lists must not change silently while we apply the plan.
        return Counter((self.identity(control), control.get("state"),
                        tuple(opt["selected"] for opt in control.get("options", [])))
                       for frame, _, _, control in observation.targets.values()
                       if frame == self.frame and (control["kind"] == "checkbox" or "options" in control)
                       and self.identity(control) not in self.planned)

    def resolve(self, current, completed):
        if self.snapshot(current) != self.screen:
            raise PageChanged("The question changed. Discarding the rest of the batch.")
        if self.other_selections(current) != self.untouched:
            raise InvalidAction("Other selections changed during the batch. Check the current answers.")
        by_identity = defaultdict(list)
        for number, (frame, _, _, control) in current.targets.items():
            if frame == self.frame:
                by_identity[self.identity(control)].append((number, control))
        next_action = None
        for index, (item, original) in enumerate(zip(self.actions, self.targets)):
            matches = by_identity[self.identity(original)]
            if len(matches) != 1:
                raise InvalidAction("A batch target is missing or ambiguous. Use individual actions.")
            number, control = matches[0]
            if index == completed:
                next_action = {**item, "target": number}
            if self.submit and index == len(self.actions) - 1:
                continue
            if item["action"] == "choose":
                selected = [opt["index"] for opt in control["options"] if opt["selected"]]
                expected = ([item["option"]] if index < completed else
                            [opt["index"] for opt in original["options"] if opt["selected"]])
            else:
                selected = control.get("state") in (True, "true")
                expected = (original["state"] in (True, "true")) != (index < completed)
                if control.get("state") not in (True, False, "true", "false"):
                    raise InvalidAction("The current answer state is unknown.")
            if selected != expected:
                raise InvalidAction("The selected answers differ from the plan. Check the current choices.")
        return next_action
