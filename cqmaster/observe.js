() => {
    const compact = (value, limit) => (value || "").replace(/\s+/g, " ").trim().slice(0, limit);
    const visible = (el) => {
        const box = el.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && getComputedStyle(el).visibility === "visible";
    };
    const labels = (el) => Array.from(el.labels || []).map(label => label.innerText).join(" ");
    const named = (el) => (el.getAttribute("aria-labelledby") || "").split(/\s+/)
        .map(id => document.getElementById(id)?.innerText || "").join(" ").trim();
    const name = (el) => compact(el.getAttribute("aria-label") || named(el) || labels(el)
        || (el.matches('input[type=button],input[type=submit]') ? el.value : "")
        || el.getAttribute("title") || el.innerText || el.getAttribute("alt")
        || el.getAttribute("placeholder") || "", 230);
    const auth = Array.from(document.querySelectorAll(
        'input[type=password],input[autocomplete~=username],input[autocomplete~=one-time-code],' +
        'iframe[src*="/recaptcha/api2/bframe"],' +
        'iframe[src*="hcaptcha"][title*="challenge"],iframe[src*="turnstile"][title*="challenge"]'
    )).some(visible);
    const selector = 'button,a[href],input,select,summary,[role=button],[role=link],' +
        '[role=radio],[role=checkbox],[role=switch],[role=option],[role=tab],[role=combobox],' +
        '[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=treeitem],' +
        '[draggable=true],[aria-grabbed],[aria-dropeffect],[role=listitem],[role=listbox],[data-drop-target],' +
        '[onclick],[tabindex]:not([tabindex="-1"])';
    const body = document.body?.innerText || "";
    const matching = /cat[ée]gor(?:ies|y)/i.test(body) && /possibilit(?:[ée]s|ies|y)/i.test(body);
    const center = (box) => (box.left + box.right) / 2;
    let columns = null;
    if (matching) {
        const captions = Array.from(document.querySelectorAll('h1,h2,h3,h4,h5,h6,legend,th,[role=heading],span,div,strong,p'))
            .filter(el => el.childElementCount === 0 && visible(el));
        const category = captions.find(el => /^cat[ée]gor(?:ies|y)\s*:?$/i.test(compact(el.textContent, 60)));
        const possibility = captions.find(el => /^possibilit(?:[ée]s|ies|y)\s*:?$/i.test(compact(el.textContent, 60)));
        if (category && possibility) {
            const first = category.getBoundingClientRect(), second = possibility.getBoundingClientRect();
            const gap = Math.abs(center(first) - center(second));
            if (gap > 70 && Math.abs(first.top - second.top) < 70) {
                columns = {category: center(first), possibility: center(second), gap,
                    start: Math.max(first.bottom, second.bottom) - 3};
            }
        }
    }
    const matchSide = (box) => {
        if (!columns || box.top < columns.start || box.top > columns.start + 720 ||
            box.height > 180 || box.width > columns.gap * 1.12) return null;
        const category = Math.abs(center(box) - columns.category);
        const possibility = Math.abs(center(box) - columns.possibility);
        if (Math.min(category, possibility) > columns.gap * 0.48) return null;
        return category < possibility ? "category" : "possibility";
    };
    const elementsToRead = new Set(document.querySelectorAll(selector));
    if (columns) {
        for (const el of document.querySelectorAll('div,li,span,td')) {
            if (el.closest(selector) || !matchSide(el.getBoundingClientRect()) || !visible(el) ||
                getComputedStyle(el).cursor !== "pointer" || !name(el)) continue;
            const parent = el.parentElement;
            if (parent && elementsToRead.has(parent)) continue;
            elementsToRead.add(el);
        }
    }
    const elements = [];
    const controls = [];
    const candidates = [];
    for (const el of elementsToRead) {
        if (el.matches('input:not([type=button],[type=submit],[type=radio],[type=checkbox],[type=image]),' +
            ':disabled,[aria-disabled=true],[inert]') || el.closest('[inert],[aria-hidden=true]')) continue;
        const active = visible(el) ? el : Array.from(el.labels || []).find(visible);
        if (!active) continue;
        const drag = el.draggable && el.getAttribute("draggable") === "true" || el.hasAttribute("aria-grabbed");
        const drop = el.hasAttribute("aria-dropeffect") || el.hasAttribute("data-drop-target");
        const label = name(el) || name(active) || (el.tagName === "INPUT" && el.type === "submit" ? "Submit" : "");
        const box = active.getBoundingClientRect();
        const onScreen = box.top < innerHeight && box.bottom > 0 && box.left < innerWidth && box.right > 0;
        const kind = el.getAttribute("role") || (el.tagName === "INPUT" ? el.type :
            el.matches(selector) ? el.tagName.toLowerCase() : "button");
        if (!label && !drag && !drop && !["select", "checkbox", "radio"].includes(kind)
            && !el.getAttribute("role")) continue;
        const side = el.closest('a[href]') || /^(valider|soumettre|submit|confirmer)\b/i.test(label)
            ? null : matchSide(box);
        const quizControl = side || drag || drop || ["select", "radio", "checkbox", "option", "combobox"].includes(kind);
        candidates.push({el, active, onScreen, label, kind, drag, drop, side,
            priority: (onScreen ? 2 : 0) + (quizControl ? 1 : 0)});
    }
    candidates.sort((a, b) => b.priority - a.priority);
    for (const {el, active, onScreen, label, kind, drag, drop, side} of candidates.slice(0, 85)) {
        const item = {label, kind, visible: onScreen};
        if (side) item.matchSide = side;
        if (el.matches('button[type=submit],input[type=submit],input[type=image]') ||
            (el.tagName === "BUTTON" && el.type === "submit" && el.form)) item.submit = true;
        if (drag) item.draggable = true;
        if (drop) item.dropTarget = true;
        const state = el.getAttribute("aria-checked") ?? el.getAttribute("aria-selected")
            ?? el.getAttribute("aria-pressed") ?? el.getAttribute("aria-expanded");
        if (state !== null) item.state = state;
        if (el.matches('input[type=radio],input[type=checkbox]')) item.state = el.checked;
        const group = el.closest('fieldset,[role=radiogroup],[role=group]');
        if (group && ["select", "radio", "checkbox"].includes(kind)) {
            item.group = compact(name(group.querySelector(':scope > legend') || group), 150);
        }
        if (el.tagName === "SELECT") {
            item.options = Array.from(el.options).slice(0, 50).map((option, index) => ({
                index, label: compact(option.label, 130), selected: option.selected,
                disabled: option.disabled || Boolean(option.closest('optgroup[disabled]')),
            }));
        }
        const link = el.closest('a[href]');
        controls.push({...item, href: link?.href || ""});
        elements.push({active, control: el});
    }
    const root = document.scrollingElement;
    const displayedValues = Array.from(document.querySelectorAll(
        'textarea[readonly],textarea:disabled,input[type=text][readonly],input[type=text]:disabled'
    )).filter(el => visible(el) && !el.closest('[aria-hidden=true],[inert]'))
        .map(el => compact(el.value, 700)).filter(Boolean);
    const progress = Array.from(document.querySelectorAll('progress,[role=progressbar]')).filter(visible)
        .slice(0, 16).map(el => ({
            label: name(el), value: el.getAttribute("aria-valuetext") || el.getAttribute("aria-valuenow") ||
                el.getAttribute("value"), max: el.getAttribute("aria-valuemax") || el.getAttribute("max"),
        })).filter(item => item.label && item.value !== null);
    return {
        elements,
        data: {auth, controls, matching, progress, text: [body.trim().slice(0, 6500),
            ...displayedValues].join("\n").slice(0, 8500),
            scroll: Math.round(root?.scrollTop || 0), title: compact(document.title, 160)},
    };
}
