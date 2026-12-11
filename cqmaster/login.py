import base64
import json

import pywintypes
import win32crypt

from .config import origin


NETACAD_SIGN_IN = "https://auth.netacad.com"


def default_sign_in(course_url):
    scheme, host, port = origin(course_url) or (None, None, None)
    if scheme == "https" and port == 443 and (
        host in {"netacad.com", "skillsforall.com", "www.skillsforall.com"} or host.endswith(".netacad.com")
    ):
        return NETACAD_SIGN_IN
    return course_url


def sign_in_origins(mission):
    course = origin(mission.url)
    saved = origin(mission.login_origin or mission.url)
    if saved == course:
        # Older sessions saved the course origin when the sign-in address was left blank.
        return {saved, origin(default_sign_in(mission.url))}
    return {saved}


def protect(username, password):
    value = json.dumps([username, password]).encode("utf-8")
    return base64.b64encode(win32crypt.CryptProtectData(value, "CQMaster", None, None, None, 1)).decode("ascii")


async def fill_form(page, mission, *, submitted=None):
    if not mission.login_secret:
        return "missing"
    current = origin(page.url)
    if current is None or current not in sign_in_origins(mission):
        return "site"
    try:
        _, value = win32crypt.CryptUnprotectData(base64.b64decode(mission.login_secret), None, None, None, 1)
        username, password = json.loads(value)
    except (ValueError, pywintypes.error):
        return "unreadable"
    root = next(iter((await page.frames()).values()), None)
    if root is None or root.url != page.url:
        return "waiting"
    expression = r"""([url, username, password, submitted]) => {
        if (location.href !== url) return 'waiting';
        const roots = [document];
        for (const root of roots) {
            for (const element of root.querySelectorAll('*')) {
                if (element.shadowRoot) roots.push(element.shadowRoot);
            }
        }
        const query = selector => roots.flatMap(root => Array.from(root.querySelectorAll(selector)));
        const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible'
            && !el.closest('[inert],[hidden],[aria-hidden=true]');
        const fields = query('input').filter(el => visible(el) && !el.matches(':disabled,[readonly]'));
        if (submitted && (fields.some(el => el.matches('[autocomplete~=one-time-code],[name=otp i],[name=totp i]')) ||
            query('iframe[src*="/recaptcha/api2/bframe"],iframe[src*="hcaptcha"][title*="challenge"],' +
                  'iframe[src*="turnstile"]').some(visible))) return 'verification';
        const passwords = fields.filter(el => el.type === 'password');
        if (passwords.length > 1 || passwords.some(el => el.matches('[autocomplete~=new-password]'))) return 'unsupported';
        const key = passwords[0];
        const candidates = fields.filter(el => (!key || el.form === key.form) &&
            (el.type === 'text' || el.type === 'email') && !el.matches('[autocomplete~=one-time-code]'));
        const preferred = candidates.filter(el => {
            const name = [el.name, el.id, el.getAttribute('aria-label'), el.placeholder,
                ...Array.from(el.labels || [], label => label.textContent)].join(' ');
            return el.matches('[autocomplete~=username],[autocomplete~=email],input[type=email]') ||
                /user[\s_-]?name|e[\s_-]?mail|courriel|identifiant/i.test(name);
        });
        const loginLabel = /^(log\s*in|sign\s*in|continue|next|suivant|connexion|se connecter|continuer)$/i;
        const label = el => (el.getAttribute('aria-label') || el.value || el.textContent).trim();
        const loginButtons = query('button,input[type=submit]').filter(el => visible(el) && loginLabel.test(label(el)));
        const users = preferred.length ? preferred : key ? candidates :
            candidates.filter(el => el.form && loginButtons.some(button => button.form === el.form));
        const user = users.length === 1 ? users[0] : null;
        const entries = [[user, username], [key, password]].filter(([el]) => el);
        if (!entries.length) return 'waiting';
        if (entries.some(([el]) => el.form?.action && new URL(el.form.action).origin !== location.origin)) return 'unsupported';
        const stage = key ? 'password' : 'email';
        const form = (key || user).form;
        let button;
        const allowedSubmit = () => {
            const action = button.getAttribute('formaction') ?? form.action;
            const method = button.getAttribute('formmethod') ?? form.method;
            const target = button.getAttribute('formtarget') ?? form.target;
            return new URL(action, location.href).origin === location.origin &&
                (!key || method.toLowerCase() === 'post') && (!target || target === '_self');
        };
        if (submitted) {
            if (submitted.includes(stage)) return 'waiting';
            const buttons = loginButtons.filter(el => el.form === form);
            if (!form || buttons.length !== 1) return 'unsupported';
            button = buttons[0];
            if (!allowedSubmit()) return 'unsupported';
        }
        const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        for (const [el, value] of entries) {
            set.call(el, value);
            el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        }
        if (button) {
            if (!form.isConnected || button.form !== form || !form.checkValidity() ||
                button.disabled || !allowedSubmit()) return 'unsupported';
            if (button.type === 'submit') form.requestSubmit(button);
            else button.click();
        }
        return stage;
    }"""
    args = json.dumps([page.url, username, password, None if submitted is None else list(submitted)])
    return await root.evaluate(f"({expression})({args})", await root.world())
