import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import replace
from importlib.metadata import version
import json
import logging
from math import ceil
import re
import threading
from urllib.parse import urlsplit
from uuid import uuid4

from . import config
from .ai_queue import AIQueue
from .chrome import BrowserError, BrowserSetupError, Chrome, DocumentChanged, VIEWPORT
from .driver import (AnswerBatch, BrowserIntervention, NeedUser, NoVisibleEffect, Observation,
                     PageChanged, picture_changed, readable_url)
from .login import fill_form, sign_in_origins
from .memory import CourseNotes, QuestionMemory
from .model import InvalidAction, LocalModel, ModelError


LOG = logging.getLogger(__name__)
FAST_RECOVERY_LIMIT = 2
DEEP_RECOVERY_LIMIT = 3
CHROME_RECOVERY_LIMIT = 4
AI_RETRY_SECONDS = 30
CONTEXT_RESET_ACTIONS = 150
SUBMISSION_GRACE_SECONDS = 6
RECOVERY_DELAYS = (5, 15, 30, 60)
SKIP_QUESTION = re.compile(
    r"^(?:skip(?: this)?(?: question)?|next(?: question)?|question suivante|suivante?|"
    r"passer(?: (?:cette|la) question)?|ignorer(?: (?:cette|la) question)?)\s*[›»→]?$", re.I)
QUIZ_CONFIRMATION = re.compile(r"\b(?:submit|submission|finish|soumettre|soumission|valider|envoyer|terminer)\b",
                               re.IGNORECASE)
SIGN_IN_MESSAGES = {
    "missing": "Save a username and password in the session settings first.",
    "site": "This tab uses a different sign-in site. Set its address under Edit session → Sign-in credentials.",
    "unreadable": "Windows could not read these credentials. Enter them again in the session settings.",
    "verification": "Complete the verification in Chrome, then continue automation.",
}


