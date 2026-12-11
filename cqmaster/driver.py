import asyncio
import base64
from contextlib import suppress
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image, ImageChops

from .chrome import BrowserError, VIEWPORT
from .model import InvalidAction


SNAPSHOT = Path(__file__).with_name("observe.js").read_text(encoding="utf-8")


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


def picture_changed(before, after, *, minimum=150):
    if not before or not after:
        return False
    with Image.open(BytesIO(before)) as first, Image.open(BytesIO(after)) as second:
        size = (320, 200)
        change = ImageChops.difference(first.convert("RGB").resize(size), second.convert("RGB").resize(size))
        red, green, blue = change.split()
        return sum(ImageChops.lighter(ImageChops.lighter(red, green), blue).histogram()[22:]) >= minimum


class Observation:
    def __init__(self, tab, mission):
        self.tab = tab
        self.mission = mission
        self.frames = {}
        self.readings = {}
        self.targets = {}
        self.regions = {}
        self.group = uuid4().hex

    async def allowed_frames(self, frames):
        found = {}
        for frame in frames.values():
            if not self.mission.allows(frame.url):
                continue
            if frame.parent:
                parent = found.get(frame.parent)
                if parent is None:
                    continue
                owner = await parent.command("DOM.getFrameOwner", {"frameId": frame.id})
                node = await parent.command("DOM.resolveNode", {"backendNodeId": owner["backendNodeId"],
                                                               "objectGroup": self.group})
                visible = await parent.call(node["object"]["objectId"], """function () {
                    if (!this.isConnected || this.closest('[hidden],[inert],[aria-hidden=true]')) return false;
                    const box = this.getBoundingClientRect();
                    return box.width > 0 && box.height > 0 && box.right > 0 && box.left < innerWidth &&
                        box.bottom > 0 && box.top < innerHeight && getComputedStyle(this).visibility === 'visible';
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
        self.frames = await self.tab.frames()
        if not self.frames or next(iter(self.frames.values())).url != self.tab.url:
            raise InvalidAction("The page is still loading.")
        areas = []
        for frame in await self.allowed_frames(self.frames):
            world = await frame.world()
            root = await frame.evaluate(self.expression(frame, f"({SNAPSHOT})()"), world, group=self.group)
            if not root:
                raise InvalidAction("The displayed area changed. Read the quiz again.")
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

    def incorrect_feedback(self):
        return {clean_text(line)[:180] for _, _, data in self.readings.values()
                for line in (*data["headings"], *data["feedback"], *data["text"].splitlines())
                if WRONG_ANSWER.match(line.strip())}

    @staticmethod
    def page_content(data):
        question = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "<time>", clean_text(data["text"]))
        controls = [control for control in data["controls"] if control.get("matchSide") or control.get("submit") or
                    control["kind"] in {"radio", "checkbox", "option", "select", "combobox"}]
        # Layout, scrolling, timer ticks and transient ARIA states in course navigation
        # do not change the question read by the model.
        return data["auth"], question, data["images"], sorted(
            (control["label"], control["kind"], control.get("matchSide", ""),
             tuple(option["label"] for option in control.get("options", []))) for control in controls)

    async def changed(self, *, effect=False):
        current_frames = await self.tab.frames()
        if await self.allowed_frames(current_frames) != list(self.readings):
            return True
        for frame, (world, _, data) in self.readings.items():
            current = await frame.evaluate(self.expression(frame, f"({SNAPSHOT})().data"), world)
            if not current or (data != current if effect else self.page_content(data) != self.page_content(current)):
                return True
        return False

    async def verify_effect(self, before, message, *, matching=False):
        for delay in (0.10, 0.18, 0.32):
            await asyncio.sleep(delay)
            if (await self.changed(effect=not matching) or
                    picture_changed(before, await self.tab.screenshot(), minimum=16 if matching else 150)):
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
        if action["action"] not in {"click", "point"}:
            return False
        if action.get("submit") is True:
            return True
        target = self.targets.get(action.get("target")) if type(action.get("target")) is int else None
        if target is None:
            return False
        control = target[-1]
        return bool(control.get("submit") or
                    (control["kind"] in {"button", "a", "link"} and SUBMIT_LABEL.match(control["label"])))

    def is_answer_action(self, action):
        kind = action["action"]
        if kind in {"choose", "pair", "match", "drag"}:
            return True
        if kind not in {"click", "point"}:
            return False
        number = action.get("target")
        target = self.targets.get(number) if type(number) is int else None
        return bool(self.submits_answer(action) or action.get("answer") or
                    (target and (target[-1]["kind"] in ANSWER_CONTROLS or target[-1].get("matchSide"))))

    async def act(self, action, can_continue=None):
        kind = action["action"]
        if kind == "wait":
            await asyncio.sleep(0.8)
        elif kind == "back":
            await self.tab.back()
        elif kind == "point":
            await self.tab.click(*await self.position(action))
        elif kind == "drag":
            await self.drag(action.get("source"), action.get("destination"))
        elif kind == "pair":
            await self.pairs([action], can_continue)
        elif kind == "match":
            await self.pairs(action.get("pairs"), can_continue, batch=True)
        elif kind == "scroll":
            await self.scroll_action(action)
        else:
            target = self.get_target(action.get("target"))
            if kind == "choose":
                await self.choose(target, action.get("option"))
                return
            point = await self.control_point(target, scroll=True)
            await self.tab.click(*point)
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
                await self.tab.click(*point)
                await self.tab.mouse("mouseMoved", 0, 0)
                await current.verify_effect(image, "The two clicks produced no visible pairing. Inspect the selected category and try another method.",
                                            matching=True)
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
        return await self.control_point(options[0], scroll=True)

    async def click_choice(self, choice, can_continue):
        point = await self.choice_point(choice)
        if can_continue and not can_continue():
            return False
        await self.tab.click(*point)
        await self.tab.mouse("mouseMoved", 0, 0)
        return True

    def region_score(self, number, action):
        frame, _, index = self.regions[number]
        region = self.readings[frame][2]["scrollRegions"][index]
        available = region["position"] if action.get("direction") == "up" else region["remaining"]
        matching = self.readings[frame][2]["matching"]
        return available > 0, matching, region["choices"], available

    async def scroll_action(self, action):
        if action.get("direction") not in ("up", "down"):
            has_up = any(region["position"] > 0 for _, _, data in self.readings.values()
                         for region in data["scrollRegions"] if data["matching"])
            action = {**action, "direction": "up" if has_up else "down"}
        region = action.get("region")
        target = action.get("target")
        if type(target) is int and target in self.targets and region is None:
            await self.scroll(*await self.control_point(self.targets[target]), self.scroll_distance(action))
            return
        if type(region) is not int or region not in self.regions or not self.region_score(region, action)[0]:
            region = max(self.regions, key=lambda identifier: self.region_score(identifier, action), default=None)
        if region is not None and self.region_score(region, action)[0]:
            await self.scroll_region({**action, "region": region})
            return
        point = await self.position(action) if "x" in action and "y" in action else (
            VIEWPORT["width"] * 0.72, VIEWPORT["height"] / 2
        )
        await self.scroll(*point, self.scroll_distance(action))

    async def scroll_region(self, action):
        number = action.get("region")
        if type(number) is not int or number not in self.regions:
            raise InvalidAction("Use a scroll region ID from the current observation.")
        frame, root, index = self.regions[number]
        previous = await frame.call(root, """function (index, distance) {
            const el = this.scrollElements[index];
            if (!el.isConnected) return false;
            const before = el.scrollTop;
            el.scrollBy({top: distance, behavior: 'instant'});
            return el.scrollTop !== before;
        }""", index, self.scroll_distance(action))
        if not previous:
            raise NoVisibleEffect("This panel did not scroll. Choose another region or direction.")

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

    async def verify_selection(self, target):
        frame, root, index, control = target
        kind, state = control["kind"], control.get("state")
        if kind not in {"checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"} or state is None:
            return
        if kind in {"radio", "menuitemradio"} and state in (True, "true"):
            return
        for delay in (0, 0.15, 0.30):
            await asyncio.sleep(delay)
            with suppress(BrowserError):
                updated = await frame.call(root, """function (index) {
                    const el = this.elements[index].control;
                    if (!el.isConnected) return null;
                    return el.matches('input[type=checkbox],input[type=radio]') ? el.checked :
                        el.getAttribute('aria-checked');
                }""", index)
                if updated != state:
                    return
        if (await self.tab.frames()).get(frame.id) == frame:
            raise InvalidAction("The choice did not change after clicking. The site may have rejected the click.")

    @staticmethod
    def scroll_distance(action):
        direction = action.get("direction")
        if direction not in ("up", "down"):
            raise InvalidAction("The scroll direction must be 'up' or 'down'.")
        return 560 if direction == "down" else -560

    async def scroll(self, x, y, distance):
        await self.hit_frame(x, y)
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

    async def control_point(self, target, *, scroll=False):
        frame, root, index, _ = target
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
        x, y = point
        current = frame
        while current.parent:
            parent = self.frames[current.parent]
            owner = await parent.command("DOM.getFrameOwner", {"frameId": current.id})
            if scroll:
                await parent.command("DOM.scrollIntoViewIfNeeded", {"backendNodeId": owner["backendNodeId"]})
            node = await parent.command("DOM.resolveNode", {"backendNodeId": owner["backendNodeId"],
                                                           "objectGroup": self.group})
            left, top = await parent.call(node["object"]["objectId"], """function () {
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
                return frame
            node = await frame.command("DOM.describeNode", {"objectId": hit})
            frame = self.frames.get(node["node"].get("frameId"))
            x, y = x - target["x"], y - target["y"]
        raise InvalidAction("This point is outside the permitted quiz area.")

    async def drag(self, source, destination):
        x, y = await self.position(source)
        end_x, end_y = await self.position(destination)
        if abs(x - end_x) + abs(y - end_y) < 8:
            raise InvalidAction("The drag source and destination overlap.")
        await self.tab.drag(x, y, end_x, end_y)
        with suppress(BrowserError):
            await self.tab.mouse("mouseMoved", 0, 0)
