import asyncio
import base64
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from . import config
from .chrome import BrowserError, BrowserSetupError, DocumentChanged, Tab, VIEWPORT


ADDON_ID = "uBlock0@raymondhill.net"
ADDON_URL = "https://addons.mozilla.org/firefox/downloads/file/5316374/ublock_origin-1.77.4.xpi"
ADDON_HASH = "5ffd52b863d5a02a639423e90252f7a7f8866c5599e360970f4d1f69dfc4b74a"
ENDPOINT = re.compile(rb"WebDriver BiDi listening on ws://127\.0\.0\.1:(\d+)")
FRAME_ELEMENTS = """(() => {
    const roots = [document];
    for (const root of roots) {
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
    }
    return roots.flatMap(root => Array.from(root.querySelectorAll('iframe, frame')));
})()"""
KEYS = {"Backspace": "\ue003", "Tab": "\ue004", "Enter": "\ue007", "Escape": "\ue00c",
        "PageUp": "\ue00e", "PageDown": "\ue00f", "End": "\ue010", "Home": "\ue011",
        "ArrowLeft": "\ue012", "ArrowUp": "\ue013", "ArrowRight": "\ue014", "ArrowDown": "\ue015",
        "Insert": "\ue016", "Delete": "\ue017"}


def firefox_executable():
    supplied = os.environ.get("CQMASTER_FIREFOX")
    beside_app = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    paths = [Path(supplied)] if supplied else [beside_app / "Firefox" / "firefox.exe"]
    if not supplied:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            with suppress(OSError):
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe") as key:
                    paths.append(Path(winreg.QueryValue(key, None)))
        paths.extend(Path(os.environ[name]) / "Mozilla Firefox" / "firefox.exe"
                     for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if name in os.environ)
    return next((path.resolve() for path in paths if path.is_file()), None)


async def addon_payload():
    bundled = Path(__file__).with_name("uBlockOrigin.xpi")
    if bundled.is_file():
        data = bundled.read_bytes()
    else:
        async with httpx.AsyncClient(follow_redirects=True, timeout=25) as client:
            response = await client.get(ADDON_URL)
            response.raise_for_status()
            data = response.content
    if hashlib.sha256(data).hexdigest() != ADDON_HASH:
        raise BrowserSetupError("The Firefox uBlock Origin archive failed its checksum.")
    return base64.b64encode(data).decode("ascii")


def remote_value(value):
    kind = value["type"]
    if kind == "object":
        return {key: remote_value(item) for key, item in value.get("value", [])}
    if kind == "array":
        return [remote_value(item) for item in value.get("value", [])]
    if kind == "window":
        return value["value"]["context"]
    if kind == "node":
        return {"sharedId": value["sharedId"]} if "sharedId" in value else None
    return value.get("value")