class Session:
    def __init__(self, mission, emit, ai_queue=None):
        self.mission = mission
        self.emit = emit
        self.ai_queue = ai_queue
        self.task = None
        self.inference = None
        self.lock = None
        self.gate = asyncio.Event()
        self.gate.set()
        self.input_lock = asyncio.Lock()
        self.context = None
        self.manual_mode = None
        self.manual_frame = None
        self.overview_until = 0
        self.revision = 0
        self.target = None
        self.seen_targets = set()
        self.checkpoint = mission.url
        self.draft_tab = None
        self.progress = None
        self.cookies = []

    def event(self, kind, value):
        self.emit(self.mission.id, kind, value)

    def show_pointer(self, x, y, gesture):
        LOG.info("[%s] Pointer %s at %.0f, %.0f", self.mission.id, gesture, x, y)
        self.event("pointer", {"x": x / VIEWPORT["width"], "y": y / VIEWPORT["height"], "gesture": gesture})

    async def open_browser(self):
        profile = config.DATA_DIR / "profils" / self.mission.id
        context = await Chrome.open(profile, headless=True)
        with suppress(BrowserError):
            product = await context.command("Browser.getVersion")
            self.event("log", f"Browser version · {product.get('product', 'Chrome')}")
        self.event("log", f"Browser Use {version('browser-use')} connected to Chrome · uBlock Origin Lite loaded.")
        return context

    async def active_page(self, context):
        tabs = await context.tabs()
        if not tabs:
            return None, tabs
        current = next((tab for tab in tabs if tab.target == self.target), tabs[-1])
        opened = [tab for tab in tabs if tab.target not in self.seen_targets]
        if opened:
            current = opened[-1]
        self.target = current.target
        self.seen_targets = {tab.target for tab in tabs}
        return current, tabs

    def set_manual(self, state, message=None):
        self.revision += 1
        self.manual_mode = state
        self.manual_frame = None
        self.event("browser", (None, None))
        self.event("countdown", None)
        if state:
            self.gate.clear()
            if self.inference is not None:
                self.inference.cancel()
            self.event("intervention", message)
            self.event("state", state)
        else:
            self.event("intervention", None)
            self.event("phase", "Checking the current question")
            self.event("state", "running")
            self.gate.set()

    def can_read_course(self, url):
        location = config.origin(url)
        return self.mission.allows(url) and (
            location == config.origin(self.mission.url) or location not in sign_in_origins(self.mission)
        )

    async def login(self, context, reason, *, automatic=False):
        if automatic and self.mission.login_secret:
            revision = self.revision
            completed, message = await self.auto_sign_in(context, revision)
            if completed or revision != self.revision:
                return
            reason = message or reason
        if self.lock is None:
            self.lock = asyncio.Event()
        self.set_manual("login", reason)
        self.event("log", reason)
        try:
            while context.running():
                try:
                    await asyncio.wait_for(self.lock.wait(), 0.5)
                except TimeoutError:
                    continue
                self.lock.clear()
                async with self.input_lock:
                    self.event("intervention", "Checking the open quiz before continuing…")
                    try:
                        await self.check_resume_page(context)
                    except BrowserIntervention as exc:
                        self.event("intervention", str(exc))
                    except (BrowserError, InvalidAction) as exc:
                        self.event("intervention", f"Chrome could not resume from this page. {exc}")
                    else:
                        self.set_manual(None)
                        self.event("log", "Continuing in the same Chrome tab.")
                        return
            raise NeedUser("Chrome closed while waiting for you to finish.")
        finally:
            self.lock = None

    async def check_resume_page(self, context):
        failures = 0
        failed_page = None
        for attempt in range(CHROME_RECOVERY_LIMIT + 1):
            page = None
            try:
                page, _ = await self.active_page(context)
                if page is None or not self.can_read_course(page.url):
                    raise BrowserIntervention("Open the quiz or return to an allowed course address before continuing.")
                await self.inspect_credentials(page)
                return
            except DocumentChanged:
                failures = 0
                if attempt == CHROME_RECOVERY_LIMIT:
                    raise
            except BrowserError:
                if attempt == CHROME_RECOVERY_LIMIT:
                    raise
                if page != failed_page:
                    failures = 0
                    failed_page = page
                failures += 1
                try:
                    await self.recover_chrome(context, failures, page, unreadable=True)
                except BrowserError as exc:
                    self.event("warning", str(exc))
            except InvalidAction:
                failures = 0
                if attempt == CHROME_RECOVERY_LIMIT:
                    raise
            await asyncio.sleep(0.25)

    async def recover_chrome(self, context, attempt, failed_page, *, unreadable):
        if attempt == 1:
            self.event("phase", "Reading the open quiz again")
            return False
        if attempt < CHROME_RECOVERY_LIMIT:
            reconnect = attempt > 2
            self.event("phase", "Recovering the Chrome connection")
            self.event("log", "Reconnecting Browser Use to Chrome." if reconnect else
                              "Refreshing Chrome’s debugging sessions.")
            await context.refresh_sessions(reconnect=reconnect)
            return False
        self.event("log", "Keeping the open quiz and its answers. Retrying in the same tab.")
        return False

    async def retry_page(self, context, page, revision, pending):
        """Only navigate an unchanged course tab with no work at risk."""
        if (not page or pending or self.draft_tab == page.target or not self.can_read_course(page.url)
                or revision != self.revision or (await self.active_page(context))[0] != page):
            return False
        current = Observation(page, self.mission)
        try:
            await current.read()
            if (current.has_selected_answer() or current.submission_feedback()
                    or any(opt["selected"] and opt["index"] for *_, control in current.targets.values()
                           for opt in control.get("options", []))):
                return False
        except (PageChanged, DocumentChanged):
            return False
        except BrowserError:
            # The renderer may still be unresponsive after reconnecting.
            if self.draft_tab is not None:
                return False
        finally:
            await current.close()
        if revision != self.revision or (await self.active_page(context))[0] != page:
            return False
        return await page.reload_for_recovery(lambda: revision == self.revision)

    def recovery_action(self, observation, action, unconfirmed):
        if action["action"] in {"wait", "scroll"}:
            return action
        if (action["action"] == "click" and not observation.submits_answer(action)
                and observation.get_target(action["target"])[-1]["kind"] in {"button", "a", "link"}):
            return action
        # A stale model may keep proposing Submit despite the pending journal.
        # Only substitute a single explicit navigation control on this screen.
        matches = [number for number, (*_, control) in observation.targets.items()
                   if control["visible"] and not control.get("disabled")
                   and control["kind"] in {"button", "a", "link"} and SKIP_QUESTION.fullmatch(control["label"])
                   and not observation.submits_answer({"action": "click", "target": number})]
        if len(matches) == 1:
            self.event("log", "Trying the site's skip or next-question control.")
            return {"action": "click", "target": matches[0]}
        if unconfirmed:
            raise InvalidAction("Submission unconfirmed. Inspect feedback or find a way to continue.")
        return action

    @staticmethod
    def action_count(action):
        if action["action"] == "batch":
            return len(action["actions"])
        if action["action"] == "match":
            return 2 * len(action["pairs"])
        return 2 if action["action"] == "pair" else 1

    async def confirm_submission(self, page, pending):
        if not pending or pending[:2] != (page.target, self.revision):
            return False
        if asyncio.get_running_loop().time() >= pending[2]:
            return False
        dialog, session = await page.pending_dialog()
        if not dialog or not self.can_read_course(dialog.get("url", "")):
            return False
        if dialog.get("type") != "confirm" or not QUIZ_CONFIRMATION.search(dialog.get("message", "")):
            return False
        if session is None:
            session = await page.chrome.session(page.target)
        await page.chrome.command("Page.handleJavaScriptDialog", {"accept": True}, session=session, timeout=2)
        self.event("log", "Confirmed the quiz submission in Chrome.")
        return True

    async def auto_sign_in(self, context, revision):
        page, _ = await self.active_page(context)
        allowed = sign_in_origins(self.mission)
        if page is None or config.origin(page.url) not in allowed:
            return False, None
        self.event("phase", "Signing in with saved credentials")
        self.event("log", "Trying saved sign-in in Chrome.")
        clock = asyncio.get_running_loop().time
        deadline = clock() + 6
        submitted = set()
        while clock() < deadline and context.running() and revision == self.revision:
            result = None
            async with self.input_lock:
                try:
                    page, _ = await self.active_page(context)
                    if page is None or revision != self.revision:
                        return False, None
                    location = config.origin(page.url)
                    if submitted and self.can_read_course(page.url):
                        try:
                            await self.inspect_credentials(page)
                        except BrowserIntervention:
                            pass
                        else:
                            self.event("log", "Signed in. Continuing the quiz in Chrome.")
                            return True, None
                    if location in allowed:
                        result = await fill_form(page, self.mission, submitted=submitted)
                except (InvalidAction, BrowserError):
                    pass
            if result in {"email", "password"}:
                submitted.add(result)
                deadline = clock() + 12
                self.event("log", f"Submitted the saved {result} on the sign-in site.")
            elif result in {"unreadable", "verification"}:
                return False, SIGN_IN_MESSAGES[result]
            elif result == "unsupported":
                return False, "The sign-in form needs your input in the Chrome panel."
            await asyncio.sleep(0.25)
        return False, "Automatic sign-in did not finish. Check the sign-in page in Chrome, then continue automation."

    async def inspect_credentials(self, page):
        observation = Observation(page, self.mission)
        try:
            await observation.read()
        finally:
            await observation.close()

    async def run(self, settings, manual):
        # A disconnected browser needs a new context. Ordinary quiz failures
        # stay in drive() so the profile, current tab and draft remain intact.
        attempt = 0
        try:
            while True:
                try:
                    await self.run_browser(settings, manual)
                    return
                except BrowserError as exc:
                    if manual:
                        self.event("error", str(exc))
                        self.event("state", "blocked")
                        return
                    delay = RECOVERY_DELAYS[min(attempt, len(RECOVERY_DELAYS) - 1)]
                    attempt += 1
                    self.event("warning", f"{exc} Reopening Chrome in {delay}s.")
                    self.event("state", "opening")
                    await self.timed_wait(delay, self.revision, f"Browser retry #{attempt}")
        except asyncio.CancelledError:
            self.event("state", "stopped")

    async def run_browser(self, settings, manual):
        if self.mission.reasoning:
            settings = replace(settings, reasoning=self.mission.reasoning)
        final_state = "idle"
        context = visual = None
        self.event("state", "opening")
        self.event("preview", None)
        mode = "Goal" if self.mission.mode == "goal" else "Auto"
        host = urlsplit(self.checkpoint).netloc
        self.event("log", f"Session starting · {mode} mode · {host} · "
                          f"{VIEWPORT['width']} × {VIEWPORT['height']}")
        try:
            try:
                context = self.context = await self.open_browser()
                self.target = None
                self.seen_targets.clear()
                await context.restore_cookies(self.cookies)
                page = await context.initial_tab()
                try:
                    status = await page.goto(self.checkpoint)
                except BrowserError:
                    if not manual:
                        raise
                    status = None
                visual = asyncio.create_task(self.preview(context))
                if manual:
                    await self.login(context, "Open the quiz in the Chrome panel and sign in if prompted.")
                    if settings.setup_error:
                        raise NeedUser(settings.setup_error)
                elif status in {401, 403}:
                    await self.login(context, f"The site returned HTTP {status}. Check access in the Chrome panel.",
                                     automatic=True)
                elif status in {408, 425, 429} or status and status >= 500:
                    raise BrowserError(f"The quiz site returned HTTP {status}.")
                elif status and status >= 400:
                    raise NeedUser(f"The quiz site returned HTTP {status}. Open Chrome to check the address.")
                else:
                    self.event("state", "running")
                self.event("ai", ("info", f"Model selected · {settings.model} · reasoning {settings.reasoning}"))
                async with LocalModel(settings, queue=self.ai_queue, owner=self.mission.id,
                                      log=lambda level, text: self.event("ai", (level, text)),
                                      turn=lambda value: self.event("turn", value)) as model:
                    await self.drive(context, model)
                final_state = "done"
                self.event("log", "Session completed.")
            finally:
                if visual is not None:
                    visual.cancel()
                    with suppress(asyncio.CancelledError):
                        await visual
                self.context = None
                if self.manual_mode:
                    self.event("browser", (None, None))
                self.manual_mode = self.manual_frame = None
                self.event("countdown", None)
                self.event("intervention", None)
                if context is not None:
                    with suppress(BrowserError):
                        if context.running() and self.mission.allows(self.checkpoint):
                            self.cookies = await context.cookies()
                    await context.close()
        except asyncio.CancelledError:
            final_state = "stopped"
            self.event("log", "Session stopped. The Chrome profile was saved.")
        except (NeedUser, ModelError, ValueError, BrowserSetupError) as exc:
            final_state = "blocked"
            self.event("error", str(exc))
        except BrowserError:
            final_state = "opening"
            raise
        except Exception:
            final_state = "blocked"
            LOG.exception("Unexpected failure in a Chrome session")
            self.event("error", "Unexpected error. See CQMaster.log in the local data folder.")
        finally:
            self.lock = None
            self.event("state", final_state)

    async def preview(self, context):
        previous = None
        clock = asyncio.get_running_loop().time
        while context.running():
            if self.manual_mode is None:
                if clock() >= self.overview_until or not self.target or self.input_lock.locked():
                    await asyncio.sleep(.2)
                    continue
                # Only capture the tab already chosen by automation. Observing the
                # overview must never switch tabs or change the model's snapshot.
                revision = self.revision
                with suppress(BrowserError):
                    page = next((tab for tab in await context.tabs() if tab.target == self.target), None)
                    if page and self.can_read_course(page.url):
                        image = await page.screenshot()
                        if (image and revision == self.revision and self.target == page.target
                                and clock() < self.overview_until):
                            self.event("preview", image)
                await asyncio.sleep(.4)
                continue
            with suppress(BrowserError):
                revision = self.revision
                page, _ = await self.active_page(context)
                if page:
                    document = await page.document_id()
                    image = await page.screenshot()
                    current, tabs = await self.active_page(context)
                    if (image and page == current and document == await page.document_id()
                            and revision == self.revision):
                        if self.manual_frame is None or self.manual_frame[:2] != (page, document):
                            self.manual_frame = page, document, uuid4().hex
                        metadata = {"token": self.manual_frame[2], "target": page.target,
                                    "tabs": [{"id": tab.target, "label": readable_url(tab.url)} for tab in tabs]}
                        if (metadata, image) != previous:
                            self.event("browser", (image, metadata))
                            previous = metadata, image
            await asyncio.sleep(.25)

    async def delay_submission(self, revision, seconds):
        clock = asyncio.get_running_loop().time
        deadline = clock() + seconds
        try:
            while revision == self.revision and (remaining := deadline - clock()) > 0:
                self.event("countdown", ceil(remaining))
                await asyncio.sleep(min(remaining, 1))
        finally:
            self.event("countdown", None)

    async def interact(self, token, action):
        async with self.input_lock:
            frame = self.manual_frame
            if not self.context or not self.manual_mode or not frame or frame[2] != token:
                return {"error": "Take control of Chrome before interacting."}
            page, tabs = await self.active_page(self.context)
            if page != frame[0] or await page.document_id() != frame[1]:
                return {"error": "The Chrome tab changed. Wait for the current page."}
            command = action["type"]
            if command == "credentials":
                result = await fill_form(page, self.mission)
                if result not in {"email", "password"}:
                    return {"error": SIGN_IN_MESSAGES.get(result, "No supported sign-in form was found on this page.")}
                self.event("log", "Saved sign-in fields filled in Chrome. Submit this step to continue.")
            elif command == "tab":
                target = next((tab for tab in tabs if tab.target == action.get("target")), None)
                if target is not None:
                    await target.command("Page.bringToFront")
                    self.target = target.target
            elif command in {"back", "forward"}:
                await page.history(-1 if command == "back" else 1)
            elif command == "reload":
                await page.command("Page.reload")
            elif command == "home":
                await page.command("Page.navigate", {"url": self.mission.url})
            elif command == "key":
                await page.key(action["key"], action["code"], action["modifiers"])
            elif command == "paste":
                await page.command("Input.insertText", {"text": action["text"]})
            else:
                x, y = action["x"] * VIEWPORT["width"], action["y"] * VIEWPORT["height"]
                if command == "wheel":
                    await page.mouse("mouseWheel", x, y, deltaX=action["deltaX"], deltaY=action["deltaY"])
                elif command == "drag":
                    await page.drag(x, y, action["endX"] * VIEWPORT["width"], action["endY"] * VIEWPORT["height"])
                else:
                    await page.click(x, y)
            return {}

    async def await_decision(self, decision, observation, revision):
        # Drop stale work during generation or while waiting for an inference slot.
        task = self.inference = asyncio.create_task(decision)
        try:
            while not task.done() and revision == self.revision:
                await asyncio.wait({task}, timeout=2)
                if not task.done() and revision == self.revision and await observation.changed():
                    raise PageChanged("Page changed during inference. Canceling the stale request.")
            if revision != self.revision:
                raise PageChanged("Control changed during analysis.")
            return task.result()
        finally:
            self.inference = None
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def timed_wait(self, seconds, revision, label="Waiting on this page"):
        clock = asyncio.get_running_loop().time
        deadline = clock() + seconds
        previous = None
        while revision == self.revision:
            left = deadline - clock()
            if left <= 0:
                return
            if previous != ceil(left):
                previous = ceil(left)
                self.event("phase", f"{label} · {previous // 60}:{previous % 60:02d}")
            await asyncio.sleep(min(.25, left))
        raise PageChanged("Manual control interrupted the wait.")

    async def apply_choices(self, context, page, batch, revision):
        """Return the verified final snapshot and optional click for the normal submission path."""
        count = len(batch.actions)
        choices = count - int(batch.submit)
        for index in range(choices + 1):
            if revision != self.revision:
                raise PageChanged("Manual control interrupted the batch.")
            if index == choices and batch.submit:
                # The last model screenshot predates the choices. Show the user
                # what is about to be sent during the configured countdown.
                with suppress(BrowserError):
                    image = await page.screenshot()
                    if image and revision == self.revision:
                        self.event("preview", image)
                await self.delay_submission(revision, self.mission.batch_delay)
            for delay in (0, .15, .30, .50, .75):
                if delay:
                    await asyncio.sleep(delay)
                if revision != self.revision:
                    raise PageChanged("Manual control interrupted the batch.")
                current = Observation(page, self.mission, self.show_pointer)
                keep = False
                try:
                    await current.read()
                    if (await self.active_page(context))[0] != page or revision != self.revision:
                        raise PageChanged("Control or tab changed during the batch.")
                    item = batch.resolve(current, index)
                    if item and current.get_target(item["target"])[-1].get("disabled"):
                        continue
                    if index == choices:
                        keep = True
                        return current, item
                    async with self.input_lock:
                        if revision != self.revision:
                            raise PageChanged("Manual control interrupted the batch.")
                        self.event("phase", f"Selecting answers · {index + 1}/{count}")
                        await current.act(item, lambda: revision == self.revision)
                    break
                finally:
                    if not keep:
                        await current.close()
            else:
                raise InvalidAction("The submit button is still disabled. Check the remaining choices.")

    async def drive(self, context, model):
        memory = QuestionMemory(self.mission)
        notes = CourseNotes(self.mission)
        self.event("lessons", len(notes.entries))
        pending_key = None
        pending_since = None
        uncertain_key = None
        history = deque(maxlen=12)
        repeat = deque(maxlen=24)
        attempts = deque(maxlen=6)
        failed_gestures = deque(maxlen=12)
        rejected_drags = deque(maxlen=12)
        reviewed = deque(maxlen=24)
        deliberated = deque(maxlen=24)
        actions_since_reset = 0

        def reset_context():
            nonlocal actions_since_reset
            for entries in (history, repeat, attempts, failed_gestures, rejected_drags, reviewed, deliberated):
                entries.clear()
            memory.reset_context()
            actions_since_reset = 0

        recovery_cycles = 0
        failures = 0
        read_failures = action_failures = 0
        failed_read_page = None
        retry_note = ""
        review_request = None
        feedback_pending = None
        submission_pending = None
        clock = asyncio.get_running_loop().time
        step_limit = self.mission.max_steps
        goal_mode = self.mission.mode == "goal"
        reasoning = model.settings.reasoning
        ai_failures = 0
        step = 1
        while goal_mode or step <= step_limit or pending_key:
            await self.gate.wait()
            revision = self.revision
            if actions_since_reset >= CONTEXT_RESET_ACTIONS:
                self.event("log", f"Refreshing AI context after {actions_since_reset} actions.")
                reset_context()
            page = observation = None
            intervention = None
            action = review = None
            screen = fingerprint = None
            matching = False
            recovering = retry_cycle = False
            unconfirmed = False
            reading = True
            technical_attempt = 0
            sign_in = False
            try:
                page, _ = await self.active_page(context)
                for _ in range(12):
                    if page is not None and page.url != "about:blank":
                        break
                    await asyncio.sleep(0.25)
                    page, _ = await self.active_page(context)
                if revision != self.revision:
                    continue
                if page is None:
                    raise BrowserError("The quiz tab was closed.")
                if not self.can_read_course(page.url):
                    await self.login(context, "Chrome left the quiz site. Complete any sign-in, then return to the quiz.",
                                     automatic=True)
                    continue
                reading = False
                if await self.confirm_submission(page, submission_pending):
                    submission_pending = None
                observation = Observation(page, self.mission, self.show_pointer)
                self.event("phase", "Reading the page")
                reading = True
                started = clock()
                frames = await observation.read()
                LOG.info("[%s] DOM read %.0f ms", self.mission.id, (clock() - started) * 1000)
                self.checkpoint = page.url
                self.event("step", (step, step_limit))
                started = clock()
                image = await page.screenshot()
                LOG.info("[%s] screenshot %.0f ms", self.mission.id, (clock() - started) * 1000)
                if not image:
                    raise BrowserError("The question screenshot is unavailable. Retrying.")
                illustrations = await observation.illustrations()
                if (await self.active_page(context))[0] != page or await observation.changed():
                    raise PageChanged("The page changed while taking the screenshot.")
                if revision != self.revision:
                    continue
                if read_failures:
                    self.event("log", "Chrome recovered · read the current quiz tab.")
                    read_failures = 0
                reading = False
                key = observation.question_key(illustrations)
                if revision and getattr(self, "reported_revision", None) != revision:
                    self.reported_revision = revision
                    self.event("log", "Current quiz verified · " + next(
                        (h for _, _, data in reversed(observation.readings.values()) for h in data["headings"]),
                        "page controls ready"))
                feedback_now = observation.submission_feedback()
                if pending_key:
                    record = memory.records[pending_key][-1]
                    signals = sorted(feedback_now - set(record.get("baseline", [])))
                    same_number = record.get("question") and record["question"] == observation.active_question()
                    if signals or key != pending_key and (key or feedback_now) and not same_number:
                        if signals or uncertain_key != pending_key:
                            memory.record(pending_key, {"status": "observed", "feedback": signals,
                                                        "nextQuestion": key != pending_key})
                            elapsed = (clock() - pending_since) * 1000
                            self.event("log", f"Submission effect observed after {elapsed:.0f} ms.")
                        else:
                            self.event("log", "Moved on without confirmation. The previous answer remains unverified.")
                        pending_key = uncertain_key = None
                        self.draft_tab = None
                    elif clock() - pending_since < SUBMISSION_GRACE_SECONDS:
                        await asyncio.sleep(.25)
                        continue
                    else:
                        key = pending_key
                records = memory.records.get(key, [])
                if records and records[-1].get("status") == "pending":
                    signals = sorted(feedback_now - set(records[-1].get("baseline", [])))
                    if signals:
                        memory.record(key, {"status": "observed", "feedback": signals})
                        pending_key = None
                        self.draft_tab = None
                    else:
                        unconfirmed = True
                        uncertain_key = key
                        submission_pending = None
                        if not pending_key:
                            pending_key = key
                            pending_since = clock() - SUBMISSION_GRACE_SECONDS
                        self.event("warning", "Submission unconfirmed. Checking feedback and ways to move on.")
                if not goal_mode and step > step_limit and not unconfirmed:
                    break
                self.event("preview", image)
                goal = self.mission.goal or config.GOALS[self.mission.mode]
                screen = self.signature(frames)
                matching = any(zone.get("interaction") for zone in frames)
                feedback = observation.incorrect_feedback()
                review = review_request[2:] if review_request and review_request[:2] == (revision, screen) else None
                if feedback_pending:
                    feedback_revision, deadline, baseline = feedback_pending
                    if feedback_revision != revision or clock() >= deadline:
                        feedback_pending = None
                    elif feedback - baseline:
                        review = ("xhigh", {"reason": "The quiz reported an incorrect answer.",
                                            "feedback": sorted(feedback - baseline)[:4]})
                        feedback_pending = None
                    else:
                        feedback_pending = (revision, deadline, baseline & feedback)
                recovering = (unconfirmed or recovery_cycles > 0 or failures >= FAST_RECOVERY_LIMIT
                              or (not goal_mode and step == step_limit and failures > 0))
                effort = reasoning
                if recovering:
                    effort = "xhigh"
                elif effort == "auto":
                    effort = "low" if observation.has_question() else "none"
                    if review:
                        effort = review[0]
                subject = observation.active_question()
                if unconfirmed:
                    phase = "Checking the submission and looking for the next question"
                elif review:
                    phase = "Reviewing the proposed answer"
                elif recovering:
                    phase = "Checking other available actions"
                elif subject:
                    phase = f"Analyzing {subject}"
                elif observation.has_question():
                    phase = "Checking the question and choices"
                else:
                    phase = "Reading the lesson and planning the next action"
                self.event("phase", phase)
                if review:
                    self.event("log", f"{review[1]['reason']} · requesting {effort} reasoning.")
                elif recovering:
                    self.event("log", f"Repeated actions made no progress · requesting {effort} reasoning.")
                drag_rejected = screen in rejected_drags
                context_data = {"mode": self.mission.mode, "goal": goal, "recentHistory": list(history), "areas": frames}
                context_data["batchSubmitDelaySeconds"] = self.mission.batch_delay
                if goal_mode and not pending_key:
                    readings = [data for _, _, data in observation.readings.values()]
                    query = []
                    for data in readings:
                        choices = [item["label"] for item in data["controls"] if item["visible"]
                                   and item["kind"] in {"radio", "checkbox", "option", "select"}]
                        if choices or data["matching"] or data["activeQuestion"]:
                            query.extend(data["prompt"][-6:] or [data["text"][:900]])
                            query.extend(choices)
                    if query:
                        if matches := notes.relevant(" ".join(query)):
                            context_data["courseNotes"] = matches
                            self.event("log", f"Consulting {len(matches)} relevant lesson excerpts.")
                    elif notes.remember(row for data in readings for row in data["excerpts"]):
                        self.event("lessons", len(notes.entries))
                if recent := memory.recent(key):
                    context_data["questionMemory"] = recent
                if unconfirmed:
                    context_data["unconfirmedSubmission"] = {
                        "selected": records[-1].get("selected", []),
                        "instruction": "Do not resubmit. Verify feedback or move to the next question if possible.",
                    }
                if review:
                    context_data["answerReview"] = review[1]
                if goal_mode and self.progress:
                    context_data["progressEstimate"] = self.progress
                if recovering or failures or drag_rejected:
                    context_data["recovery"] = {"attempts": list(attempts), "try": self.recovery_hint(
                        failures, matching, drag_rejected,
                    )}
                review_request = None
                started = clock()
                decision = model.decide(context_data, image, retry_note, step=step, effort=effort,
                                        illustrations=illustrations)
                action = await self.await_decision(decision, observation, revision)
                if ai_failures:
                    self.event("ai", ("success", f"AI recovered after {ai_failures} failed request(s)."))
                    ai_failures = 0
                LOG.info("[%s] AI decision %.0f ms action=%s", self.mission.id,
                         (clock() - started) * 1000, action["action"])
                await self.gate.wait()
                if revision != self.revision:
                    continue
                if (await self.active_page(context))[0] != page or await observation.changed():
                    raise PageChanged("The question changed during analysis. Reading it again.")
                if unconfirmed or (action["action"] == "blocked" and recovering and observation.has_question()):
                    action = self.recovery_action(observation, action, unconfirmed)
                if action["action"] in {"click", "choose"}:
                    control = observation.get_target(action.get("target"))[-1]
                    if control.get("disabled"):
                        raise InvalidAction("This control is disabled. Check the visible prerequisites.")
                action = observation.resolve_submission(action)
                kind = action["action"]
                progress = action.get("progress")
                note = action.get("note")
                note = " ".join(note.split())[:220] if isinstance(note, str) else ""
                if kind == "blocked":
                    reason = f" Obstacle reported: {note}" if note else ""
                    if not recovering:
                        failures = FAST_RECOVERY_LIMIT - 1
                    raise InvalidAction("The quiz is still open. Inspect the visible controls and try a different method." + reason)
                if kind == "done":
                    evidence = action.get("evidence")
                    if not observation.has_evidence(evidence):
                        raise InvalidAction("Completion evidence must quote exact text from the current page.")
                    if goal_mode:
                        self.set_progress(100, " ".join(evidence.split())[:200])
                    self.event("note", "Goal verified · " + " ".join(evidence.split())[:200])
                    return
                answer = not unconfirmed and observation.is_answer_action(action)
                batch = AnswerBatch(observation, action["actions"]) if kind == "batch" else None
                submit = batch.submit if batch else observation.submits_answer(action)
                question = (revision, screen)
                if answer and effort == "xhigh":
                    deliberated.append(question)
                elif answer and reasoning == "auto":
                    needs_review = action.get("needs_review") is True and screen not in reviewed
                    before_submit = (not batch and not goal_mode and submit and question not in deliberated
                                     and observation.has_selected_answer())
                    if before_submit or needs_review or effort == "none":
                        self.event("log", f"Step {step} · proposal held for review before any browser input.")
                        level = "xhigh" if before_submit or needs_review else "low"
                        reason = ("Recheck the question and selected answer before submitting." if before_submit else
                                  "The model flagged an uncertain answer." if needs_review else
                                  "A quiz answer needs a reasoning pass.")
                        proposal = self.action_fields(action)
                        if controls := observation.action_choices(action):
                            proposal["controls"] = controls
                        if isinstance(action.get("answer"), str):
                            proposal["answer"] = action["answer"][:250]
                        review_request = (revision, screen, level, {"reason": reason, "proposal": proposal})
                        if needs_review:
                            reviewed.append(screen)
                        step += 1
                        continue
                if kind == "drag":
                    pair = observation.matching_ids(action)
                    if pair:
                        kind = "pair"
                        action = {"action": kind, "source": pair[0], "destination": pair[1]}
                        note = ""
                        self.event("log", "Matching exercise · selecting a category and its possibility.")
                    elif drag_rejected:
                        raise InvalidAction(self.recovery_hint(failures, matching, True))
                if kind == "wait" and "seconds" in action:
                    fingerprint = self.signature(frames, {"action": "wait"})
                    if repeat.count(fingerprint) >= 2:
                        raise InvalidAction("Already waited twice on this screen. Check playback or try another action.")
                    await observation.close()
                    observation = None
                    seconds = action["seconds"]
                    self.event("log", f"Staying on the page for {seconds}s before checking again.")
                    await self.timed_wait(seconds, revision)
                    repeat.append(fingerprint)
                    history.append({"action": "wait", "seconds": seconds, "note": note,
                                    "observedResult": "Time elapsed. Verify completion on the current page."})
                    failures = action_failures = 0
                    retry_note = ""
                    attempts.clear()
                    actions_since_reset += 1
                    step += 1
                    continue
                fingerprint = self.signature(frames, action)
                if fingerprint in failed_gestures or repeat.count(fingerprint) >= 2:
                    raise InvalidAction("This action already produced no progress on this screen. Choose a different action.")
                started = clock()
                choices = observation.action_choices(action)
                dispatch_action = action
                scroll_result = None
                if batch:
                    self.event("log", f"Step {step} · applying {len(batch.actions)} actions from one AI response.")
                    feedback_pending = (revision, clock() + 8, feedback)
                    self.draft_tab = page.target
                    original = observation
                    observation, dispatch_action = await self.apply_choices(context, page, batch, revision)
                    await original.close()
                    feedback_now = observation.submission_feedback()
                delayed = self.mission.answer_delay and submit and not batch
                if delayed:
                    await self.delay_submission(revision, self.mission.answer_delay)
                async with self.input_lock:
                    if revision != self.revision:
                        continue
                    if delayed and ((await self.active_page(context))[0] != page or await observation.changed()):
                        raise PageChanged("The question changed before validation. Reading it again.")
                    if kind in {"point", "drag"}:
                        current_image = await page.screenshot()
                        if not current_image or picture_changed(image, current_image):
                            raise InvalidAction("The question layout changed. Use the current screenshot for the gesture.")
                    if revision != self.revision:
                        continue
                    repeat.append(fingerprint)
                    if batch:
                        self.event("phase", (f"Submitting answer · {len(batch.actions)}/{len(batch.actions)}"
                                             if submit else "Selections verified"))
                    else:
                        self.event("phase", {"drag": "Dragging", "pair": "Matching the choices",
                                            "match": "Matching the choices"}.get(kind, "Applying the action"))
                    if answer:
                        feedback_pending = (revision, clock() + 8, feedback)
                        if not submit:
                            self.draft_tab = page.target
                    LOG.info("[%s] question=%s action=%s choices=%s selected=%s", self.mission.id, key, kind,
                             choices, observation.selected_choices())

                    def begin_submission():
                        nonlocal pending_key, pending_since, submission_pending
                        if revision != self.revision:
                            raise PageChanged("Control changed before submission.")
                        pending_key = key
                        pending_since = clock()
                        memory.record(key, {"status": "pending", "baseline": sorted(feedback_now),
                                            "selected": observation.selected_choices(),
                                            "question": observation.active_question()})
                        submission_pending = (page.target, revision, clock() + 15)

                    if submit:
                        dispatch = asyncio.create_task(observation.act(dispatch_action, lambda: revision == self.revision,
                                                                       before_click=begin_submission))
                        try:
                            while not dispatch.done():
                                await asyncio.wait({dispatch}, timeout=.15)
                                if submission_pending and not dispatch.done() and await self.confirm_submission(page, submission_pending):
                                    submission_pending = None
                            await dispatch
                        finally:
                            if not dispatch.done():
                                dispatch.cancel()
                                await asyncio.gather(dispatch, return_exceptions=True)
                    elif not batch:
                        scroll_result = await observation.act(action, lambda: revision == self.revision)
                    LOG.info("[%s] browser action %s %.0f ms question=%s target=%s", self.mission.id, kind,
                             (clock() - started) * 1000, key, (dispatch_action or {}).get("target"))
                    if answer and not submit and kind != "drag":
                        memory.record(key, {"action": kind, "choices": choices})
                    if submit and revision == self.revision and await self.confirm_submission(page, submission_pending):
                        submission_pending = None
                if revision != self.revision:
                    continue
                if goal_mode:
                    self.update_progress(progress)
                result = {"action": kind, "page": frames[0]["title"], "note": note}
                if kind == "drag":
                    self.event("phase", "Checking the drop")
                    await observation.verify_effect(current_image, "The drag produced no visible change.")
                    if revision != self.revision:
                        continue
                    memory.record(key, {"action": kind, "choices": choices})
                    result["observedResult"] = "The page changed after the drop. Check the placement and site feedback."
                    self.event("log", "Drag and drop · visible change verified.")
                elif kind in {"match", "pair"}:
                    result["observedResult"] = "The page changed after the matching selections."
                    self.event("log", "Pair selection · visible change verified.")
                elif kind == "wait":
                    if not await observation.changed():
                        raise NoVisibleEffect("No visible progress. Choose a different action or scroll region.")
                elif kind == "scroll":
                    if scroll_result:
                        self.event("log", scroll_result)
                        result["observedResult"] = scroll_result
                    else:
                        await observation.verify_effect(image, "This panel did not scroll. Choose another region or direction.")
                elif kind == "click" and observation.matching_target(action):
                    await observation.tab.mouse("mouseMoved", 0, 0)
                    await observation.verify_effect(image, "The matching choice showed no visible response.")
                    if revision != self.revision:
                        continue
                if not submit:
                    history.append(result)
                if note:
                    self.event("note", note)
                actions_since_reset += self.action_count(action)
                recovery_cycles = 0
                failures = 0
                action_failures = 0
                retry_note = ""
                attempts.clear()
            except BrowserIntervention as exc:
                intervention = str(exc)
                sign_in = True
            except (PageChanged, DocumentChanged) as exc:
                self.event("warning", str(exc))
                failures = 0
                action_failures = 0
                attempts.clear()
                retry_note = ""
                await asyncio.sleep(.35)
                continue
            except ModelError as exc:
                if revision != self.revision:
                    continue
                ai_failures += 1
                self.event("ai", ("warning", f"{exc} Retry #{ai_failures} in {AI_RETRY_SECONDS}s."))
                # The queue slot is already free. Release the old page snapshot and
                # retry the same step from a fresh read, never replay a browser action.
                if review:
                    review_request = (revision, screen, *review)
                deadline = clock() + AI_RETRY_SECONDS
                await observation.close()
                observation = None
                try:
                    await self.timed_wait(deadline - clock(), revision, f"AI retry #{ai_failures}")
                except PageChanged:
                    ai_failures = 0
                continue
            except BrowserError as exc:
                if revision != self.revision:
                    continue
                if not context.running():
                    raise
                if reading:
                    if page != failed_read_page:
                        read_failures = 0
                        failed_read_page = page
                    read_failures += 1
                    technical_attempt = read_failures
                else:
                    action_failures += 1
                    technical_attempt = action_failures
                LOG.warning("[%s] Chrome %s failed (attempt %s): %s", self.mission.id, "read" if reading else "interaction",
                            technical_attempt, exc)
                self.event("warning", str(exc))
            except InvalidAction as exc:
                if revision != self.revision:
                    continue
                failures += 1
                retry_note = str(exc)
                if isinstance(exc, NoVisibleEffect):
                    failed_gestures.append(fingerprint)
                    if action and action["action"] == "drag" and (matching or not observation.native_drag(action)):
                        rejected_drags.append(screen)
                if action:
                    attempted = self.action_fields(action)
                    attempted["result"] = retry_note
                    attempts.append(attempted)
                self.event("warning", retry_note)
                retry_cycle = failures >= FAST_RECOVERY_LIMIT + DEEP_RECOVERY_LIMIT
                if not retry_cycle:
                    await asyncio.sleep(.35)
                    if goal_mode:
                        step += 1
                    continue
            finally:
                if observation is not None:
                    await observation.close()
            if technical_attempt and revision == self.revision:
                if technical_attempt <= CHROME_RECOVERY_LIMIT:
                    try:
                        async with self.input_lock:
                            if revision != self.revision:
                                continue
                            if page is not None and await self.confirm_submission(page, submission_pending):
                                submission_pending = None
                            else:
                                await self.recover_chrome(context, technical_attempt, page, unreadable=reading)
                    except BrowserIntervention as exc:
                        intervention = str(exc)
                    except BrowserError as exc:
                        self.event("warning", str(exc))
                    if intervention is None:
                        await asyncio.sleep(0.5 * technical_attempt)
                        continue
                else:
                    retry_cycle = True
            if retry_cycle and revision == self.revision:
                recovery_cycles += 1
                delay = RECOVERY_DELAYS[min(recovery_cycles - 1, len(RECOVERY_DELAYS) - 1)]
                reset_context()
                review_request = None
                retry_note = ""
                failures = read_failures = action_failures = 0
                self.event("warning", f"Recovery #{recovery_cycles} · fresh context and xhigh reasoning in {delay}s.")
                try:
                    await self.timed_wait(delay, revision, f"Recovery #{recovery_cycles}")
                    async with self.input_lock:
                        if revision != self.revision:
                            continue
                        if page is None and not (await context.tabs()):
                            raise BrowserError("The quiz tab is no longer available.")
                        reloaded = await self.retry_page(context, page, revision, pending_key)
                        self.event("log", "Reloaded the quiz tab." if reloaded else
                                   "Retrying in place to preserve the open quiz.")
                except BrowserIntervention as exc:
                    intervention = str(exc)
                    sign_in = True
                except (InvalidAction, BrowserError) as exc:
                    if not context.running() or page is None:
                        raise BrowserError("The browser session must be reopened.") from exc
                    self.event("warning", str(exc))
                if not intervention:
                    continue
            if intervention:
                if revision == self.revision:
                    await self.login(context, intervention, automatic=sign_in)
                    failures = 0
                    read_failures = action_failures = 0
                    retry_note = ""
                    repeat.clear()
                    attempts.clear()
                    failed_gestures.clear()
                    rejected_drags.clear()
                continue
            if revision != self.revision:
                continue
            step += 1
            await asyncio.sleep(0.35)
        raise NeedUser("Step limit reached. The session can resume from its last screen.")

    def set_progress(self, percent, basis):
        estimate = {"percent": percent, "basis": basis}
        if self.progress != estimate:
            self.progress = estimate
            self.event("progress", estimate)

    def update_progress(self, estimate):
        if not isinstance(estimate, dict):
            return
        percent, basis = estimate.get("percent"), estimate.get("basis")
        if type(percent) is int and 0 <= percent < 100 and isinstance(basis, str) and basis.strip():
            self.set_progress(percent, " ".join(basis.split())[:180])

    @staticmethod
    def recovery_hint(failures, matching, drag_rejected):
        if drag_rejected and matching:
            return "Use pair or click/select the category, observe, then click the corresponding possibility. Drag had no effect."
        if drag_rejected:
            return "Drag had no effect here. Try a click on the visible control or inspect another part of the current question."
        if failures >= FAST_RECOVERY_LIMIT:
            return ("Change strategy. Inspect the quiz panel and try a different interaction. "
                    "If this question cannot be answered, use a visible Skip or Next question control.")
        return "Re-read the latest screen and try an action that addresses the previous failure."

    @staticmethod
    def action_fields(action):
        return {key: action[key] for key in ("action", "target", "option", "direction", "region", "x", "y",
                                             "source", "destination", "pairs", "actions") if key in action}

    @classmethod
    def signature(cls, frames, action=None):
        snapshot = []
        for zone in frames:
            text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", "<time>", zone["text"])
            identified = [item["label"] for item in zone["controls"] if item.get("matchSide")]
            if action is None:
                snapshot.append((zone["page"], zone["title"], text[:4500], sorted(identified)))
            else:
                states = [(item["label"], item.get("state"), item["visible"],
                           [opt["selected"] for opt in item.get("options", [])]) for item in zone["controls"]]
                snapshot.append((zone["page"], zone["scroll"], zone.get("scrollRegions"), text[:4500], states))
        return json.dumps([snapshot, cls.action_fields(action) if action else None], ensure_ascii=False, sort_keys=True)


