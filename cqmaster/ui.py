import asyncio
import base64
from collections import defaultdict, deque
from concurrent.futures import CancelledError, TimeoutError
import ctypes
import hashlib
from dataclasses import asdict, replace
from datetime import datetime
import logging
import os
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path
import shutil
from threading import RLock
from time import monotonic
from urllib.parse import urlsplit

import webview
from pywintypes import error as WindowsError

from .config import (
    DATA_DIR, GOALS, HOSTED_PROVIDERS, LOCAL_PROVIDERS, MAX_ANSWER_DELAY, REASONING_MODES, SESSION_REASONING_MODES,
    Mission, Settings, load_config, origin, save_config, web_url,
)
from .login import default_sign_in, protect
from .memory import CourseNotes
from .model import ModelError
from .runtime import Runtime


BUSY = {"opening", "login", "running", "paused", "stopping"}
VERSION = "2.4.0"
ASSETS = Path(__file__).with_name("desktop")
ACTIVITY = logging.getLogger("cqmaster.activity")
ACTIVITY.setLevel(logging.INFO)


def valid_browser_input(action):
    if not isinstance(action, dict):
        return False
    command = action.get("type")
    if command in ("home", "back", "forward", "reload", "credentials"):
        return True
    if command == "tab":
        return isinstance(action.get("target"), str) and len(action["target"]) <= 64
    if command == "key":
        return (all(isinstance(action.get(name), str) and len(action[name]) <= 32 for name in ("key", "code"))
                and type(action.get("modifiers")) is int and 0 <= action["modifiers"] <= 15)
    if command == "paste":
        return isinstance(action.get("text"), str) and 0 < len(action["text"]) <= 8192
    if command not in ("click", "drag", "wheel"):
        return False
    coordinates = ("x", "y", "endX", "endY") if command == "drag" else ("x", "y")
    if not all(type(action.get(key)) in (int, float) and 0 <= action[key] < 1 for key in coordinates):
        return False
    return command != "wheel" or all(
        type(action.get(key)) in (int, float) and -2000 <= action[key] <= 2000 for key in ("deltaX", "deltaY")
    )


