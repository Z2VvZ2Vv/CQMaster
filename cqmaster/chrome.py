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
VIEWPORT = {"width": 1280, "height": 800}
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
        self.viewports = {}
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
            args.extend(["--headless", "--window-size=1280,900", "--force-device-scale-factor=1"])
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
                from browser_use.browser import BrowserSession

                chrome.browser = BrowserSession(cdp_url=address, enable_default_extensions=False,
                                                cross_origin_iframes=True, accept_downloads=False)
                await chrome.browser.start()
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

    async def command(self, method, params=None, session=None, *, timeout=5):
        try:
            async with asyncio.timeout(timeout):
                return await self.browser.cdp_client.send_raw(method, params, session)
        except Exception as exc:
            raise BrowserError(f"Chrome could not complete {method}.") from exc

    async def tabs(self):
        try:
            # Browser Use preserves the opening order of tabs, including popups.
            return [Tab(self, tab.target_id, tab.url) for tab in self.browser.get_page_targets()
                    if tab.url == "about:blank" or tab.url.startswith(("http://", "https://", "chrome-error:"))]
        except (RuntimeError, ValueError) as exc:
            raise BrowserError("Could not read the open Chrome tabs.") from exc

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
                with suppress(Exception):
                    await asyncio.wait_for(self.browser.stop(), 5)
        finally:
            await asyncio.to_thread(self.process.close)

    async def session(self, target):
        try:
            async with asyncio.timeout(5):
                return (await self.browser.get_or_create_cdp_session(target, focus=False)).session_id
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
        try:
            result = await self.command("Page.captureScreenshot", {"format": "jpeg", "quality": 76}, timeout=2.4)
            return base64.b64decode(result["data"])
        except BrowserError:
            return None

    async def document_id(self):
        return (await self.command("Page.getFrameTree"))["frameTree"]["frame"]["loaderId"]

    async def frames(self):
        root = (await self.command("Page.getFrameTree"))["frameTree"]["frame"]
        try:
            async with asyncio.timeout(5):
                frames, sessions = await self.chrome.browser.get_all_frames()
        except Exception as exc:
            raise BrowserError("Could not read the Chrome page frames.") from exc
        found = {}
        pending = [root["id"]]
        while pending:
            identifier = pending.pop()
            info = frames.get(identifier)
            if not info or identifier in found:
                continue
            url = info["url"] + info.get("urlFragment", "")
            found[identifier] = Frame(self.chrome, identifier, url, info["loaderId"],
                                      info["parentFrameId"], sessions[info["frameTargetId"]])
            pending.extend(reversed(info["childFrameIds"]))
        return found

    async def mouse(self, kind, x, y, **params):
        return await self.command("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **params})

    async def click(self, x, y):
        await self.mouse("mouseMoved", x, y)
        await self.mouse("mousePressed", x, y, button="left", buttons=1, clickCount=1)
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
        result = await self.command("Page.createIsolatedWorld", {"frameId": self.id, "worldName": "CQMaster"})
        return result["executionContextId"]

    async def evaluate(self, expression, world, *, group=None):
        params = {"expression": expression, "contextId": world, "returnByValue": group is None}
        if group is not None:
            params["objectGroup"] = group
        result = await self.command("Runtime.evaluate", params)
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