class Runtime:
    def __init__(self, emit, parallel_requests=1):
        self.emit = emit
        self.loop = asyncio.new_event_loop()
        self.sessions = {}
        self.ai_queue = AIQueue(parallel_requests, lambda snapshot: self.emit(None, "queue", snapshot))
        self.thread = threading.Thread(target=self.loop.run_forever, name="CQMaster Chrome", daemon=True)
        self.thread.start()

    def dispatch(self, command, *args):
        self.loop.call_soon_threadsafe(command, *args)

    def start(self, mission, settings, manual=False):
        self.dispatch(self._start, replace(mission), replace(settings), manual)

    def set_parallel_requests(self, limit):
        self.dispatch(self.ai_queue.set_limit, limit)

    def watch_previews(self, visible):
        # A short lease stops captures even if the desktop view disappears.
        def update():
            deadline = self.loop.time() + 2
            for key, session in self.sessions.items():
                session.overview_until = deadline if key in visible else 0
        self.dispatch(update)

    async def discover(self, settings):
        def log(level, text):
            self.emit(None, "ai", (level, text))

        try:
            async with LocalModel(settings, queue=self.ai_queue, log=log) as model:
                return await model.list_models()
        except ModelError as exc:
            log("error", str(exc))
            raise

    def _start(self, mission, settings, manual):
        session = self.sessions.get(mission.id)
        if session and session.task and not session.task.done():
            return
        if session is None:
            session = Session(mission, self.emit, self.ai_queue)
            self.sessions[mission.id] = session
        elif session.mission != mission:
            if session.mission.url != mission.url or not mission.allows(session.checkpoint):
                session.checkpoint = mission.url
            if (session.mission.mode, session.mission.url, session.mission.goal) != (mission.mode, mission.url, mission.goal):
                session.progress = None
            session.mission = mission
        session.gate.set()
        session.lock = asyncio.Event() if manual else None
        session.task = self.loop.create_task(session.run(settings, manual))
        session.task.add_done_callback(lambda task: session.event("state", "stopped") if task.cancelled() else None)

    def control(self, mission_id, command):
        self.dispatch(self._control, mission_id, command)

    def forget(self, mission_id):
        self.dispatch(self.sessions.pop, mission_id, None)

    def browser_input(self, mission_id, token, action):
        return asyncio.run_coroutine_threadsafe(self._browser_input(mission_id, token, action), self.loop)

    async def _browser_input(self, mission_id, token, action):
        session = self.sessions.get(mission_id)
        if session is None:
            return {"error": "Open the session in Chrome first."}
        try:
            return await session.interact(token, action)
        except BrowserError:
            return {"error": "Chrome could not apply the input. Wait for the page and try again."}

    @staticmethod
    async def _resume(session):
        async with session.input_lock:
            if session.manual_mode == "paused" and session.task and not session.task.cancelling():
                session.set_manual(None)
                session.event("log", "Automation resumed in the same Chrome tab.")

    def _control(self, mission_id, command):
        session = self.sessions.get(mission_id)
        if session is None or session.task is None or session.task.done():
            return
        if command == "lock" and session.manual_mode == "login" and session.lock is not None:
            session.lock.set()
        if command == "pause" and session.context and session.manual_mode is None:
            session.set_manual("paused", "You control Chrome. Select Resume AI when ready.")
            session.event("log", "Automation paused for manual browser control.")
        if command == "resume" and session.manual_mode == "paused":
            self.loop.create_task(self._resume(session))
        if command == "stop" and not session.task.cancelling():
            session.event("log", "Stop requested.")
            session.task.cancel()

    async def _shutdown(self):
        active = [session.task for session in self.sessions.values()
                  if session.task is not None and not session.task.done()]
        for task in active:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        remaining = asyncio.all_tasks() - {asyncio.current_task()}
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)

    def shutdown(self):
        return asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