class Desktop:
    def __init__(self, build="source"):
        self._build = f"v{VERSION} · {build[:8]}"
        self._settings, self._missions = load_config()
        self._lock = RLock()
        self._states = defaultdict(lambda: "idle")
        self._logs = defaultdict(lambda: deque(maxlen=150))
        self._turns = defaultdict(lambda: deque(maxlen=12))
        self._steps = {}
        self._progress = {}
        self._images = {}
        self._phases = {}
        self._lessons = {}
        self._browser = {}
        self._countdown = {}
        self._pointers = defaultdict(lambda: deque(maxlen=12))
        self._pointer_id = 0
        self._intervention = {}
        self._ai_log = deque(maxlen=200)
        self._image_id = 0
        self._watching = False
        self._runtime = Runtime(self._event, self._settings.parallel_requests)

    def _event(self, session, kind, value):
        with self._lock:
            if kind in {"state", "phase", "step", "intervention", "progress"}:
                ACTIVITY.info("[%s] %s %s", session, kind, value)
            if kind == "state":
                self._states[session] = value
                if value != "running":
                    self._pointers.pop(session, None)
            elif kind == "turn":
                turns = self._turns[session]
                if turns and turns[-1]["step"] == value["step"]:
                    turns[-1] = value
                else:
                    turns.append(value)
            elif kind in {"log", "ai", "note", "warning", "error"}:
                level, message = value if kind == "ai" else (kind if kind in {"warning", "error"} else "info", value)
                area = "AI" if kind in {"ai", "note"} else "Session"
                row = {"time": datetime.now().strftime("%H:%M:%S"), "text": message,
                       "area": area, "level": level, "owner": session}
                if session is not None:
                    self._logs[session].append(row)
                if kind == "ai":
                    self._ai_log.append(row)
                count = {"warning": logging.WARNING, "error": logging.ERROR}
                ACTIVITY.log(count.get(level, logging.INFO), "[%s] [%s] %s", area, session or "Settings", message)
            elif kind == "queue":
                self._queue = value
            elif kind == "step":
                self._steps[session] = value
            elif kind == "progress":
                self._progress[session] = value
            elif kind == "phase":
                self._phases[session] = value
            elif kind == "lessons":
                self._lessons[session] = value
            elif kind == "countdown":
                self._countdown[session] = value
            elif kind == "intervention":
                self._intervention[session] = value
            elif kind == "pointer":
                self._pointer_id += 1
                self._pointers[session].append({**value, "id": self._pointer_id})
            elif kind in {"preview", "browser"}:
                if kind == "browser":
                    value, self._browser[session] = value
                if self._images.get(session, (0, None))[1] == value:
                    return
                self._image_id += 1
                self._images[session] = (self._image_id, value)

    def state(self, selected, image_id, activity=False, show_turns=False, visible=None):
        versions = visible if isinstance(visible, dict) else {}
        frames = {}
        with self._lock:
            if versions or self._watching:
                self._runtime.watch_previews(set(versions))
                self._watching = bool(versions)
            sessions = []
            for mission in self._missions:
                status = self._states[mission.id]
                if mission.id in versions and status in {"running", "login", "paused"}:
                    current, jpeg = self._images.get(mission.id, (0, None))
                    if jpeg and versions[mission.id] != current:
                        frames[mission.id] = (current, jpeg)
                public = asdict(mission)
                public.pop("login_secret")
                phase = self._phases.get(mission.id, "")
                sessions.append({**public, "state": status, "host": urlsplit(mission.url).netloc,
                                 "retry": phase if status in {"running", "opening"} and phase.startswith(
                                     ("AI retry #", "Recovery #", "Browser retry #")) else "",
                                 "progressPercent": (self._progress.get(mission.id) or {}).get("percent"),
                                 "currentStep": (self._steps.get(mission.id) or (None,))[0],
                                 "hasCredentials": bool(mission.login_secret)})
            version, content = self._images.get(selected, (0, None))
            turns = self._turns.get(selected, ())
            last_note = next((t["summary"] for t in reversed(turns)
                              if t.get("summary") and t["status"] == "Complete"), "")
            detail = {"logs": list(self._logs.get(selected, ())), "turns": list(turns) if show_turns else [],
                      "lastNote": last_note[:200], "lessons": self._lessons.get(selected),
                      "step": self._steps.get(selected),
                      "progress": self._progress.get(selected), "phase": self._phases.get(selected),
                      "imageId": version, "browser": self._browser.get(selected),
                      "pointerTrail": list(self._pointers.get(selected, ())),
                      "submitIn": self._countdown.get(selected), "intervention": self._intervention.get(selected)}
            values = {"api": self._settings.api, "model": self._settings.model, "reasoning": self._settings.reasoning,
                      "provider": self._settings.provider,
                      "providers": {"Local": LOCAL_PROVIDERS, "Cloud": HOSTED_PROVIDERS},
                      "hasKey": bool(self._settings.api_key), "parallelRequests": self._settings.parallel_requests}
            queue = {**self._queue, "now": monotonic()}
            if activity:
                queue["logs"] = list(self._ai_log)
        if version != image_id or not content:
            detail["image"] = base64.b64encode(content).decode("ascii") if content else None
        previews = {key: {"version": current, "jpeg": base64.b64encode(jpeg).decode("ascii")}
                    for key, (current, jpeg) in frames.items()}
        return {"sessions": sessions, "detail": detail, "settings": values, "goals": GOALS, "ai": queue,
                "previews": previews,
                "browserName": "Chrome", "build": self._build}

    def lesson_notes(self, selected):
        with self._lock:
            mission = self._mission(selected)
        return CourseNotes(mission).entries if mission else []

    def _mission(self, mission_id):
        return next((row for row in self._missions if row.id == mission_id), None)

    def _save(self, settings, missions):
        try:
            save_config(settings, missions)
        except OSError:
            logging.exception("Could not save configuration")
            return {"error": "Could not write to the local data folder."}
        self._settings, self._missions = settings, missions
        return {}

    def save_mission(self, data):
        with self._lock:
            current = self._mission(data.get("id"))
            if data.get("id") and current is None:
                return {"error": "This session no longer exists."}
            if current and self._states[current.id] in BUSY:
                return {"error": "Stop the session before editing it."}
            try:
                name = data["name"].strip()
                if not 1 <= len(name) <= 80:
                    raise ValueError("Enter a name between 1 and 80 characters.")
                address = web_url(data["url"])
                sites = " ".join(web_url(site) for site in data["extra_sites"].split())
                limit = int(data.get("max_steps", current.max_steps if current else 150))
                if not 1 <= limit <= 1000:
                    raise ValueError("Enter a step count between 1 and 1,000.")
                delay = int(data.get("answer_delay", current.answer_delay if current else 0))
                if not 0 <= delay <= MAX_ANSWER_DELAY:
                    raise ValueError(f"Choose a validation delay from 0 to {MAX_ANSWER_DELAY} seconds.")
                mode = data["mode"]
                goal = data["goal"].strip() or GOALS[mode]
                if len(goal) > 2500:
                    raise ValueError("The goal must contain at most 2,500 characters.")
                reasoning = data.get("reasoning", current.reasoning if current else "")
                if reasoning not in SESSION_REASONING_MODES:
                    raise ValueError("Choose Use global setting, Auto, Low, or High (xhigh) for this session.")
                values = {"name": name, "url": address, "mode": mode, "goal": goal,
                          "max_steps": limit, "extra_sites": sites, "answer_delay": delay, "reasoning": reasoning}
                username = data.get("login_username", "").strip()
                password = data.get("login_password", "")
                saved_address = current.login_origin if current else ""
                sign_in_address = data.get("login_origin", saved_address).strip()
                if data.get("remove_credentials") == "on" and not (username or password):
                    values.update(login_origin="", login_secret="")
                elif username or password or (current and current.login_secret and sign_in_address != saved_address):
                    login_url = web_url(sign_in_address or default_sign_in(address))
                    scheme, host, _ = origin(login_url)
                    if scheme != "https" and host not in {"localhost", "127.0.0.1", "::1"}:
                        raise ValueError("Use an HTTPS address for the sign-in site.")
                    parts = urlsplit(login_url)
                    values["login_origin"] = f"{parts.scheme}://{parts.netloc}"
                    if username or password:
                        if not username or not password or max(len(username), len(password)) > 1024:
                            raise ValueError("Enter both a username and a password, up to 1,024 characters each.")
                        try:
                            values["login_secret"] = protect(username, password)
                        except (OSError, WindowsError):
                            return {"error": "Windows could not encrypt these credentials."}
                mission = replace(current, **values) if current else Mission(**values)
            except (ValueError, KeyError, TypeError) as exc:
                return {"error": str(exc)}
            missions = ([mission if row.id == mission.id else row for row in self._missions]
                        if current else [*self._missions, mission])
            result = self._save(self._settings, missions)
            if result:
                return result
            if current and replace(mission, reasoning=current.reasoning) != current:
                self._images.pop(mission.id, None)
                self._lessons.pop(mission.id, None)
                self._steps.pop(mission.id, None)
                if (mission.mode, mission.url, mission.goal) != (current.mode, current.url, current.goal):
                    self._progress.pop(mission.id, None)
                self._states[mission.id] = "idle"
            return {"id": mission.id}

    def delete_mission(self, mission_id):
        with self._lock:
            mission = self._mission(mission_id)
            if mission is None:
                return {"error": "This session no longer exists."}
            if self._states[mission.id] in BUSY:
                return {"error": "Stop the session before deleting it."}
            try:
                profiles = DATA_DIR.resolve() / "profils"
                profile = profiles / mission.id
                if profile.resolve() != profile or profile.parent != profiles:
                    return {"error": "The Chrome profile is outside the sessions folder."}
            except (OSError, RuntimeError):
                return {"error": "Could not locate the Chrome profile."}

            remaining = [row for row in self._missions if row.id != mission.id]
            result = self._save(self._settings, remaining)
            if result:
                return result
            for state in (self._states, self._logs, self._turns, self._steps, self._progress, self._images, self._phases, self._lessons,
                          self._browser, self._countdown, self._intervention, self._pointers):
                state.pop(mission.id, None)
            self._ai_log = deque((row for row in self._ai_log if row["owner"] != mission.id),
                                 maxlen=self._ai_log.maxlen)
            self._runtime.forget(mission.id)

        try:
            if profile.resolve() != profile:
                raise OSError("Profile location changed during deletion.")
            if profile.exists():
                shutil.rmtree(profile)
        except (OSError, RuntimeError):
            logging.warning("Could not remove the deleted session's Chrome profile", exc_info=True)
            return {"warning": "Session deleted. Chrome profile cleanup failed in the local data folder."}
        return {}

    def _settings_for(self, data):
        address = web_url(data["api"])
        with self._lock:
            key = data.get("key", "").strip()
            if not key and data.get("keepKey") and address == self._settings.api:
                key = self._settings.api_key
            limit = data.get("parallel_requests", self._settings.parallel_requests)
            reasoning = data.get("reasoning", self._settings.reasoning)
        try:
            limit = int(limit)
        except (ValueError, TypeError):
            limit = 0
        if not 1 <= limit <= 8:
            raise ValueError("Choose between 1 and 8 simultaneous AI requests.")
        if reasoning not in REASONING_MODES:
            raise ValueError("Choose Auto, Low, or High (xhigh) for AI reasoning.")
        settings = Settings(api=address, model=data["model"].strip(), api_key=key, parallel_requests=limit,
                            reasoning=reasoning)
        _ = settings.base
        return settings

    def save_settings(self, data):
        try:
            settings = self._settings_for(data)
            if not settings.model:
                raise ValueError("Enter a model ID or use Discover models.")
        except ValueError as exc:
            return {"error": str(exc)}
        with self._lock:
            result = self._save(settings, self._missions)
            if not result:
                self._runtime.set_parallel_requests(settings.parallel_requests)
                result["hasKey"] = bool(settings.api_key)
            return result

    def detect_models(self, data):
        try:
            settings = self._settings_for(data)
            if settings.provider in HOSTED_PROVIDERS and not settings.api_key and settings.provider != "OpenRouter":
                return {"error": f"Enter your {settings.provider} API key to discover models."}
            call = asyncio.run_coroutine_threadsafe(self._runtime.discover(settings), self._runtime.loop)
            return {"models": call.result()}
        except CancelledError:
            return {"error": "Model discovery was canceled."}
        except (ValueError, ModelError) as exc:
            return {"error": str(exc)}

    def control(self, selected, command):
        with self._lock:
            mission = self._mission(selected)
            if not mission:
                return {"error": "Select a session."}
            state = self._states[selected]
            if command in {"start", "login"}:
                if state in BUSY:
                    return {}
                if command == "start" and self._settings.setup_error:
                    return {"error": self._settings.setup_error}
                self._states[selected] = "opening"
                self._steps.pop(selected, None)
                self._turns.pop(selected, None)
                self._runtime.start(mission, self._settings, manual=command == "login")
            elif command == "stop" and state in BUSY - {"stopping"}:
                self._states[selected] = "stopping"
                self._runtime.control(selected, command)
            elif state == {"lock": "login", "pause": "running", "resume": "paused"}.get(command):
                self._runtime.control(selected, command)
        return {}

    def browser_input(self, selected, token, action):
        if not isinstance(token, str) or not valid_browser_input(action):
            return {"error": "Invalid Chrome input."}
        with self._lock:
            if not self._mission(selected) or self._states[selected] not in {"paused", "login"}:
                return {"error": "Take control of Chrome before interacting."}
            request = self._runtime.browser_input(selected, token, action)
        try:
            return request.result(timeout=8)
        except (CancelledError, TimeoutError):
            request.cancel()
            return {"error": "Chrome is taking too long to respond."}

    def open_diagnostic_logs(self):
        os.startfile(str(Path(tempfile.gettempdir()) / "CQMaster"))

    def _close(self):
        try:
            self._runtime.shutdown().result(timeout=12)
        except TimeoutError:
            logging.warning("Timed out while closing Chrome.")
        finally:
            self._runtime.dispatch(self._runtime.loop.stop)


