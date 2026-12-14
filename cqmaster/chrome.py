import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import io
import logging
import os
from pathlib import Path
from zipfile import ZipFile

import httpx
import portalocker

from . import config
from .chrome_pipe import ChromePipe


LOG = logging.getLogger(__name__)
VIEWPORT = ({"width": 1600, "height": 1000} if os.environ.get("CQMASTER_LARGE_VIEWPORT") == "1"
            else {"width": 1280, "height": 800})
PAGE_KEYS = {
    "Backspace": 8, "Tab": 9, "Enter": 13, "Escape": 27, " ": 32, "PageUp": 33, "PageDown": 34,
    "End": 35, "Home": 36, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40,
    "Delete": 46,
}
UBLOCK_VERSION = "2026.1210.1510"
UBLOCK_SHA256 = "6e2ed87cd6b6eb7570105260a705dd365a7ce082f7087bc52997b530b5d1f13c"
UBLOCK_URL = (f"https://github.com/uBlockOrigin/uBOL-home/releases/download/{UBLOCK_VERSION}/"
              f"uBOLite_{UBLOCK_VERSION}.chromium.zip")


class BrowserError(Exception):
    pass


class DocumentChanged(BrowserError):
    pass


class BrowserSetupError(BrowserError):
    pass


def chrome_executable():
    import winreg

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        with suppress(OSError):
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as key:
                path = Path(winreg.QueryValue(key, None))
                if path.is_file():
                    return path
    for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if folder := os.environ.get(name):
            path = Path(folder) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if path.is_file():
                return path
    raise BrowserSetupError("Google Chrome was not found. Install Chrome on this PC.")


async def ublock_directory():
    parent = config.DATA_DIR / "extensions"
    installed = parent / f"uBlock-Origin-Lite-{UBLOCK_VERSION}"
    ready = installed.with_suffix(installed.suffix + ".ready")
    if ready.is_file() and (installed / "manifest.json").is_file():
        return installed.resolve()
    try:
        bundled = Path(__file__).with_name("uBOLite.chromium.zip")
        if bundled.is_file():
            contents = bundled.read_bytes()
        else:
            async with httpx.AsyncClient(follow_redirects=True, timeout=30) as client:
                response = await client.get(UBLOCK_URL)
                response.raise_for_status()
                contents = response.content
        if hashlib.sha256(contents).hexdigest() != UBLOCK_SHA256:
            raise ValueError("uBlock Origin Lite archive checksum mismatch.")
        def extract():
            parent.mkdir(parents=True, exist_ok=True)
            with portalocker.Lock(parent / "ublock-install.lock", timeout=10):
                if ready.is_file() and (installed / "manifest.json").is_file():
                    return
                with ZipFile(io.BytesIO(contents)) as archive:
                    archive.extractall(installed)
                ready.touch()
        await asyncio.to_thread(extract)
    except (OSError, ValueError, httpx.HTTPError, portalocker.exceptions.LockException) as exc:
        LOG.warning("Could not prepare uBlock Origin Lite", exc_info=True)
        raise BrowserSetupError("Could not prepare uBlock Origin Lite. Check access to GitHub and try again.") from exc
    return installed.resolve()


def latest_tab(tabs):
    return tabs[-1] if tabs else None


