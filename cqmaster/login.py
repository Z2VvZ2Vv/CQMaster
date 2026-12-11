import base64
import json

import pywintypes
import win32crypt

from .config import origin


def protect(username, password):
    value = json.dumps([username, password]).encode("utf-8")
    return base64.b64encode(win32crypt.CryptProtectData(value, "CQMaster", None, None, None, 1)).decode("ascii")


async def fill_form(page, login_origin, secret):
    if not secret or origin(page.url) != origin(login_origin):
        return "Open the saved sign-in site in this tab first."
    try:
        _, value = win32crypt.CryptUnprotectData(base64.b64decode(secret), None, None, None, 1)
        username, password = json.loads(value)
    except (ValueError, pywintypes.error):
        return "Windows could not read these credentials. Enter them again in the session settings."
    root = next(iter((await page.frames()).values()), None)
    if root is None or root.url != page.url:
        return "Wait for the sign-in page to load."
    expression = r"""([url, username, password]) => {
        if (location.href !== url) return false;
        const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible'
            && !el.matches(':disabled,[readonly]') && !el.closest('[inert],[hidden],[aria-hidden=true]');
        const fields = [...document.querySelectorAll('input')].filter(visible);
        const passwords = fields.filter(el => el.type === 'password');
        if (passwords.length > 1 || passwords.some(el => el.autocomplete === 'new-password')) return false;
        const key = passwords[0];
        const candidates = fields.filter(el => (!key || el.form === key.form) &&
            el.matches('[autocomplete~=username],input[type=email],input[type=text],input:not([type])'));
        const preferred = candidates.filter(el => el.matches('[autocomplete~=username],input[type=email]'));
        const users = preferred.length ? preferred : key ? candidates : [];
        const user = users.length === 1 ? users[0] : null;
        const entries = [[user, username], [key, password]].filter(([el]) => el);
        if (!entries.length || entries.some(([el]) => el.form?.action && new URL(el.form.action).origin !== location.origin)) {
            return false;
        }
        const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        for (const [el, value] of entries) {
            set.call(el, value);
            el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        }
        return true;
    }"""
    args = json.dumps([page.url, username, password])
    ok = await root.evaluate(f"({expression})({args})", await root.world())
    return None if ok else "No supported sign-in form was found on this page."