def local_value(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        kind = "boolean"
    elif isinstance(value, (int, float)):
        kind = "number"
    elif isinstance(value, str):
        kind = "string"
    else:
        raise TypeError("Unsupported Firefox script argument")
    return {"type": kind, "value": value}


class Firefox:
    def __init__(self, process, socket):
        self.process = process
        self.socket = socket
        self.next_id = 0
        self.waiting = {}
        self.dialogs = {}
        self.groups = defaultdict(set)
        self.viewports = set()
        self.reader = asyncio.create_task(self.receive())
        self.output = asyncio.create_task(self.drain_output())
        self.closing = None

    @classmethod
    async def open(cls, profile, headless=True):
        binary = firefox_executable()
        if binary is None:
            raise BrowserSetupError("Firefox was not found. Install Firefox or keep the Firefox folder alongside CQMaster.exe.")
        process = browser = None
        try:
            extension = await addon_payload() if os.environ.get("CQMASTER_FIREFOX_UBLOCK") == "1" else None
            profile = profile.resolve()
            profile.mkdir(parents=True, exist_ok=True)
            (profile / "user.js").write_text('user_pref("browser.shell.checkDefaultBrowser", false);\n'
                                              'user_pref("browser.sessionstore.resume_from_crash", false);\n'
                                              'user_pref("dom.min_background_timeout_value", 50);\n'
                                              'user_pref("dom.timeout.enable_budget_timer_throttling", false);\n',
                                              encoding="utf-8")
            args = [str(binary), "--no-remote", "--new-instance", "--profile", str(profile),
                    "--remote-debugging-port", "0"]
            if headless:
                args.append("--headless")
            process = await asyncio.create_subprocess_exec(*args, "about:blank", stdout=asyncio.subprocess.PIPE,
                                                           stderr=asyncio.subprocess.STDOUT,
                                                           creationflags=subprocess.CREATE_NO_WINDOW)
            async with asyncio.timeout(22):
                while line := await process.stdout.readline():
                    match = ENDPOINT.search(line)
                    if match:
                        break
                else:
                    raise BrowserSetupError("Firefox closed before WebDriver BiDi was ready.")
                socket = await connect(f"ws://127.0.0.1:{int(match[1])}/session", max_size=32 * 1024 * 1024,
                                       open_timeout=5, close_timeout=1, proxy=None)
                browser = cls(process, socket)
                session = await browser.send("session.new", {"capabilities": {"alwaysMatch": {"unhandledPromptBehavior": {"default": "ignore"}}}})
                browser.version = session["capabilities"]["browserVersion"]
                await browser.send("session.subscribe", {"events": ["browsingContext.userPromptOpened",
                                                                     "browsingContext.userPromptClosed"]})
                await browser.send("browser.setDownloadBehavior", {"downloadBehavior": {"type": "denied"}})
                if extension:
                    installed = await browser.send("webExtension.install", {"extensionData": {"type": "base64", "value": extension}}, timeout=12)
                    if installed.get("extension") != ADDON_ID:
                        raise BrowserSetupError("Firefox could not load uBlock Origin.")
            return browser
        except BaseException as exc:
            if browser:
                await browser.close()
            elif process and process.returncode is None:
                process.kill()
                await process.wait()
            if isinstance(exc, (BrowserSetupError, asyncio.CancelledError)):
                raise
            raise BrowserSetupError(f"Could not set up Firefox. {exc if isinstance(exc, BrowserError) else ''}".strip()) from exc

    def running(self):
        return self.process.returncode is None and not self.reader.done()

    async def drain_output(self):
        while await self.process.stdout.read(4096):
            pass

    async def receive(self):
        try:
            async for message in self.socket:
                reply = json.loads(message)
                if reply.get("type") == "event":
                    params = reply["params"]
                    if reply["method"] == "browsingContext.userPromptOpened":
                        self.dialogs[params["context"]] = params
                    elif reply["method"] == "browsingContext.userPromptClosed":
                        self.dialogs.pop(params["context"], None)
                elif future := self.waiting.get(reply.get("id")):
                    if not future.done():
                        future.set_result(reply)
        finally:
            for future in self.waiting.values():
                if not future.done():
                    future.set_exception(BrowserError("The Firefox connection closed."))

    async def send(self, method, params=None, *, timeout=6):
        self.next_id += 1
        number = self.next_id
        future = self.waiting[number] = asyncio.get_running_loop().create_future()
        try:
            await self.socket.send(json.dumps({"id": number, "method": method, "params": params or {}}))
            reply = await asyncio.wait_for(future, timeout)
        except (OSError, WebSocketException, TimeoutError) as exc:
            raise BrowserError(f"Firefox could not complete {method}.") from exc
        finally:
            self.waiting.pop(number, None)
        if reply.get("type") == "error":
            code = reply.get("error")
            if code in {"no such frame", "no such handle", "no such node"}:
                raise DocumentChanged(f"Firefox replaced the document during {method}. Reading the current page.")
            raise BrowserError(f"Firefox could not complete {method} ({code}).")
        return reply.get("result", {})

    async def tabs(self):
        tree = await self.send("browsingContext.getTree", {"maxDepth": 0})
        return [FirefoxTab(self, tab["context"], tab["url"]) for tab in tree["contexts"]
                if tab["url"] == "about:blank" or tab["url"].startswith(("http://", "https:"))]

    async def initial_tab(self):
        tabs = await self.tabs()
        if tabs:
            return tabs[-1]
        tab = await self.send("browsingContext.create", {"type": "tab"})
        return FirefoxTab(self, tab["context"], "about:blank")

    async def cookies(self):
        cookies = (await self.send("storage.getCookies"))["cookies"]
        return [{**cookie, "value": cookie["value"]["value"], "value_type": cookie["value"]["type"]} for cookie in cookies]

    async def restore_cookies(self, cookies):
        for cookie in cookies:
            data = {key: value for key, value in cookie.items() if key not in {"size", "value_type"}}
            data["value"] = {"type": cookie["value_type"], "value": cookie["value"]}
            await self.send("storage.setCookie", {"cookie": data})

    async def refresh_sessions(self, *, reconnect=False):
        # BiDi binds commands directly to contexts and obtains current realms on every read.
        await self.send("session.status")
        if reconnect:
            self.viewports.clear()

    async def session(self, target):
        return target

    async def command(self, method, params=None, session=None, *, timeout=6):
        if method == "Page.handleJavaScriptDialog":
            return await self.send("browsingContext.handleUserPrompt", {"context": session, **params}, timeout=timeout)
        if method == "Runtime.releaseObjectGroup":
            handles = list(self.groups.pop((session, params["objectGroup"]), ()))
            if handles:
                return await self.send("script.disown", {"target": {"context": session, "sandbox": "CQMaster"},
                                                         "handles": handles}, timeout=timeout)
            return {}
        raise BrowserError(f"Unsupported Firefox operation {method}.")

    async def close(self):
        if self.closing is None:
            self.closing = asyncio.create_task(self.disconnect())
        await asyncio.shield(self.closing)

    async def disconnect(self):
        with suppress(BrowserError):
            await self.send("browser.close", timeout=2)
        await self.socket.close()
        self.reader.cancel()
        with suppress(asyncio.CancelledError, WebSocketException):
            await self.reader
        try:
            await asyncio.wait_for(self.process.wait(), 4)
        except TimeoutError:
            if self.process.returncode is None:
                self.process.kill()
                await self.process.wait()
        await self.output


class FirefoxTab(Tab):
    async def bidi(self, method, params=None, *, timeout=6):
        return await self.chrome.send(method, {"context": self.target, **(params or {})}, timeout=timeout)

    async def viewport(self):
        if self.target not in self.chrome.viewports:
            await self.bidi("browsingContext.setViewport", {"viewport": VIEWPORT, "devicePixelRatio": 1})
            self.chrome.viewports.add(self.target)

    async def goto(self, url):
        await self.bidi("browsingContext.activate")
        await self.viewport()
        try:
            await self.bidi("browsingContext.navigate", {"url": url, "wait": "complete"}, timeout=12)
        except BrowserError:
            if not any(tab.target == self.target and tab.url == url for tab in await self.chrome.tabs()):
                raise
        frame = next(iter((await self.frames()).values()))
        return await frame.evaluate("performance.getEntriesByType('navigation')[0]?.responseStatus", await frame.world())

    async def history(self, offset):
        await self.bidi("browsingContext.traverseHistory", {"delta": offset})

    async def screenshot(self):
        try:
            await self.viewport()
            result = await self.bidi("browsingContext.captureScreenshot", {
                "format": {"type": "image/jpeg", "quality": 0.76},
            }, timeout=3)
            return base64.b64decode(result["data"])
        except BrowserError:
            return None

    async def pending_dialog(self, *, strict=False):
        if not self.chrome.dialogs:
            return None, None
        try:
            tree = await self.chrome.send("browsingContext.getTree", {"root": self.target}, timeout=2)
        except BrowserError:
            if strict:
                raise
            return None, None
        contexts = list(tree["contexts"])
        for tab in contexts:
            contexts.extend(tab.get("children") or ())
            if dialog := self.chrome.dialogs.get(tab["context"]):
                return {**dialog, "url": tab["url"]}, tab["context"]
        return None, None

    async def document_id(self):
        realms = await self.chrome.send("script.getRealms", {"context": self.target, "type": "window"})
        return next((realm["realm"] for realm in realms["realms"] if "sandbox" not in realm), "")

    async def reload_for_recovery(self, can_continue):
        if can_continue() and self in await self.chrome.tabs():
            # Navigate explicitly with GET so recovery never replays a form POST.
            await self.bidi("browsingContext.navigate", {"url": self.url, "wait": "interactive"}, timeout=15)
            return True
        return False

    async def frames(self):
        tree = await self.chrome.send("browsingContext.getTree", {"root": self.target})
        realms = await self.chrome.send("script.getRealms", {"type": "window"})
        documents = {realm["context"]: realm["realm"] for realm in realms["realms"] if "sandbox" not in realm}
        frames = {}

        def append(node, parent=None):
            target = node["context"]
            frames[target] = FirefoxFrame(self.chrome, target, node["url"], documents.get(target, ""), parent)
            for child in node.get("children") or ():
                append(child, target)

        for root in tree["contexts"]:
            append(root)
        return frames

    async def actions(self, kind, actions, *, context=None):
        source = {"type": kind, "id": kind, "actions": actions}
        if kind == "pointer":
            source["parameters"] = {"pointerType": "mouse"}
        await self.chrome.send("input.performActions", {"context": context or self.target, "actions": [source]})

    async def pointer_context(self, x, y):
        context = self.target
        for _ in range(8):
            frame = FirefoxFrame(self.chrome, context, "", "", None)
            child = await frame.evaluate(f"""(() => {{
                let el = document.elementFromPoint({x}, {y});
                while (el?.shadowRoot) {{
                    const inner = el.shadowRoot.elementFromPoint({x}, {y});
                    if (!inner || inner === el) break;
                    el = inner;
                }}
                if (!el?.matches('iframe, frame') || !el.contentWindow) return null;
                const box = el.getBoundingClientRect();
                return [el.contentWindow, box.x + el.clientLeft, box.y + el.clientTop];
            }})()""", await frame.world())
            if not child:
                return context, {"x": round(x), "y": round(y), "origin": "viewport"}
            context, left, top = child
            x, y = x - left, y - top
        raise BrowserError("Firefox could not reach the embedded control.")

    async def click(self, x, y):
        context, point = await self.pointer_context(x, y)
        await self.actions("pointer", [{"type": "pointerMove", **point}, {"type": "pointerDown", "button": 0},
                                       {"type": "pointerUp", "button": 0}], context=context)

    async def drag(self, x, y, end_x, end_y):
        context, start = await self.pointer_context(x, y)
        target, end = await self.pointer_context(end_x, end_y)
        if context != target:
            raise BrowserError("Firefox can drag between controls in the same quiz frame.")
        frame = FirefoxFrame(self.chrome, context, "", "", None)
        # Headless Gecko can emit dragover but omit drop on pointerUp. For an
        # explicit HTML draggable, carry the same DataTransfer through the DOM
        # sequence and honor the destination's dragover acceptance.
        completed = await frame.evaluate(f"""(() => {{
            const hit = (x, y) => {{
                let el = document.elementFromPoint(x, y);
                while (el?.shadowRoot) {{
                    const inner = el.shadowRoot.elementFromPoint(x, y);
                    if (!inner || inner === el) break;
                    el = inner;
                }}
                return el;
            }};
            const source = hit({start["x"]}, {start["y"]})?.closest('[draggable="true"]');
            const destination = hit({end["x"]}, {end["y"]});
            if (!source || !destination) return false;
            const dataTransfer = new DataTransfer();
            const fire = (el, type, x, y) => el.dispatchEvent(new DragEvent(type, {{
                bubbles: true, cancelable: true, composed: true, dataTransfer, clientX: x, clientY: y
            }}));
            if (fire(source, 'dragstart', {start["x"]}, {start["y"]})) {{
                fire(destination, 'dragenter', {end["x"]}, {end["y"]});
                if (!fire(destination, 'dragover', {end["x"]}, {end["y"]}))
                    fire(destination, 'drop', {end["x"]}, {end["y"]});
                fire(source, 'dragend', {end["x"]}, {end["y"]});
            }}
            return true;
        }})()""", await frame.world())
        if completed:
            return
        await self.actions("pointer", [{"type": "pointerMove", **start}, {"type": "pointerDown", "button": 0},
                                       {"type": "pointerMove", "duration": 320, **end},
                                       {"type": "pointerUp", "button": 0}], context=context)

    async def mouse(self, kind, x, y, **params):
        context, point = await self.pointer_context(x, y)
        if kind == "mouseWheel":
            await self.actions("wheel", [{"type": "scroll", **point, "deltaX": round(params["deltaX"]),
                                          "deltaY": round(params["deltaY"])}], context=context)
        else:
            actions = {"mouseMoved": {"type": "pointerMove", **point}, "mousePressed": {"type": "pointerDown", "button": 0},
                       "mouseReleased": {"type": "pointerUp", "button": 0}}
            await self.actions("pointer", [actions[kind]], context=context)

    async def key(self, key, code, modifiers):
        value = KEYS.get(key, key)
        if len(value) != 1:
            return
        held = [modifier for mask, modifier in ((1, "\ue00a"), (2, "\ue009"), (4, "\ue03d"), (8, "\ue008")) if modifiers & mask]
        await self.actions("key", ([{"type": "keyDown", "value": item} for item in (*held, value)] +
                                   [{"type": "keyUp", "value": item} for item in (value, *reversed(held))]))

    async def command(self, method, params=None, *, timeout=6):
        if method == "Page.bringToFront":
            return await self.bidi("browsingContext.activate", timeout=timeout)
        if method == "Page.reload":
            return await self.bidi("browsingContext.reload", {"wait": "interactive"}, timeout=timeout)
        if method == "Page.navigate":
            return await self.goto(params["url"])
        if method == "Input.insertText":
            keys = params["text"]
            for start in range(0, len(keys), 128):
                await self.actions("key", [{"type": action, "value": key} for key in keys[start:start + 128]
                                           for action in ("keyDown", "keyUp")])
            return {}
        raise BrowserError(f"Unsupported Firefox tab operation {method}.")


@dataclass(frozen=True)
class FirefoxFrame:
    chrome: Firefox
    id: str
    url: str
    loader: str
    parent: str | None

    @property
    def session(self):
        return self.id

    async def world(self):
        return {"context": self.id, "sandbox": "CQMaster"}

    async def script(self, method, args, *, group=None):
        options = {"maxObjectDepth": 14, "maxDomDepth": 0} if group is None else {"maxObjectDepth": 0, "maxDomDepth": 0}
        result = await self.chrome.send(method, {"awaitPromise": False, "serializationOptions": options,
                                                "resultOwnership": "root" if group else "none", **args})
        if result.get("type") == "exception":
            raise BrowserError("Firefox could not evaluate the current document.")
        value = result["result"]
        if group:
            if handle := value.get("handle"):
                self.chrome.groups[self.id, group].add(handle)
            return value.get("handle")
        return remote_value(value)

    async def evaluate(self, expression, world, *, group=None):
        return await self.script("script.evaluate", {"expression": expression, "target": world}, group=group)

    async def call(self, ref, function, *args, by_value=True):
        return await self.script("script.callFunction", {"functionDeclaration": function, "target": await self.world(),
                                                        "this": ref if isinstance(ref, dict) else {"handle": ref},
                                                        "arguments": [local_value(arg) for arg in args]})

    async def frame_owner(self, child, group, *, scroll=False):
        world = await self.world()
        entries = await self.evaluate(f"({FRAME_ELEMENTS}).map(el => [el.contentWindow, el])", world)
        ref = next((element for context, element in entries if context == child.id), None)
        if scroll and ref:
            await self.call(ref, "function () { this.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'}); }")
        return ref

    async def child_context(self, ref):
        return await self.call(ref, "function () { return this.contentWindow; }")