class Chrome:
    def __init__(self, process, headless):
        self.process = process
        self.headless = headless
        self.browser = None
        self.browser_session = None
        self.sessions = {}
        self.retired_sessions = set()
        self.session_lock = asyncio.Lock()
        self.tab_order = []
        self.viewports = {}
        self.window_capture = set()
        self.worlds = {}
        self.evaluate_with_function = False
        self.closing = None

    @classmethod
    async def open(cls, profile, headless):
        executable = chrome_executable()
        extension = await ublock_directory()
        profile = profile.resolve()
        profile.mkdir(parents=True, exist_ok=True)
        port_file = profile / "DevToolsActivePort"
        previous = port_file.stat().st_mtime_ns if port_file.exists() else None
        args = [str(executable), f"--user-data-dir={profile}", "--remote-debugging-pipe",
                "--enable-unsafe-extension-debugging", "--remote-debugging-port=0",
                "--no-first-run", "--no-default-browser-check", "--disable-session-crashed-bubble",
                "--disable-background-mode"]
        if headless:
            size = f"{VIEWPORT['width']},{VIEWPORT['height']}"
            args.extend(["--headless", f"--window-size={size}", "--force-device-scale-factor=1",
                         "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding"])
        try:
            chrome = cls(ChromePipe([*args, "about:blank"]), headless)
        except OSError as exc:
            raise BrowserSetupError("Could not start Google Chrome with the session profile.") from exc
        try:
            async with asyncio.timeout(22):
                try:
                    await asyncio.to_thread(chrome.process.load_extension, extension)
                except OSError as exc:
                    LOG.warning("Chrome refused to load uBlock Origin Lite", exc_info=True)
                    raise BrowserSetupError("Chrome could not load uBlock Origin Lite in this session.") from exc
                while True:
                    with suppress(OSError, ValueError):
                        if port_file.stat().st_mtime_ns != previous:
                            port, endpoint = port_file.read_text(encoding="ascii").splitlines()
                            address = f"ws://127.0.0.1:{int(port)}{endpoint}"
                            break
                    if not chrome.running():
                        raise BrowserSetupError("Chrome closed before the session was ready.")
                    await asyncio.sleep(0.1)
                os.environ.setdefault("BROWSER_USE_SETUP_LOGGING", "false")
                os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
                os.environ.setdefault("BH_HOME", str(config.DATA_DIR / "browser-harness"))
                from browser_use.browser import Browser

                chrome.browser = Browser(cdp_url=address)
                await chrome.browser.start()
                chrome.browser_session = (await chrome.command("Target.attachToBrowserTarget"))["sessionId"]
                await chrome.command("Browser.setDownloadBehavior", {"behavior": "deny"})
            return chrome
        except (BrowserSetupError, asyncio.CancelledError):
            await chrome.close()
            raise
        except Exception as exc:
            LOG.warning("Browser Use could not attach to Chrome", exc_info=True)
            await chrome.close()
            raise BrowserSetupError("Browser Use could not connect to the Chrome session.") from exc

    def running(self):
        return self.process.running()

    async def harness(self, request, *, timeout=5):
        # Use the per-Browser daemon selected by Browser Use 1.0.12. Its CLI
        # helpers select a process-global daemon and would mix parallel sessions.
        from browser_use.browser.browser import _daemon_request

        reply = await asyncio.to_thread(_daemon_request, self.browser.name, request, timeout)
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply

    async def command(self, method, params=None, session=None, *, timeout=5):
        if session is None and method.startswith(("Browser.", "Storage.")):
            session = self.browser_session
        try:
            reply = await self.harness({"method": method, "params": params or {}, "session_id": session},
                                       timeout=timeout)
            return reply.get("result") or {}
        except Exception as exc:
            detail = str(exc).casefold()
            if any(message in detail for message in (
                "context was destroyed", "cannot find context", "cannot find execution context",
                "no frame for given id", "frame was detached", "could not find object with given id",
            )):
                raise DocumentChanged(f"Chrome replaced the document during {method}. Reading the current page.") from exc
            if isinstance(exc, TimeoutError) or "timed out" in detail or "timeouterror" in detail:
                reason = " · timed out"
            elif "session with given id not found" in detail or "target closed" in detail:
                reason = " · debugging session lost"
            else:
                reason = ""
            raise BrowserError(f"Chrome could not complete {method}{reason}.") from exc

    async def refresh_sessions(self, *, reconnect=False):
        async with self.session_lock:
            if reconnect:
                try:
                    await asyncio.wait_for(self.browser.reattach(), 12)
                    self.browser_session = (await self.command("Target.attachToBrowserTarget"))["sessionId"]
                    await self.command("Browser.setDownloadBehavior", {"behavior": "deny"})
                    self.evaluate_with_function = True
                except Exception as exc:
                    raise BrowserError("Browser Use could not reconnect to the open Chrome session.") from exc
            for session in set(self.sessions.values()):
                with suppress(BrowserError):
                    await self.command("Target.detachFromTarget", {"sessionId": session}, timeout=0.6)
            self.retired_sessions.update(self.sessions.values())
            self.sessions.clear()
            self.viewports.clear()
            self.worlds.clear()

    async def tabs(self):
        targets = (await self.command("Target.getTargets"))["targetInfos"]
        pages = {item["targetId"]: item["url"] for item in targets if item["type"] == "page" and (
            item["url"] == "about:blank" or item["url"].startswith(("http://", "https://", "chrome-error:"))
        )}
        known = [target for target in self.tab_order if target in pages]
        self.tab_order = known + [target for target in pages if target not in known]
        return [Tab(self, target, pages[target]) for target in self.tab_order]

    async def initial_tab(self):
        tab = latest_tab(await self.tabs())
        if tab is not None:
            return tab
        new = await self.command("Target.createTarget", {"url": "about:blank"})
        return Tab(self, new["targetId"], "about:blank")

    async def cookies(self):
        return (await self.command("Storage.getCookies"))["cookies"]

    async def restore_cookies(self, cookies):
        if cookies:
            supported = {"name", "value", "domain", "path", "secure", "httpOnly", "sameSite",
                         "expires", "priority", "sameParty", "sourceScheme", "sourcePort", "partitionKey"}
            await self.command("Storage.setCookies", {
                "cookies": [{key: value for key, value in cookie.items() if key in supported} for cookie in cookies],
            })

    async def close(self):
        if self.closing is None:
            self.closing = asyncio.create_task(self.disconnect())
        await asyncio.shield(self.closing)

    async def disconnect(self):
        try:
            if self.browser is not None:
                watchdog = getattr(self.browser, "_watchdog", None)
                with suppress(Exception):
                    await self.browser.stop()
                if watchdog is not None and watchdog.stdin:
                    watchdog.stdin.close()
        finally:
            await asyncio.to_thread(self.process.close)

    async def session(self, target, *, iframe=False):
        try:
            async with self.session_lock:
                if target not in self.sessions:
                    if iframe:
                        result = await self.command("Target.attachToTarget", {"targetId": target, "flatten": True})
                        session = result["sessionId"]
                        await self.command("Page.enable", session=session)
                        self.sessions[target] = session
                    else:
                        result = await self.harness({"meta": "switch_tab", "target_id": target})
                        session = result["session_id"]
                        if session in self.retired_sessions:
                            attached = await self.command("Target.attachToTarget", {"targetId": target, "flatten": True})
                            session = attached["sessionId"]
                            await self.command("Page.enable", session=session)
                        self.sessions[target] = session
                return self.sessions[target]
        except Exception as exc:
            raise BrowserError("The Chrome tab or frame is no longer available.") from exc


