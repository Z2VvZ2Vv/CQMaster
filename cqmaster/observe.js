(comparisonOnly = false) => {
    const roots = [document];
    for (const root of roots) {
        for (const node of root.querySelectorAll('*')) {
            if (node.shadowRoot) roots.push(node.shadowRoot);
        }
    }
    const all = (selector, scopes = roots) => scopes.flatMap(root => Array.from(root.querySelectorAll(selector)));
    const inside = (container, el) => {
        for (let node = el; node; node = node.parentElement || node.getRootNode().host) {
            if (node === container) return true;
        }
        return false;
    };
    const compact = (value, limit) => (value || "").replace(/\s+/g, " ").trim().slice(0, limit);
    const visible = (el) => {
        const box = el.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && getComputedStyle(el).visibility === "visible";
    };
    const hit = (el, box) => {
        const left = Math.max(0, box.left), right = Math.min(innerWidth, box.right);
        const top = Math.max(0, box.top), bottom = Math.min(innerHeight, box.bottom);
        return left < right && top < bottom && el.contains(el.getRootNode().elementFromPoint(
            (left + right) / 2, (top + bottom) / 2));
    };
    const labels = (el) => Array.from(el.labels || []).map(label => label.innerText).join(" ");
    const named = (el) => (el.getAttribute("aria-labelledby") || "").split(/\s+/)
        .map(id => document.getElementById(id)?.innerText || "").join(" ").trim();
    const name = (el) => compact(el.getAttribute("aria-label") || named(el) || labels(el)
        || (el.matches('input[type=button],input[type=submit]') ? el.value : "")
        || el.getAttribute("title") || el.innerText || el.getAttribute("alt")
        || el.getAttribute("placeholder") || "", 230);
    const auth = all(
        'input[type=password],input[autocomplete~=username],input[autocomplete~=current-password],input[autocomplete~=one-time-code],' +
        'iframe[src*="/recaptcha/api2/bframe"],' +
        'iframe[src*="hcaptcha"][title*="challenge"],iframe[src*="turnstile"][title*="challenge"]'
    ).some(visible);
    const selector = 'button,a[href],input,select,summary,[role=button],[role=link],' +
        '[role=radio],[role=checkbox],[role=switch],[role=option],[role=tab],[role=combobox],' +
        '[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=treeitem],' +
        '[draggable=true],[aria-grabbed],[aria-dropeffect],[role=listitem],[role=listbox],[data-drop-target],' +
        '[onclick],[tabindex]:not([tabindex="-1"])';
    const answerSelector = 'input[type=radio],input[type=checkbox],select,[role=radio],[role=checkbox],[role=option]';
    const questionNumber = /^(?:question|pregunta|frage)\s+(\d+)(?:\s*(?:\/|sur|of)\s*\d+)?$/i;
    const heading = all('h1,h2,h3,h4,h5,h6,[role=heading]').find(el =>
        questionNumber.test(compact(el.textContent, 60)) && hit(el, el.getBoundingClientRect()));
    let questionScope = null;
    if (heading) {
        for (let el = heading.parentElement; el && el !== document.body; el = el.parentElement) {
            if (el.querySelector(answerSelector)) {
                questionScope = el;
                break;
            }
        }
    }
    const scopes = questionScope ? [questionScope, ...roots.slice(1).filter(root => inside(questionScope, root.host))] : roots;
    const read = selector => all(selector, scopes);
    const body = questionScope ? questionScope.innerText : [document.body?.innerText || "", ...roots.slice(1).flatMap(root =>
        Array.from(root.children).filter(el => visible(el)).map(el => el.innerText || ""))].join("\n");
    const categoryCaption = /^(?:cat[ée]gor(?:ies|y))\s*[:：]?$/i;
    const possibilityCaption = /^(?:possibilit(?:[ée]s|ies|y)|options|choices|choix)\s*[:：]?$/i;
    const center = (box) => (box.left + box.right) / 2;
    let columns = null;
    if (/cat[ée]gor(?:ies|y)/i.test(body)) {
        const captions = read('h1,h2,h3,h4,h5,h6,legend,th,[role=heading],span,div,strong,p')
            .filter(el => (el.textContent || "").length < 65 && visible(el));
        const category = captions.find(el => categoryCaption.test(compact(el.textContent, 60)));
        const possibility = captions.find(el => possibilityCaption.test(compact(el.textContent, 60)));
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
    const choiceLabel = (el) => {
        const label = name(el);
        if (el.hasAttribute("aria-label") || el.hasAttribute("aria-labelledby")) return label;
        const copy = el.cloneNode(true);
        for (const chip of copy.querySelectorAll('span,div,[aria-hidden=true]')) {
            if (!chip.children.length && /^[A-Z]$/.test(chip.textContent.trim())) chip.remove();
        }
        return compact(copy.textContent, 230) || label;
    };
    const submitLabel = /^(?:valider|soumettre|envoyer|confirmer|submit|confirm|check|vérifier|terminer|finish|send)(?:\s|$|[.!?])/i;
    // Some quiz players append live accessibility text to the button label.
    // Keep availability in the disabled flag so enabling it preserves its ID.
    const disabledHint = /\s+This button is disabled at the moment\.?$/i;
    const elementsToRead = new Set(all(selector));
    if (columns) {
        const rows = new Set();
        for (const el of read('div,li,span,td,p')) {
            const box = el.getBoundingClientRect();
            if (!matchSide(box) || el.closest(selector) || el.querySelector(selector) || !visible(el)) continue;
            const label = choiceLabel(el);
            if (!label || /^[A-Z]$/.test(label) || categoryCaption.test(label) || possibilityCaption.test(label)) continue;
            const style = getComputedStyle(el);
            if (style.cursor === "pointer" || el.matches("li,td") ||
                (box.width >= columns.gap * 0.35 && box.height >= 22 &&
                 (parseFloat(style.borderTopWidth) > 0 || !el.children.length))) rows.add(el);
        }
        const labelsByRow = new Map(Array.from(rows, row => [row, choiceLabel(row)]));
        for (const [row, label] of labelsByRow) {
            const children = [...row.querySelectorAll('div,li,span,td,p')].filter(el => labelsByRow.has(el));
            if (children.some(el => labelsByRow.get(el) !== label)) continue;
            let duplicate = false;
            for (let parent = row.parentElement; parent && !duplicate; parent = parent.parentElement) {
                duplicate = labelsByRow.get(parent) === label;
            }
            if (duplicate) continue;
            elementsToRead.add(row);
        }
    }
    const elements = [];
    const controls = [];
    const candidates = [];
    for (const el of elementsToRead) {
        if (el.matches('input:not([type=button],[type=submit],[type=radio],[type=checkbox],[type=image]),' +
            '[inert]') || el.closest('[inert],[aria-hidden=true],[hidden]')) continue;
        const questionChoice = el.matches(answerSelector);
        if (questionScope && questionChoice && !inside(questionScope, el) &&
            !el.matches('input[type=checkbox],[role=checkbox]')) continue;
        const active = visible(el) ? el : Array.from(el.labels || []).find(visible);
        if (!active) continue;
        const drag = el.draggable && el.getAttribute("draggable") === "true" || el.hasAttribute("aria-grabbed");
        const drop = el.hasAttribute("aria-dropeffect") || el.hasAttribute("data-drop-target");
        const label = name(el) || name(active) || (el.tagName === "INPUT" && el.type === "submit" ? "Submit" : "");
        const box = active.getBoundingClientRect();
        const onScreen = hit(active, box) || Array.from(el.labels || []).some(label =>
            hit(label, label.getBoundingClientRect()));
        const kind = el.getAttribute("role") || (el.tagName === "INPUT" ? el.type :
            el.matches(selector) ? el.tagName.toLowerCase() : "button");
        if (!label && !drag && !drop && !["select", "checkbox", "radio"].includes(kind)
            && !el.getAttribute("role")) continue;
        const side = el.closest('a[href],label') || ["checkbox", "radio", "select"].includes(kind) ||
            /^(valider|soumettre|submit|confirmer)\b/i.test(label)
            ? null : matchSide(box);
        const submit = el.matches('button[type=submit],input[type=submit],input[type=image]') ||
            (["button", "a", "link"].includes(kind) && submitLabel.test(label)) ||
            (el.tagName === "BUTTON" && el.type === "submit" && el.form);
        const disabled = el.matches(':disabled,[aria-disabled=true]') || (submit && disabledHint.test(label));
        if (disabled && !submit) continue;
        if (questionScope && questionChoice && !inside(questionScope, el) && !onScreen) continue;
        const quizControl = drag || drop || ["select", "radio", "checkbox", "option", "combobox", "switch"].includes(kind);
        // Keep clipped quiz choices ahead of long navigation menus when the list is capped.
        const priority = (onScreen ? 8 : 0) + (submit ? 12 : side ? 10 : quizControl ? 9 : 0);
        const caption = submit ? label.replace(disabledHint, "") : side ? choiceLabel(el) || label : label;
        candidates.push({el, active, onScreen, label: caption, kind, drag, drop, side,
            submit, disabled, priority});
    }
    candidates.sort((a, b) => b.priority - a.priority);
    const forms = all("form");
    for (const {el, active, onScreen, label, kind, drag, drop, side, submit, disabled} of candidates.slice(0, 85)) {
        const item = {label, kind, visible: onScreen};
        const form = el.form || el.closest("form");
        if (form && (submit || el.matches(answerSelector))) item.form = forms.indexOf(form) + 1;
        if (side) item.matchSide = side;
        if (submit) item.submit = true;
        if (disabled) item.disabled = true;
        if (drag) item.draggable = true;
        if (drop) item.dropTarget = true;
        const state = el.getAttribute("aria-checked") ?? el.getAttribute("aria-selected")
            ?? el.getAttribute("aria-pressed") ?? el.getAttribute("aria-expanded");
        if (state !== null) item.state = state;
        if (el.matches('input[type=radio],input[type=checkbox]')) item.state = el.checked;
        const group = el.closest('fieldset,[role=radiogroup],[role=group]');
        if (group && ["select", "radio", "checkbox"].includes(kind)) {
            item.group = compact(group.getAttribute("aria-label") || group.querySelector(':scope > legend')?.textContent ||
                group.getAttribute("aria-labelledby") || "", 150);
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
    const displayedValues = all(
        'textarea[readonly],textarea:disabled,input[type=text][readonly],input[type=text]:disabled'
    ).filter(el => visible(el) && !el.closest('[aria-hidden=true],[inert]'))
        .map(el => compact(el.value, 700)).filter(Boolean);
    const images = read('img').filter(el => visible(el) && el.width >= 160 && el.height >= 100)
        .map(el => el.currentSrc || el.src).slice(0, 12);
    const quizText = body.replace(/(soumettre|submit|valider|envoyer)\s+This button is disabled at the moment\.?/gi, "$1");
    const text = [quizText.trim().slice(0, 6500), ...displayedValues].join("\n").slice(0, 8500);
    const activeQuestion = heading ? compact(heading.textContent, 60) : null;
    if (comparisonOnly) return {data: {auth, controls, images, text, activeQuestion}};

    const videos = all('video').filter(visible).slice(0, 4).map(video => ({
        playing: !video.paused && !video.ended, ended: video.ended,
        remainingSeconds: Number.isFinite(video.duration) && video.playbackRate > 0
            ? Math.ceil(Math.max(0, video.duration - video.currentTime) / video.playbackRate) : null,
    }));
    const excerpts = [];
    if (!auth && !heading && !columns && !controls.some(item =>
        item.visible && (item.kind === 'radio' || item.kind === 'checkbox'))) {
        let section = compact(document.title, 120);
        for (const el of read('h1,h2,h3,h4,[role=heading],p,li,tr,dd')) {
            if (el.closest('nav,aside,header,footer,form,dialog,[role=dialog],[role=navigation],[aria-hidden=true],[contenteditable]') ||
                !visible(el)) continue;
            if (el.matches('h1,h2,h3,h4,[role=heading]')) {
                section = compact(el.innerText, 120) || section;
                continue;
            }
            if (!el.closest('main,article,section,[role=main]') && window === window.top &&
                !/^\d+\.\d+/.test(section)) continue;
            if (!hit(el, el.getBoundingClientRect())) continue;
            const passage = compact(el.innerText, 700);
            if (passage.length < 45 || /@|https?:\/\/|password|mot de passe/i.test(passage)) continue;
            excerpts.push({section, passage});
            if (excerpts.length === 8) break;
        }
    }

    const root = document.scrollingElement;
    const scrollElements = [];
    const scrollRegions = [];
    // The visible question is often one card inside the scrolling list.
    // Include its parents, even outside the text scope or across a shadow root.
    const parentOf = el => el.parentElement || el.getRootNode().host;
    const panels = new Set([root, ...read('main,section,article,div,[role=region],[style]')]);
    for (const start of [heading, questionScope, ...elements.map(item => item.active)]) {
        for (let el = start; el; el = parentOf(el)) panels.add(el);
    }
    for (const el of panels) {
        if (!el || el.scrollHeight <= el.clientHeight + 8 || !visible(el) ||
            (el !== root && (!/auto|scroll|overlay/.test(getComputedStyle(el).overflowY) ||
                el.closest('[hidden],[inert],[aria-hidden=true]')))) continue;
        const box = el.getBoundingClientRect();
        const height = el === root ? innerHeight :
            Math.min(el.clientHeight, Math.min(innerHeight, box.bottom) - Math.max(0, box.top));
        if (el !== root && (box.width < 80 || height < 48 || box.right <= 0 || box.left >= innerWidth)) continue;
        const choices = elements.filter(({active}) => inside(el, active)).length;
        scrollElements.push(el);
        scrollRegions.push({label: compact(el.getAttribute("aria-label") || el.getAttribute("title"), 80),
            position: Math.round(el.scrollTop), remaining: Math.round(el.scrollHeight - el.clientHeight - el.scrollTop),
            choices, height: Math.round(height), page: el === root, answers: 0});
    }
    // Attribute answers to their closest panel. Otherwise the page always
    // wins because it also contains every menu and navigation link.
    const byElement = new Map(scrollElements.map((el, i) => [el, scrollRegions[i]]));
    const nearestPanel = start => {
        for (let el = start; el; el = parentOf(el)) {
            if (byElement.has(el)) return byElement.get(el);
        }
    };
    const scrollIndexAt = (x, y) => {
        let hit = document.elementFromPoint(x, y);
        while (hit?.shadowRoot) {
            const inner = hit.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === hit) break;
            hit = inner;
        }
        return scrollRegions.indexOf(nearestPanel(hit));
    };
    const activePanel = nearestPanel(heading);
    if (activePanel) activePanel.currentQuestion = true;
    for (const [index, {active, control}] of elements.entries()) {
        if (!control.matches(answerSelector) && !controls[index].matchSide) continue;
        const panel = nearestPanel(active);
        if (panel) panel.answers++;
    }
    const progress = all('progress,[role=progressbar]').filter(visible)
        .slice(0, 16).map(el => ({
            label: name(el), value: el.getAttribute("aria-valuetext") || el.getAttribute("aria-valuenow") ||
                el.getAttribute("value"), max: el.getAttribute("aria-valuemax") || el.getAttribute("max"),
        })).filter(item => item.label && item.value !== null);
    const figures = read('img,canvas').filter(el => {
        const box = el.getBoundingClientRect();
        return columns && visible(el) && box.width >= 150 && box.height >= 90 &&
            box.bottom <= columns.start + 10 && box.bottom >= columns.start - 1600;
    }).sort((a, b) => b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom).slice(0, 2);
    const feedback = all('[role=alert],[role=status],[aria-live]')
        .filter(el => visible(el) && !el.closest('[aria-hidden=true],[inert]'))
        .map(el => name(el)).filter(Boolean).slice(0, 100);
    const questionIds = [...new Set(read('[data-question-id],[data-item-id]').filter(visible)
        .map(el => el.dataset.questionId || el.dataset.itemId).filter(Boolean))];
    const prompt = read('[data-question-text],.question-text,legend,h1,h2,h3,p,textarea[readonly]').filter(el =>
        (!columns || el.getBoundingClientRect().top <= columns.start) &&
        visible(el) && !el.closest('nav,[role=navigation],[role=status],[role=alert],[aria-live]'))
        .map(el => compact(el.value || el.innerText, 1200)).filter(Boolean);
    // Educational players also render the stem as unlabelled divs or spans.
    const firstChoice = elements.map(({control}) => control).find(el =>
        el.matches('input[type=checkbox],input[type=radio],select,[role=radio],[role=checkbox]'));
    if (firstChoice) {
        const scope = firstChoice.closest('fieldset,form,[role=group],main') || firstChoice.getRootNode();
        const walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            if (!(node.compareDocumentPosition(firstChoice) & Node.DOCUMENT_POSITION_FOLLOWING)) break;
            const el = node.parentElement;
            if (!el || el.closest('script,style,nav,header,aside,label,button,a,[aria-live],[role=status],[role=alert]') ||
                !visible(el)) continue;
            const line = compact(node.textContent, 1200);
            if (line && !prompt.includes(line)) prompt.push(line);
        }
    }
    return {
        elements, scrollElements, scrollIndexAt, figures,
        data: {auth, controls, matching: Boolean(columns), progress, scrollRegions, feedback, prompt, activeQuestion,
            videos, excerpts,
            questionId: questionIds.length === 1 ? questionIds[0] : null,
            headings: all('h1,h2,h3,h4,legend,[role=heading]').filter(visible)
                .map(el => name(el)).slice(0, 60),
            images, text,
            scroll: Math.round(root?.scrollTop || 0), title: compact(document.title, 160)},
    };
}