def main():
    desktop = None
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(DATA_DIR / "CQMaster.log", maxBytes=512_000, backupCount=2, encoding="utf-8")
        folder = Path(tempfile.gettempdir()) / "CQMaster"
        folder.mkdir(exist_ok=True)
        path = folder / f"CQMaster-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}.log"
        logging.basicConfig(handlers=[handler, logging.FileHandler(path, encoding="utf-8")], level=logging.WARNING,
                            format="%(asctime)s %(levelname)s %(message)s")
        logging.getLogger("cqmaster").setLevel(logging.INFO)
        if getattr(sys, "frozen", False):
            with open(sys.executable, "rb") as binary:
                build = hashlib.file_digest(binary, "sha256").hexdigest()
        else:
            build = "source"
        ACTIVITY.info("CQMaster build=%s diagnostics=%s", build, path)
        desktop = Desktop(build)
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
        webview.create_window(f"CQMaster {desktop._build}", str(ASSETS / "index.html"), js_api=desktop,
                              width=1100, height=680, min_size=(480, 300), maximized=True,
                              text_select=True, background_color="#f8f6fb")
        webview.start(gui="edgechromium", http_server=True, icon=str(ASSETS / "CQMaster.ico"))
    except Exception as exc:
        logging.exception("Could not start CQMaster")
        ctypes.windll.user32.MessageBoxW(None, f"CQMaster could not start.\n\n{exc}", "CQMaster", 0x10)
    finally:
        if desktop:
            desktop._close()