@dataclass(frozen=True)
class Tab:
    chrome: Chrome
    target: str
    url: str

    async def command(self, method, params=None, *, timeout=5):
        session = await self.chrome.session(self.target)
        if self.chrome.headless and self.chrome.viewports.get(self.target) != session:
            await self.chrome.command("Emulation.setDeviceMetricsOverride",
                                      {**VIEWPORT, "deviceScaleFactor": 1, "mobile": False}, session)
            self.chrome.viewports[self.target] = session
        return await self.chrome.command(method, params, session, timeout=timeout)

    async def goto(self, url):
        result = await self.command("Page.navigate", {"url": url}, timeout=25)
        if result.get("errorText"):
            raise BrowserError(f"Chrome could not load this address ({result['errorText']}).")
        try:
            async with asyncio.timeout(25):
                while True:
                    frame = (await self.command("Page.getFrameTree"))["frameTree"]["frame"]
                    if not result.get("loaderId") or frame["loaderId"] == result["loaderId"]:
                        state = await self.command("Runtime.evaluate", {
                            "expression": "[document.readyState, performance.getEntriesByType('navigation')[0]?.responseStatus]",
                            "returnByValue": True,
                        })
                        ready, status = state.get("result", {}).get("value", ["loading", None])
                        if ready != "loading":
                            return status
                    await asyncio.sleep(0.1)
        except TimeoutError as exc:
            raise BrowserError("Chrome timed out loading the quiz.") from exc

    async def back(self):
        await self.history(-1)

    async def history(self, offset):
        history = await self.command("Page.getNavigationHistory")
        index = history["currentIndex"] + offset
        if 0 <= index < len(history["entries"]):
            await self.command("Page.navigateToHistoryEntry", {"entryId": history["entries"][index]["id"]})

    async def screenshot(self):
        # A debugging session can remain attached to an inactive tab. Wake its
        # compositor before capturing, without navigating or replaying input.
        if self.chrome.headless:
            with suppress(BrowserError):
                await self.command("Page.bringToFront", timeout=1)
        prefer_surface = self.target not in self.chrome.window_capture
        for from_surface in (prefer_surface, not prefer_surface):
            try:
                result = await self.command("Page.captureScreenshot", {
                    "format": "jpeg", "quality": 76, "fromSurface": from_surface,
                }, timeout=4)
                if from_surface:
                    self.chrome.window_capture.discard(self.target)
                else:
                    self.chrome.window_capture.add(self.target)
                return base64.b64decode(result["data"])
            except DocumentChanged:
                return None
            except BrowserError as exc:
                LOG.warning("Capture Chrome (surface=%s): %s", from_surface, exc)
        return None

    async def pending_dialog(self, *, strict=False):
        try:
            reply = await self.chrome.harness({"meta": "pending_dialog"}, timeout=1)
            dialog = reply.get("dialog")
            if not dialog:
                return None, None
        except (OSError, RuntimeError, ValueError) as exc:
            if strict:
                raise BrowserError("Chrome could not check for a confirmation dialog.") from exc
            return None, None
        try:
            events = await self.chrome.harness({"meta": "drain_events"}, timeout=1)
            session = next((event.get("session_id") for event in reversed(events["events"])
                            if event["method"] == "Page.javascriptDialogOpening" and event["params"] == dialog), None)
        except (OSError, RuntimeError, ValueError):
            session = None
        return dialog, session

    async def document_id(self):
        return (await self.command("Page.getFrameTree"))["frameTree"]["frame"]["loaderId"]

    async def reload_for_recovery(self, can_continue):
        session = await self.chrome.session(self.target)
        frame = (await self.chrome.command("Page.getFrameTree", session=session))["frameTree"]["frame"]
        if not can_continue() or frame["url"] + frame.get("urlFragment", "") != self.url:
            return False
        # A plain CDP reload can resend a form POST in headless Chrome.
        navigation = await self.chrome.command("Page.navigate", {
            "url": self.url, "transitionType": "reload",
        }, session=session)
        if navigation.get("errorText"):
            raise BrowserError("Chrome could not reload the open quiz tab.")
        loader = navigation.get("loaderId")
        if not loader:
            raise BrowserError("Chrome did not start a new document for the quiz tab.")
        # Wait for the new document without requiring a working JavaScript context.
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline:
            with suppress(BrowserError):
                tree = await self.chrome.command("Page.getFrameTree", session=session, timeout=1)
                if tree["frameTree"]["frame"]["loaderId"] == loader:
                    break
            await asyncio.sleep(0.2)
        return True

    async def frames(self):
        root = (await self.command("Page.getFrameTree"))["frameTree"]
        found = {}

        def add(tree, session, parent=None):
            info = tree["frame"]
            identifier = info["id"]
            url = info["url"] + info.get("urlFragment", "")
            found[identifier] = Frame(self.chrome, identifier, url, info["loaderId"],
                                      parent, session)
            for child in tree.get("childFrames", []):
                add(child, session, identifier)

        add(root, await self.chrome.session(self.target))
        targets = (await self.chrome.command("Target.getTargets"))["targetInfos"]
        pending = [target for target in targets if target["type"] == "iframe"]
        while pending:
            attached = False
            for target in pending[:]:
                parent = target.get("parentFrameId")
                if parent not in found:
                    continue
                pending.remove(target)
                try:
                    session = await self.chrome.session(target["targetId"], iframe=True)
                    tree = (await self.chrome.command("Page.getFrameTree", session=session))["frameTree"]
                except BrowserError:
                    continue
                add(tree, session, parent)
                attached = True
            if not attached:
                break
        return found

    async def mouse(self, kind, x, y, **params):
        return await self.command("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **params})

    async def click(self, x, y, *, hold=0):
        # Each CDP mouse event carries absolute coordinates. Sending a separate
        # hover here can stall on a quiet headless renderer before the click.
        await self.mouse("mousePressed", x, y, button="left", buttons=1, clickCount=1)
        try:
            if hold:
                await asyncio.sleep(hold)
        finally:
            await self.mouse("mouseReleased", x, y, button="left", buttons=0, clickCount=1)

    async def drag(self, x, y, end_x, end_y):
        await self.mouse("mouseMoved", x, y)
        await self.mouse("mousePressed", x, y, button="left", buttons=1, clickCount=1)
        try:
            for step in range(1, 21):
                fraction = step / 20
                await self.mouse("mouseMoved", x + (end_x - x) * fraction, y + (end_y - y) * fraction,
                                 button="left", buttons=1)
            await self.mouse("mouseMoved", end_x, end_y, button="left", buttons=1)
        finally:
            with suppress(BrowserError):
                await self.mouse("mouseReleased", end_x, end_y, button="left", buttons=0, clickCount=1)

    async def key(self, key, code, modifiers):
        if len(key) == 1 and key != " " and not modifiers & 7:
            await self.command("Input.insertText", {"text": key})
            return
        virtual = PAGE_KEYS.get(key)
        if virtual is None and len(key) == 1 and key.isascii():
            virtual = ord(key.upper())
        if virtual is None:
            return
        params = {"key": key, "code": code, "windowsVirtualKeyCode": virtual, "modifiers": modifiers}
        if key in {" ", "Enter"} and not modifiers & 7:
            await self.command("Input.dispatchKeyEvent", {
                "type": "keyDown", "text": "\r" if key == "Enter" else " ", **params,
            })
        else:
            await self.command("Input.dispatchKeyEvent", {"type": "rawKeyDown", **params})
        await self.command("Input.dispatchKeyEvent", {"type": "keyUp", **params})


@dataclass(frozen=True)
class Frame:
    chrome: Chrome
    id: str
    url: str
    loader: str
    parent: str | None
    session: str

    async def command(self, method, params=None):
        return await self.chrome.command(method, params, self.session)

    async def world(self):
        world = self.chrome.worlds.get(self.id)
        if world is None or world[:2] != (self.loader, self.session):
            result = await self.command("Page.createIsolatedWorld", {"frameId": self.id, "worldName": "CQMaster"})
            world = self.chrome.worlds[self.id] = (self.loader, self.session, result["executionContextId"])
        return world[2]

    async def evaluate(self, expression, world, *, group=None):
        params = {"returnByValue": group is None}
        if group is not None:
            params["objectGroup"] = group
        if self.chrome.evaluate_with_function:
            result = await self.command("Runtime.callFunctionOn", {
                **params, "functionDeclaration": f"function () {{ return ({expression}); }}",
                "executionContextId": world,
            })
        else:
            result = await self.command("Runtime.evaluate", {**params, "expression": expression, "contextId": world})
        if result.get("exceptionDetails"):
            raise BrowserError("Chrome could not read the current document.")
        return result["result"].get("value" if group is None else "objectId")

    async def call(self, ref, function, *args, by_value=True):
        result = await self.command("Runtime.callFunctionOn", {
            "objectId": ref, "functionDeclaration": function, "returnByValue": by_value,
            "arguments": [{"value": arg} for arg in args],
        })
        if result.get("exceptionDetails"):
            raise BrowserError("Chrome could not interact with the current document.")
        return result["result"].get("value" if by_value else "objectId")

    async def frame_owner(self, child, group, *, scroll=False):
        owner = await self.command("DOM.getFrameOwner", {"frameId": child.id})
        if scroll:
            await self.command("DOM.scrollIntoViewIfNeeded", {"backendNodeId": owner["backendNodeId"]})
        node = await self.command("DOM.resolveNode", {"backendNodeId": owner["backendNodeId"], "objectGroup": group})
        return node["object"]["objectId"]

    async def child_context(self, ref):
        node = await self.command("DOM.describeNode", {"objectId": ref})
        return node["node"].get("frameId")
