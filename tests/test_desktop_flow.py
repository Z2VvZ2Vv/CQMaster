import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
import httpx
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from cqmaster import config
from cqmaster.ai_queue import AIQueue
from cqmaster.chrome import BrowserError, Chrome, Tab
from cqmaster.chrome_pipe import ChromePipe
from cqmaster.driver import AnswerBatch, NoVisibleEffect, Observation, PageChanged
from cqmaster.model import LocalModel, ModelError, action_format, decode_action
from cqmaster.memory import CourseNotes, QuestionMemory
from cqmaster.model import InvalidAction
from cqmaster.login import default_sign_in, protect, sign_in_origins
from cqmaster.runtime import CHROME_RECOVERY_LIMIT, Runtime, Session
from cqmaster.ui import Desktop


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, *, cookie=None, kind="text/html; charset=utf-8"):
        self.send_response(200)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def do_GET(self):
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path in {"/index.html", "/app.js", "/style.css"}:
            asset = Path(__file__).resolve().parents[1] / "cqmaster" / "desktop" / path[1:]
            self.reply(asset.read_text(encoding="utf-8"), kind={
                ".html": "text/html; charset=utf-8", ".css": "text/css", ".js": "text/javascript; charset=utf-8",
            }[asset.suffix])
        elif path == "/retry-stream":
            self.reply("<main>Retry fixture complete</main>")
        elif path == "/nested-quiz":
            self.reply("""<!doctype html><style>
                #quiz { height:240px; width:440px; overflow-y:auto; overscroll-behavior:contain }
                section {height:180px} h2 {margin:0} nav {height:90px; overflow:auto}
                </style><nav><button>Menu</button><div style="height:1500px"></div></nav>
                <div id="quiz" aria-label="QCM">
                <section><h2>Question 1</h2><label><input type="radio">Un</label></section>
                <section><h2>Question 2</h2><label><input type="radio">Deux</label></section>
                <section><h2>Question 3</h2><label><input type="radio">Trois</label></section>
                <section><h2>Question 4</h2><label><input type="radio">Quatre</label></section>
                </div><div style="height:1800px"></div>
                <script>
                const list = document.getElementById('quiz');
                let wheel = false;
                list.addEventListener('wheel', event => { wheel = event.isTrusted; });
                list.onscroll = () => {
                    if (location.search === '?locked' || (location.search === '?wheel' && !wheel))
                        list.scrollTop = 0;
                };
                </script>""")
        elif path == "/slow-quiz":
            self.reply("""<h1>Question radio</h1>
                <label><input id="answer" type="radio">Quatre</label>
                <button disabled>Soumettre <span>This button is disabled at the moment</span></button>
                <script>
                let pressed, ready = false;
                answer.onmousedown = () => pressed = performance.now();
                answer.onchange = () => {
                    if (performance.now() - pressed >= 50) {
                        setTimeout(() => {
                            document.querySelector('button').disabled = false;
                            document.querySelector('span').remove();
                        }, 250);
                        setTimeout(() => ready = true, 980);
                    }
                };
                document.querySelector('button').onclick = () => {
                    document.body.innerHTML = ready && answer.checked
                        ? '<h1>QCM terminé · 100 %</h1>' : '<h1>Validation prématurée</h1>';
                };
                </script>""")
        elif path == "/batch":
            self.reply("""<main><h1>Question groupée</h1>
                <label><input id="a" type="checkbox">Deux</label>
                <label><input id="b" type="checkbox">Quatre</label>
                <select aria-label="Parité"><option>Choisir</option><option>Pair</option></select>
                <button disabled>Envoyer</button>
                <script>
                const button = document.querySelector('button');
                a.onchange = () => {
                    if (location.search === '?change') document.querySelector('h1').textContent = 'Question suivante';
                    else b.replaceWith(b.cloneNode(true));
                };
                document.querySelector('select').onchange = () => setTimeout(() => {
                    button.disabled = false;
                }, 140);
                button.onclick = () => {
                    if (a.checked && b.checked && document.querySelector('select').selectedIndex === 1 &&
                        confirm('Envoyer la réponse ?')) document.body.innerHTML = '<h1>Score final : 1/1</h1>';
                };
                </script></main>""")
        elif path in {"/live-a", "/live-b"}:
            color = "#c8ebf8" if path == "/live-a" else "#f8dfc8"
            self.reply(f"""<body style="background:{color};font:30px Segoe UI;padding:7%">
                <h1>Live lesson {path[-1].upper()}</h1>
                <div style="background:#355785;height:75px;width:20%"></div>
                <script>let n = 0; setInterval(() => {{
                    document.querySelector('div').style.width = (20 + (++n % 70)) + '%';
                }}, 200)</script>""")
        elif path == "/course-notes":
            self.reply("""<main><h1>1.7.6 Cloud</h1>
                <p>Les services de cloud hybride combinent des ressources publiques et privées.</p>
                <p hidden>Contenu invisible qui ne doit pas être conservé dans les notes du cours.</p>
                <video width="160" height="90"></video><a href="/lesson-question">Continuer</a></main>""")
        elif path == "/lesson-question":
            self.reply("""<main><h1>Question 1</h1><p>Quel cloud utilise des ressources privées et publiques ?</p>
                <label><input type="radio">Hybride</label><p>Test de mémoire terminé</p></main>""")
        elif path == "/v1/models":
            self.server.models_requested.set()
            self.server.release_models.wait(timeout=8)
            self.reply('{"data":[{"id":"qwen-test"}]}', kind="application/json")
        elif path == "/locked/v1/models":
            self.send_error(401, "API key required")
        elif path in {"/sso", "/sso-two-step"}:
            self.send_response(302)
            stage = "sso-sign-in" if path == "/sso" else "sso-email"
            self.send_header("Location", f"http://localhost:{self.server.server_port}/{stage}")
            self.end_headers()
        elif path == "/sso-email":
            self.reply("""<div id="auth"></div><script>
                document.querySelector('#auth').attachShadow({mode:'open'}).innerHTML =
                    '<form method="post"><label for="account">Email *</label>' +
                    '<input id="account" name="account" type="text" autocomplete="off" required>' +
                    '<button type="submit">Login</button></form>';
                </script>""")
        elif path == "/sso-password":
            self.reply("""<form method="post"><label for="secret">Password</label>
                <input id="secret" name="secret" type="password" required>
                <button type="submit">Login</button></form>""")
        elif path == "/sso-sign-in":
            self.reply("""<form style="position:fixed;top:24px;left:40px">
                <input id="username" type="email" autocomplete="username">
                <label for="password">Sign in</label>
                <input id="password" type="password" autofocus>
                <button>Continue</button>
                <script>
                document.querySelector('form').onsubmit = (event) => {
                    event.preventDefault();
                    if (document.querySelector('#password').value === 'demo') {
                        location.replace('http://127.0.0.1:' + location.port + '/cases');
                    }
                };
                </script></form>""")
        elif path == "/paires":
            self.reply("""<h1>Association par clics</h1><p>Parcours de vocabulaire · 3 modules sur 10 terminés</p>
                <style>
                .matching {display:grid;grid-template-columns:230px 230px;gap:40px}
                .card {cursor:pointer;border:1px solid #444;padding:10px;margin-bottom:8px}
                [aria-selected=true] {background:#bbecff}
                </style>
                <div class="matching">
                  <section><h2>Catégories</h2><div class="card" draggable="true">Fruits</div>
                    <div class="card">Légumes</div></section>
                  <section><h2>Possibilités</h2><div class="card">Pomme</div>
                    <div class="card">Carotte</div></section>
                </div>
                <p id="matches"></p><input type="button" value="Valider">
                <script>
                let category, drags = 0;
                const groups = document.querySelectorAll('section');
                const matches = new Map(), expected = {Fruits:'Pomme', Légumes:'Carotte'};
                groups[0].addEventListener('dragstart', e => { drags++; e.dataTransfer.setData('text/plain', 'category'); });
                groups[0].addEventListener('click', e => {
                    if (!e.target.matches('.card')) return;
                    groups[0].querySelectorAll('[aria-selected]').forEach(x => x.removeAttribute('aria-selected'));
                    category = e.target.textContent;
                    e.target.setAttribute('aria-selected', 'true');
                    groups[1].innerHTML = groups[1].innerHTML;
                });
                groups[1].addEventListener('click', e => {
                    if (!category || !e.target.matches('.card')) return;
                    matches.set(category, e.target.textContent);
                    document.querySelector('#matches').textContent = Array.from(matches, ([a,b]) => a + ' → ' + b).join(' · ');
                });
                document.querySelector('input').onclick = () => {
                    const correct = Object.entries(expected).every(([a,b]) => matches.get(a) === b);
                    document.body.innerHTML = '<h1>' + (correct ? 'Toutes les associations sont confirmées'
                        : 'Association incorrecte') + '</h1><p>Gestes de glissement exécutés : ' + drags + '</p>';
                };
                </script>""")
        elif path == "/iframe-paires":
            self.reply(f'<iframe hidden src="/paires"></iframe>'
                       f'<iframe title="Quiz" width="1000" height="700" '
                       f'src="http://localhost:{self.server.server_port}/paires-hors-ecran"></iframe>')
        elif path == "/paires-hors-ecran":
            self.reply("""<div id="widget"></div><template id="quiz">
                <h1>Association dans un panneau</h1>
                <button aria-expanded="false">Plan du cours</button>
                <main style="width:630px;height:340px;overflow:auto">
                  <p>Associez chaque destination à sa catégorie.</p>
                  <canvas width="460" height="440"></canvas><div style="height:45px"></div>
                  <div style="display:grid;grid-template-columns:1fr 1fr;gap:32px">
                    <section><h2><strong>Catégories :</strong></h2>
                      <article><div class="tile"><span>Fruits</span><span>A</span></div></article>
                      <article><div class="tile"><span>Légumes</span><span>B</span></div></article>
                    </section>
                    <section><h2><strong>Possibilités :</strong></h2>
                      <article><div class="tile"><span>Carotte</span></div></article>
                      <article><div class="tile"><span>Pomme</span></div></article>
                    </section>
                  </div><button id="submit">Valider</button><output></output>
                </main>
                <style>.tile {border:1px solid grey;height:48px;padding:8px} .tile span {margin-right:8px}</style>
                </template>
                <script>
                const quiz = document.querySelector('#widget').attachShadow({mode:'open'});
                quiz.append(document.querySelector('#quiz').content.cloneNode(true));
                const diagram = quiz.querySelector('canvas').getContext('2d');
                diagram.font = '32px sans-serif';
                diagram.fillText('Fruits et légumes', 15, 80);
                const categories = [...quiz.querySelectorAll('section:first-child .tile')];
                const possibilities = [...quiz.querySelectorAll('section:last-child .tile')];
                const chosen = new Map();
                let selected;
                for (const tile of categories) tile.onclick = ({isTrusted}) => { if (isTrusted) selected = tile; };
                for (const tile of possibilities) tile.onclick = ({isTrusted}) => {
                    if (isTrusted && selected) {
                        chosen.set(selected, tile);
                        tile.style.backgroundColor = 'orange';
                        selected = null;
                    }
                };
                quiz.querySelector('#submit').onclick = () => {
                    quiz.innerHTML = chosen.get(categories[0]) === possibilities[1] &&
                        chosen.get(categories[1]) === possibilities[0] ? '<h1>Associations validées</h1>' : 'Erreur';
                };
                const outline = quiz.querySelector('button');
                setInterval(() => outline.setAttribute('aria-expanded', outline.getAttribute('aria-expanded') === 'false'), 75);
                </script>""")
        elif path == "/raisonnement":
            self.reply('<h1>Parcours de raisonnement</h1><a href="/quiz-retour">Ouvrir le quiz de raisonnement</a>')
        elif path == "/quiz-retour":
            self.reply("""<h1>Question du quiz de raisonnement</h1>
                <p>Quel entier est pair ?</p>
                <label><input id="three" type="radio" name="answer">Trois</label>
                <label><input id="four" type="radio" name="answer">Quatre</label>
                <button>Soumettre</button><p role="status"></p>
                <script>
                document.querySelector('button').onclick = () => {
                    if (document.querySelector('#four').checked) {
                        document.body.innerHTML = '<h1>Quiz de raisonnement réussi</h1>';
                    } else {
                        document.querySelector('[role=status]').innerText = 'Réponse incorrecte.';
                    }
                };
                </script>""")
        elif path == "/soumettre-iframe":
            self.reply(f'<div style="height:1100px"></div><iframe title="Quiz" width="1000" height="700" '
                       f'src="http://localhost:{self.server.server_port}/soumettre"></iframe>')
        elif path == "/soumettre":
            self.reply("""<h1>Question 10 du test de confirmation</h1>
                <label><input type="radio" checked>Choix de test</label>
                <button>Soumettre</button>
                <script>
                let submissions = 0;
                document.querySelector('button').onclick = () => {
                    if (confirm('Soumettre la réponse à la question ?')) {
                        ++submissions;
                        document.body.innerHTML = '<h1>Question 11 · ' + submissions + ' validation</h1>';
                    }
                };
                </script>""")
        elif path == "/no-submit-effect":
            skip = ('<button onclick="document.body.innerText=\'Parcours terminé · 2 modules validés\'">'
                    'Question suivante</button>' if self.server.allow_skip else "")
            self.reply("""<h1>Question 10 du test de confirmation</h1>
                <input type=radio checked><button onclick="fetch('/count-submit')">Soumettre</button>""" + skip)
        elif path == "/stuck":
            self.server.reloads += 1
            self.reply("<h1>Question bloquée</h1>" if self.server.reloads < 3 else "<h1>QCM terminé · 100 %</h1>")
        elif path == "/context":
            self.reply("""<h1>Test du contexte</h1><label><input type="checkbox">A</label>
                        <label><input type="checkbox">B</label><p>Fin du test</p>""")
        elif path == "/active-question":
            previous = "".join(f'<label><input type="radio" name="old-{i}" checked>Ancien choix {i}</label>'
                               for i in range(110))
            self.reply(f"""<div style="position:absolute; left:-10000px; width:200px">{previous}</div>
                <main><h1>Question 18</h1><p>Quel choix faut-il conserver ?</p>
                <label><input type="radio" name="current" checked>Réponse attendue</label>
                <label><input type="radio" name="current">Autre réponse</label></main>
                <button type="button" onclick="document.body.innerText=document.querySelector('[name=current]').checked
                    ? 'Réponse conservée' : 'Réponse changée'">Soumettre</button>""")
        elif path == "/count-submit":
            self.server.submit_count += 1
            self.reply("ok", kind="text/plain")
        elif path == "/reload-quiz-frame":
            self.reply(f'<iframe title="Quiz" width="1000" height="700" '
                       f'src="http://localhost:{self.server.server_port}/reload-quiz"></iframe>')
        elif path == "/successive-questions":
            self.reply("""<main><h1>Question de stabilité 1</h1><button>Question suivante</button></main>
                <nav aria-label="Navigation"></nav>
                <script>
                let number = 1;
                document.querySelector('button').onclick = () => {
                    ++number;
                    document.querySelector('h1').textContent = 'Question de stabilité ' + number;
                    if (number !== 6) return;
                    document.querySelector('main').innerHTML = '<h1>Question de stabilité 6</h1>' +
                        '<div style="height:120px;overflow-y:auto"><div style="height:400px"></div>' +
                        '<label><input type="checkbox">Dernière option à cocher</label></div>';
                    document.querySelector('nav').innerHTML = '<button>Menu</button>'.repeat(95);
                    document.querySelector('input').onchange = () => {
                        document.body.innerHTML = '<h1>Six questions vérifiées</h1>';
                    };
                };
                </script>""")
        elif path == "/reload-post":
            self.reply('<form method="post"><input name="answer" value="test"><button>Soumettre</button></form>')
        elif path == "/reload-quiz":
            self.reply("""<h1>Question 14 du test de rechargement</h1>
                <label><input type="radio" checked>Choix de test</label>
                <button>Soumettre</button>
                <script>
                function showNext() {
                    document.body.innerHTML = '<h1>Question 15 · ' + sessionStorage.submissions +
                        ' validation</h1><button>Terminer le test de rechargement</button>';
                    document.querySelector('button').onclick = () => {
                        document.body.innerHTML = '<h1>Test de rechargement terminé</h1>';
                    };
                }
                if (sessionStorage.submissions) showNext();
                else document.querySelector('button').onclick = () => {
                    if (confirm('Soumettre la réponse à la question ?')) {
                        sessionStorage.submissions = Number(sessionStorage.submissions || 0) + 1;
                        showNext();
                    }
                };
                </script>""")
        elif path == "/replaced-choice":
            self.reply("""<h1>Question</h1><label><input type="checkbox">Deux</label>
                <script>document.querySelector('label').onclick = () => {
                    document.querySelector('input').replaceWith(document.createElement('input'));
                    document.querySelector('input').type = 'checkbox';
                };</script>""")
        elif path == "/cases":
            self.reply("""<textarea readonly>Quel nombre est pair ?</textarea>
                <input type="checkbox" id="answer" style="position:absolute;opacity:0;pointer-events:none">
                <label for="answer">Deux</label>
                <input type="button" value="Valider">
                <input type="text" readonly hidden id="score">
                <script>
                const answer = document.querySelector('#answer'), score = document.querySelector('#score');
                let trusted = false, first = true;
                answer.addEventListener('click', event => {
                    if (first) { first = false; event.preventDefault(); }
                    else trusted = event.isTrusted;
                });
                document.querySelector('input[type=button]').addEventListener('click', () => {
                    score.value = trusted && answer.checked ? 'Score final : 1/1' : 'Score final : 0/1';
                    score.hidden = false;
                });
                </script>""")
        elif path == "/gestes":
            self.reply("""<h1>Association visuelle</h1>
                <div style="display:flex;gap:12px">
                  <div draggable="true" style="background:orange;padding:12px">Carte Atlas</div>
                  <div data-drop-target style="background:#ddd;padding:12px">Zone Atlas</div>
                  <div data-drop-target style="background:#ddd;padding:12px">Zone inactive</div>
                </div>
                <canvas width="520" height="180" style="position:absolute;top:125px;left:15px"></canvas>
                <button style="position:absolute;top:330px;left:15px">Vérifier l’association</button>
                <script>
                const card = document.querySelector('[draggable]');
                const zone = document.querySelector('[data-drop-target]');
                card.addEventListener('dragstart', e => e.dataTransfer.setData('text/plain', 'Atlas'));
                zone.addEventListener('dragover', e => e.preventDefault());
                zone.addEventListener('drop', e => { e.preventDefault(); zone.textContent = 'Atlas déposé'; });
                const canvas = document.querySelector('canvas'), ctx = canvas.getContext('2d');
                let held = false, placed = false;
                function paint() {
                  ctx.fillStyle = '#fff'; ctx.fillRect(0,0,520,180);
                  ctx.fillStyle = '#00266d'; ctx.fillRect(345,35,135,105);
                  ctx.fillStyle = '#ff8010'; ctx.fillRect(placed ? 355 : 35,45,95,85);
                }
                paint();
                canvas.addEventListener('pointerdown', e => { held = e.offsetX < 140; });
                canvas.addEventListener('pointerup', e => {
                    if (held && e.offsetX > 345) { placed = true; paint(); }
                    held = false;
                });
                document.querySelector('button').onclick = () => {
                  document.body.innerHTML = placed && zone.textContent === 'Atlas déposé'
                    ? '<h1>Associations validées</h1>' : '<h1>Placement incorrect</h1>';
                };
                </script>""")
        elif path == "/tour":
            self.reply("""<h1>Question ancienne</h1><button onclick="document.body.innerText='Action périmée exécutée'">Ancienne réponse</button>
                <script>
                const poll = setInterval(async () => {
                  if (await (await fetch('/etat', {cache:'no-store'})).text() === 'nouvelle') {
                    clearInterval(poll);
                    document.querySelector('h1').textContent = 'Nouvelle question';
                    const button = document.querySelector('button');
                    button.textContent = 'Bonne réponse';
                    button.onclick = () => { document.body.innerText = 'Nouvelle réponse validée'; };
                  }
                }, 70);
                </script>""")
        elif path == "/etat":
            self.reply("nouvelle" if self.server.change_question.is_set() else "ancienne", kind="text/plain")
        elif path in {"/a", "/b", "/connexion"}:
            account = path[1:]
            self.reply(f'<h1>Quiz {account}</h1><a href="/quiz?compte={account}">Ouvrir le QCM</a>',
                       cookie=f"quiz_account={account}; HttpOnly; Path=/")
        elif path == "/quiz":
            account = query["compte"][0]
            if self.headers.get("Cookie") != f"quiz_account={account}":
                self.reply("<h1>Mauvais profil</h1>")
                return
            self.reply(f'<h1>Question radio</h1><form action="/module"><fieldset><legend>Combien font 2 + 2 ?</legend>'
                       f'<input type="hidden" name="compte" value="{account}">'
                       '<label><input type="radio" name="reponse" value="4" required> Quatre</label>'
                       '<label><input type="radio" name="reponse" value="3"> Trois</label>'
                       '<button>Valider la réponse</button></fieldset></form>')
        elif path == "/module" and query.get("reponse") == ["4"]:
            account = query["compte"][0]
            if account == "b":
                self.reply("<h1>QCM terminé · 100 %</h1>")
            else:
                self.reply(f'<h1>Module suivant</h1><iframe src="/liste?compte={account}" title="Second QCM"></iframe>')
        elif path == "/liste":
            self.reply('<form action="/bilan"><h1>Question avec liste</h1>'
                       '<label>La Terre tourne autour de<select name="astre">'
                       '<option value="">Choisir</option><option value="soleil">Soleil</option>'
                       '<option value="lune">Lune</option></select></label>'
                       '<button>Valider le module</button></form>')
        elif path == "/bilan" and query.get("astre") == ["soleil"]:
            self.reply("<h1>Parcours terminé · 2 modules validés</h1>")
        else:
            self.reply("<h1>Réponse incorrecte</h1>")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        path = urlsplit(self.path).path
        if path == "/reload-post":
            self.server.post_submissions.append(body)
            self.reply("<h1>Réponse reçue</h1>")
            return
        if path in {"/sso-email", "/sso-password"}:
            data = parse_qs(body.decode("utf-8"))
            self.server.sign_in_submissions.append((path, data))
            if path == "/sso-email" and data.get("account") == ["user@example.test"]:
                location = "/sso-password"
            elif path == "/sso-password" and data.get("secret") == ["demo"]:
                location = f"http://127.0.0.1:{self.server.server_port}/cases"
            else:
                self.send_error(403)
                return
            self.send_response(303)
            self.send_header("Location", location)
            self.end_headers()
            return
        request = json.loads(body)
        content = request["messages"][-1]["content"]
        if not isinstance(content, list) or not content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/"):
            self.send_error(422, "Capture JPEG requise")
            return
        self.server.vision_seen.set()
        content = content[0]["text"]
        data = json.loads(content.split("\nYour previous action", 1)[0])
        text = " ".join(zone["text"] for zone in data["areas"])
        controls = [control for zone in data["areas"] for control in zone["controls"]]

        def find(prefix):
            return next(control for control in controls if control["label"].startswith(prefix))

        def click(label):
            return {"action": "click", "target": find(label)["id"]}

        if "Retry fixture" in text:
            self.server.stream_requests.append((time.monotonic(), text))
            attempt = len(self.server.stream_requests)
            if attempt <= self.server.failures_before_success:
                # Even a complete-looking action must be discarded on stream failure.
                partial = {"choices": [{"delta": {"content": json.dumps({"action": "click", "target": 1})}}]}
                if attempt == 2:
                    self.send_error(503)
                else:
                    stream = "data: " + json.dumps(partial) + "\n\n"
                    if attempt != 3:
                        stream += 'data: {"error":{"message":"server unavailable"}}\n\n'
                    self.reply(stream, kind="text/event-stream")
                return
            action = {"action": "done", "evidence": "Retry fixture complete"}
        elif "Question bloquée" in text:
            self.server.reasoning_requests.append((data, request["chat_template_kwargs"]["reasoning_effort"]))
            action = {"action": "blocked", "note": "The choices are missing."}
        elif "Test du contexte" in text:
            self.server.batch_requests.append(data)
            action = ({"action": "done", "evidence": "Fin du test"} if find("B").get("state") else
                      {"action": "batch", "actions": [click("A"), click("B")]})
        elif "Question groupée" in text:
            self.server.batch_requests.append(data)
            action = {"action": "batch", "actions": [
                click("Deux"), click("Quatre"), {"action": "choose", "target": find("Parité")["id"], "option": 1},
                click("Envoyer")], "answer": "Deux et quatre sont pairs.", "progress": None,
                "needs_review": self.server.correct_on_review and not data.get("answerReview")}
        elif "Live lesson" in text:
            self.server.live_requests.append(text)
            action = {"action": "wait", "seconds": 300}
        elif "1.7.6 Cloud" in text:
            self.server.lesson_requests.append((time.monotonic(), data))
            action = {"action": "wait", "seconds": 1} if not data["recentHistory"] else click("Continuer")
        elif "Test de mémoire terminé" in text:
            self.server.lesson_requests.append((time.monotonic(), data))
            action = {"action": "done", "evidence": "Test de mémoire terminé"}
        elif "Ouvrir le quiz de raisonnement" in text:
            self.server.reasoning_requests.append((data, request.get("chat_template_kwargs")))
            action = click("Ouvrir le quiz de raisonnement")
        elif "Quiz de raisonnement réussi" in text:
            action = {"action": "done", "evidence": "Quiz de raisonnement réussi"}
        elif "Question du quiz de raisonnement" in text:
            effort = request.get("chat_template_kwargs")
            self.server.reasoning_requests.append((data, effort))
            if self.server.correct_on_review and find("Trois").get("state") and data.get("answerReview"):
                action = click("Quatre")
            elif find("Quatre").get("state") or find("Trois").get("state") and "Réponse incorrecte." not in text:
                action = click("Soumettre")
            elif "Réponse incorrecte." in text:
                action = click("Quatre")
            else:
                action = click("Trois")
        elif "Question 10 du test de confirmation" in text or "Question 14 du test de rechargement" in text:
            if data.get("unconfirmedSubmission"):
                self.server.reasoning_requests.append((data, request["chat_template_kwargs"]["reasoning_effort"]))
            # Deliberately propose a duplicate. The runtime must protect the first submission.
            action = click("Soumettre")
        elif "Question 15 · 1 validation" in text:
            action = click("Terminer le test de rechargement")
        elif "Question de stabilité 6" in text:
            self.server.clipped_choice_in_view = find("Dernière option à cocher")["visible"]
            action = click("Dernière option à cocher")
        elif "Question de stabilité" in text:
            action = click("Question suivante")
        elif "Six questions vérifiées" in text:
            action = {"action": "done", "evidence": "Six questions vérifiées"}
        elif "Test de rechargement terminé" in text:
            action = {"action": "done", "evidence": "Test de rechargement terminé"}
        elif "Question 11 · 1 validation" in text:
            action = {"action": "done", "evidence": "Question 11 · 1 validation"}
        elif "Toutes les associations sont confirmées" in text:
            self.server.match_result = text
            action = {"action": "done", "evidence": "Toutes les associations sont confirmées"}
        elif "Association dans un panneau" in text:
            self.server.batch_requests.append(data)
            self.server.diagram_seen |= len(request["messages"][-1]["content"]) > 2
            if len(self.server.batch_requests) == 1:
                action = {"action": "scroll", "region": 0}
            elif len(self.server.batch_requests) == 2:
                action = {"action": "match", "pairs": [
                    {"source": find("Fruits")["id"], "destination": find("Pomme")["id"]},
                    {"source": find("Légumes")["id"], "destination": find("Carotte")["id"]}],
                    "answer": "Fruits → Pomme, Légumes → Carotte", "note": "La pomme est un fruit."}
            else:
                action = click("Valider")
        elif "Association par clics" in text:
            self.server.match_requests.append((data, request.get("chat_template_kwargs")))
            attempt = len(self.server.match_requests)
            if attempt == 1:
                action = {"action": "drag", "source": find("Fruits")["id"], "destination": find("Pomme")["id"],
                          "progress": {"percent": 100, "basis": "Un résultat encore absent."}}
            elif "Fruits → Pomme" not in text:
                action = {"action": "drag", "source": find("Fruits")["id"], "destination": find("Pomme")["id"],
                          "progress": {"percent": 30, "basis": "3 modules sur 10 terminés"}}
            elif "Légumes → Carotte" not in text:
                action = {"action": "pair", "source": find("Légumes")["id"], "destination": find("Carotte")["id"]}
            else:
                action = click("Valider")
        elif "Score final : 1/1" in text:
            action = {"action": "done", "evidence": "Score final : 1/1"}
        elif "Quel nombre est pair ?" in text:
            action = click("Valider") if find("Deux").get("state") else click("Deux")
        elif "Association visuelle" in text:
            if "Atlas déposé" not in text:
                target = ("Zone Atlas" if "no visible change" in content else "Zone inactive")
                action = {"action": "drag", "source": find("Carte Atlas")["id"], "destination": find(target)["id"]}
            elif sum(row.get("action") == "drag" and bool(row.get("observedResult"))
                     for row in data["recentHistory"]) == 2:
                action = click("Vérifier l’association")
            else:
                action = {"action": "drag", "source": {"x": 74, "y": 260},
                          "destination": {"x": 320, "y": 264}}
        elif "Question ancienne" in text:
            self.server.old_question_requests += 1
            self.server.change_question.set()
            time.sleep(0.65)
            action = click("Ancienne réponse")
        elif "Nouvelle question" in text:
            action = click("Bonne réponse")
        elif "Associations validées" in text or "Nouvelle réponse validée" in text:
            action = {"action": "done", "evidence": text.strip()}
        elif "Ouvrir le QCM" in text:
            if self.server.barrier and ("Quiz b" in text or "Quiz a" in text):
                self.server.barrier.wait(timeout=15)
            action = click("Ouvrir le QCM")
        elif "Question radio" in text:
            if getattr(self.server, "group_radio", False) and not find("Quatre").get("state"):
                action = {"action": "batch", "actions": [click("Quatre"),
                          click("Soumettre" if "Soumettre" in text else "Valider la réponse")]}
                self.server.batch_requests.append(data)
            else:
                action = click("Valider la réponse") if find("Quatre").get("state") else click("Quatre")
        elif "Question avec liste" in text:
            select = next(control for control in controls if control["kind"] == "select")
            action = click("Valider le module") if select["options"][1]["selected"] else {
                "action": "choose", "target": select["id"], "option": 1}
        elif "QCM terminé" in text or "Parcours terminé" in text:
            if self.server.invalid_evidence and not self.server.invalid_evidence_checked:
                self.server.invalid_evidence_checked = True
                action = {"action": "done", "evidence": "Réussite imaginaire"}
            else:
                action = {"action": "done", "evidence": text.strip().split("\n")[-1]}
                if "Parcours terminé" in text:
                    action["evidence"] = "Parcours terminé · 2 modules validés"
        else:
            action = {"action": "blocked", "note": text}
        if request.get("stream") and action["action"] == "match":
            def sse(delta):
                return "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(sse({"reasoning_content": "Catégories visibles dans le texte."}).encode("utf-8"))
            self.wfile.flush()
            time.sleep(0.18)
            self.wfile.write((sse({"content": json.dumps(action)}) + "data: [DONE]\n\n").encode("utf-8"))
        else:
            self.reply(json.dumps({"choices": [{"message": {"content": json.dumps(action)}}]}),
                       kind="application/json")


class UsageTests(unittest.IsolatedAsyncioTestCase):
    def test_usage_recovers_after_storage_failure(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(config, "DATA_DIR", Path(tmp)))
        snapshots = []
        queue = AIQueue(1, snapshots.append)
        other = AIQueue(1, snapshots.append)
        payload = {"usage": {"prompt_tokens": 10, "completion_tokens": 2}}
        with patch("cqmaster.usage.sqlite3.connect", side_effect=OSError):
            queue.record_usage(payload)
        self.assertFalse(snapshots[-1]["usage"]["saved"])
        other.record_usage(payload)
        queue.record_usage(payload)
        usage = snapshots[-1]["usage"]
        self.assertTrue(usage["saved"])
        self.assertEqual(usage["total"]["input"], 30)
        self.assertEqual(usage["current"]["input"], 20)

    async def test_usage_across_restarts(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(config, "DATA_DIR", Path(tmp)))
        snapshots = []
        queue = AIQueue(1, snapshots.append)
        action = json.dumps({"action": "wait", "seconds": 5})
        chunk = {"choices": [{"delta": {"content": action}, "finish_reason": "stop"}]}
        final = {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 15}}
        stream = "".join(f"data: {json.dumps(item)}\n\n" for item in (chunk, final, final)) + "data: [DONE]\n"
        responses = [
            httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"}),
            httpx.Response(400, text="Unknown stream_options"),
            httpx.Response(200, json={"choices": [{"message": {"content": action}}],
                                      "usage": {"total_tokens": 35, "completion_tokens": 5}}),
        ]
        requests = []

        def send(request):
            requests.append(json.loads(request.content))
            return responses.pop(0)

        async with LocalModel(config.Settings(), queue=queue) as model:
            await model.client.aclose()
            model.client = httpx.AsyncClient(base_url="https://test.invalid/", transport=httpx.MockTransport(send))
            for step in (1, 2):
                await model.decide({"areas": []}, b"", step=step)
        self.assertTrue(requests[0]["stream_options"]["include_usage"])
        self.assertNotIn("stream_options", requests[2])
        self.assertTrue(requests[2]["stream"])
        totals = snapshots[-1]["usage"]["total"]
        self.assertEqual(totals, dict(input=150, output=20, requests=2, missing=0, unsplit=0))
        restarted = AIQueue(1, snapshots.append)
        self.assertEqual(snapshots[-1]["usage"]["total"], totals)
        restarted.record_usage({"timings": {"prompt_n": 12, "predicted_n": 4}})
        restarted.record_usage({"usage": {"total_tokens": 30}})
        restarted.record_usage({"usage": {"prompt_tokens": -2}})
        self.assertEqual(snapshots[-1]["usage"]["current"],
                         dict(input=12, output=4, requests=3, missing=1, unsplit=30))


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_discovery_and_vision_request(self):
        for name, address in config.PROVIDERS.items():
            settings = config.Settings(api=address, model="demo-vision", api_key="test-key")
            with self.subTest(provider=name):
                requests = []

                def send(request):
                    requests.append(request)
                    if request.method == "GET":
                        return httpx.Response(200, json={"data": [{"id": settings.model}]})
                    message = {"content": '{"action":"wait","seconds":1}'}
                    return httpx.Response(200, json={"choices": [{"message": message}]})

                with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=send):
                    async with LocalModel(settings) as model:
                        self.assertEqual(await model.list_models(), [settings.model])
                        action = await model.decide({"areas": [], "mode": "goal"}, b"image", step=1)
                self.assertEqual(action["action"], "wait")
                self.assertEqual([str(r.url) for r in requests], [address + "/models", address + "/chat/completions"])
                self.assertEqual(requests[1].headers["Authorization"], "Bearer test-key")
                body = json.loads(requests[1].content)
                self.assertEqual(body["messages"][1]["content"][1]["type"], "image_url")
                if name in config.HOSTED_PROVIDERS:
                    self.assertEqual(body["response_format"]["type"], "json_object")

    def test_chrome_close_waits_for_exiting_process(self):
        for exited in (True, False):
            with self.subTest(exited=exited), patch("cqmaster.chrome_pipe._winapi") as windows:
                pipe = ChromePipe.__new__(ChromePipe)
                pipe.process, pipe.reader, pipe.writer = 42, Mock(), Mock()
                windows.WaitForSingleObject.side_effect = [
                    windows.WAIT_TIMEOUT, 0 if exited else windows.WAIT_TIMEOUT,
                ]
                windows.TerminateProcess.side_effect = PermissionError()
                if exited:
                    pipe.close()
                else:
                    with self.assertRaises(PermissionError):
                        pipe.close()
                windows.CloseHandle.assert_called_once_with(42)
                self.assertIsNone(pipe.process)

    async def test_browser_retry_reopens_until_available(self):
        session = Session(config.Mission("Restart", "https://example.org"), lambda *_: None)
        with (patch.object(session, "run_browser", side_effect=[BrowserError("Offline")] * 6 + [None]) as run,
              patch.object(session, "timed_wait", new_callable=AsyncMock) as wait):
            await session.run(config.Settings(), False)
        self.assertEqual(run.await_count, 7)
        self.assertEqual([call.args[0] for call in wait.await_args_list], [5, 15, 30, 60, 60, 60])

    def test_batch_delay_is_a_minimum_and_count_includes_each_gesture(self):
        mission = config.Mission("Delay", "https://example.org")
        self.assertEqual(mission.batch_delay, 1)
        mission.answer_delay = 4
        self.assertEqual(mission.batch_delay, 4)
        self.assertEqual(Session.action_count({"action": "pair"}), 2)
        self.assertEqual(Session.action_count({"action": "match", "pairs": [{}, {}]}), 4)
        self.assertEqual(Session.action_count({"action": "batch", "actions": [{}, {}, {}]}), 3)

    async def test_cancelled_click_releases_mouse(self):
        tab = Tab(None, "quiz", "https://example.org")
        with patch.object(Tab, "mouse", new_callable=AsyncMock) as mouse:
            clicking = asyncio.create_task(tab.click(12, 14, hold=2))
            await asyncio.sleep(.01)
            clicking.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await clicking
            self.assertEqual([call.args[0] for call in mouse.await_args_list], ["mousePressed", "mouseReleased"])

    def test_batch_format_and_json_fallback(self):
        controls = [{"id": 1, "submit": True, "disabled": True}, {"id": 2, "kind": "button"},
                    {"id": 3, "kind": "radio", "state": False}, {"id": 4, "options": [{"index": 1}]}]
        branches = action_format(True, controls)["json_schema"]["schema"]["anyOf"]
        batch = next(b for b in branches if b["properties"]["action"]["enum"] == ["batch"])
        self.assertIn("progress", batch["required"])
        variants = batch["properties"]["actions"]["items"]["anyOf"]
        self.assertEqual([v["properties"]["target"]["enum"] for v in variants], [[1, 3], [4]])
        click = {"action": "click", "target": 3}
        submit = {"action": "click", "target": 1}
        for items in (None, [], [click], [click, click], [click, {"action": "back"}], [click, 2],
                      [click, dict(submit, target=True)], [click, dict(submit, submit=True)],
                      [click, {"action": "choose", "target": 4}], [dict(click, target=i) for i in range(13)]):
            with self.subTest(items=items), self.assertRaises(ModelError):
                decode_action(json.dumps({"action": "batch", "actions": items}))

    def test_batch_rebinds_ids_and_checks_all_selections(self):
        obs = Observation(None, None)
        def checkbox(label):
            return {"kind": "checkbox", "label": label, "state": False}

        one, two, three = map(checkbox, ("One", "Two", "Three"))
        obs.targets = {i: ("frame", None, i, item) for i, item in enumerate((one, two, three), 1)}
        actions = [{"action": "click", "target": n} for n in (1, 2)]
        batch = AnswerBatch(obs, actions)
        current = Observation(None, None)
        current.targets = {8: ("frame", None, 1, dict(one, state=True)), 9: obs.targets[2], 10: obs.targets[3]}
        self.assertEqual(batch.resolve(current, 1), {"action": "click", "target": 9})
        current.targets[9] = ("frame", None, 2, dict(two, state=True))
        self.assertIsNone(batch.resolve(current, 2))
        current.targets[10] = ("frame", None, 3, dict(three, state=True))
        with self.assertRaisesRegex(InvalidAction, "Other selections"):
            batch.resolve(current, 2)
        two["form"] = 2
        with self.assertRaises(InvalidAction):
            AnswerBatch(obs, actions)
        obs.targets[2] = obs.targets[1]
        with self.assertRaisesRegex(InvalidAction, "ambiguous"):
            AnswerBatch(obs, actions)

    async def test_wait_validation_and_manual_interrupt(self):
        for value in (0, -5, True, 1.5, "12", 3601):
            with self.assertRaises(ModelError):
                decode_action(json.dumps({"action": "wait", "seconds": value}))
        session = Session(config.Mission("Test", "https://example.org"), lambda *_: None)
        task = asyncio.create_task(session.timed_wait(3600, session.revision))
        await asyncio.sleep(.01)
        session.set_manual("paused")
        with self.assertRaises(PageChanged):
            await asyncio.wait_for(task, 1)

    def test_require_enabled_current_targets(self):
        controls = [{"id": 69, "disabled": True}, {"id": 73}, {"id": 80, "options": [{"index": 0}]}]
        for goal in (False, True):
            branches = action_format(goal, controls)["json_schema"]["schema"]["anyOf"]
            actions = {b["properties"]["action"]["enum"][0]: b for b in branches}
            for name, ids in (("click", [73, 80]), ("choose", [80])):
                self.assertEqual(actions[name]["properties"]["target"]["enum"], ids)
                self.assertIn("target", actions[name]["required"])
                self.assertEqual(goal, "progress" in actions[name]["required"])
        for payload in ('{"action":"click","answer":"Envoyer"}', '{"action":"click","target":true}'):
            with self.assertRaisesRegex(ModelError, "target"):
                decode_action(payload)

    async def test_cancel_stale_inference(self):
        session = Session(config.Mission("Test", "https://example.org"), lambda *_: None)
        observation = AsyncMock()
        observation.changed.return_value = True
        pending = asyncio.Event()
        canceled = asyncio.Event()

        async def generate():
            try:
                await pending.wait()
            finally:
                canceled.set()

        with self.assertRaises(PageChanged):
            await asyncio.wait_for(session.await_decision(generate(), observation, session.revision), 5)
        self.assertTrue(canceled.is_set())

    async def test_manual_takeover_releases_ai_slot_immediately(self):
        queue = AIQueue(1, lambda *_: None)
        session = Session(config.Mission("Test", "https://example.org"), lambda *_: None, queue)
        started = asyncio.Event()

        async def generate(_):
            started.set()
            await asyncio.Event().wait()

        request = queue.run("owner", "First", generate, lambda *_: None)
        decision = asyncio.create_task(session.await_decision(request, AsyncMock(), session.revision))
        await asyncio.wait_for(started.wait(), 1)
        session.set_manual("paused")
        with self.assertRaises(PageChanged):
            await asyncio.wait_for(decision, 1)
        self.assertFalse(queue.active)


class SessionSettings(unittest.TestCase):
    def test_provider_defaults_and_key_isolation(self):
        with TemporaryDirectory() as folder, patch.object(config, "DATA_DIR", Path(folder)), patch("cqmaster.ui.Runtime"):
            desktop = Desktop()
            self.assertEqual(desktop._settings.base, "http://localhost:8080/v1")
            self.assertEqual(desktop._settings.model, "")
            data = {"api": config.PROVIDERS["OpenAI"], "model": "vision", "key": "test-key"}
            self.assertEqual(desktop.save_settings(data), {"hasKey": True})
            saved, _ = config.load_config()
            self.assertEqual(saved.provider, "OpenAI")
            self.assertFalse(saved.api_key)
            self.assertNotIn("test-key", (Path(folder) / "config.json").read_text(encoding="utf-8"))
            self.assertTrue(saved.setup_error)
            data.update(key="", keepKey=True)
            self.assertEqual(desktop._settings_for(data).api_key, "test-key")
            data["api"] = config.PROVIDERS["Google Gemini"]
            self.assertFalse(desktop._settings_for(data).api_key)
            data["api"] = "https://example.test/gateway/v1"
            self.assertEqual(desktop.save_settings(data), {"hasKey": False})
            saved, _ = config.load_config()
            self.assertEqual((saved.provider, saved.base), ("Custom", data["api"]))

    def test_reasoning_setting_round_trips_and_defaults_for_existing_config(self):
        with TemporaryDirectory() as folder, patch.object(config, "DATA_DIR", Path(folder)):
            (Path(folder) / "config.json").write_text('{"settings":{},"missions":[]}', encoding="utf-8")
            self.assertEqual(config.load_config()[0].reasoning, "auto")
            config.save_config(config.Settings(reasoning="xhigh"), [])
            self.assertEqual(config.load_config()[0].reasoning, "xhigh")

    def test_session_reasoning_can_override_and_restore_global_default(self):
        with TemporaryDirectory() as folder, patch.object(config, "DATA_DIR", Path(folder)):
            path = Path(folder) / "config.json"
            path.write_text(json.dumps({
                "settings": {"reasoning": "low"},
                "missions": [{"name": "Voltaire", "url": "https://example.com"}],
            }), encoding="utf-8")
            desktop = Desktop()
            try:
                public = desktop.state(None, -1)["sessions"][0]
                self.assertEqual(public["reasoning"], "")
                data = {"id": public["id"], "name": public["name"], "url": public["url"],
                        "mode": public["mode"], "goal": public["goal"], "extra_sites": ""}
                desktop._event(public["id"], "state", "stopped")
                self.assertIn("error", desktop.save_mission({**data, "reasoning": "invalid"}))
                self.assertEqual(desktop.save_mission({**data, "reasoning": "xhigh"}), {"id": public["id"]})
                settings, missions = config.load_config()
                self.assertEqual(settings.reasoning, "low")
                self.assertEqual(missions[0].reasoning, "xhigh")
                public = desktop.state(public["id"], -1)["sessions"][0]
                self.assertEqual((public["reasoning"], public["state"]), ("xhigh", "stopped"))
                self.assertEqual(desktop.save_mission(data), {"id": public["id"]})
                self.assertEqual(config.load_config()[1][0].reasoning, "xhigh")
                self.assertEqual(desktop.save_mission({**data, "reasoning": ""}), {"id": public["id"]})
                self.assertEqual(config.load_config()[1][0].reasoning, "")
            finally:
                desktop._close()
                desktop._runtime.thread.join(3)
                desktop._runtime.loop.close()

    def test_netacad_default_and_updating_an_existing_sign_in_address(self):
        course = "https://www.netacad.com/courses/quiz"
        self.assertEqual(default_sign_in(course), "https://auth.netacad.com")
        old = config.Mission("NetAcad", course, login_origin="https://www.netacad.com", login_secret="encrypted")
        self.assertIn(config.origin("https://auth.netacad.com"), sign_in_origins(old))
        custom = config.Mission("NetAcad", course, login_origin="https://accounts.example.test", login_secret="encrypted")
        self.assertEqual(sign_in_origins(custom), {config.origin("https://accounts.example.test")})
        lookalike = "https://www.netacad.com.example.test/quiz"
        self.assertEqual(default_sign_in(lookalike), lookalike)
        with TemporaryDirectory() as temporary, patch.object(config, "DATA_DIR", Path(temporary)):
            config.save_config(config.Settings(), [old])
            desktop = Desktop()
            try:
                result = desktop.save_mission({"id": old.id, "name": old.name, "url": course, "mode": "goal",
                                               "goal": old.goal, "extra_sites": "", "login_origin": custom.login_origin})
                self.assertEqual(result, {"id": old.id})
                saved = config.load_config()[1][0]
                self.assertEqual(saved.login_origin, custom.login_origin)
                self.assertEqual(saved.login_secret, old.login_secret)
            finally:
                desktop._close()
                desktop._runtime.thread.join(3)
                desktop._runtime.loop.close()

    def test_deletion_removes_only_the_stopped_session_and_its_profile(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(config, "DATA_DIR", root), patch("cqmaster.ui.DATA_DIR", root):
                first = config.Mission("Atlas", "https://example.com")
                second = config.Mission("Boreal", "https://example.com")
                config.save_config(config.Settings(), [first, second])
                profile = root / "profils" / first.id
                other = root / "profils" / second.id
                for directory in (profile, other):
                    directory.mkdir(parents=True)
                    (directory / "Preferences").write_text("{}", encoding="utf-8")
                desktop = Desktop()
                try:
                    desktop._event(first.id, "state", "running")
                    self.assertIn("error", desktop.delete_mission(first.id))
                    self.assertTrue(profile.exists())
                    desktop._event(first.id, "state", "stopped")
                    with patch("cqmaster.ui.save_config", side_effect=OSError), self.assertLogs(level="ERROR"):
                        self.assertIn("error", desktop.delete_mission(first.id))
                    self.assertTrue(profile.exists())
                    self.assertEqual(desktop.delete_mission(first.id), {})
                    self.assertFalse(profile.exists())
                    self.assertTrue((other / "Preferences").is_file())
                    self.assertEqual([mission.id for mission in config.load_config()[1]], [second.id])
                    self.assertEqual([row["id"] for row in desktop.state(second.id, -1)["sessions"]], [second.id])
                    self.assertIn("error", desktop.save_mission({"id": first.id}))
                finally:
                    desktop._close()
                    desktop._runtime.thread.join(3)
                    desktop._runtime.loop.close()


class DesktopFlow(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        harness = cls.enterClassContext(TemporaryDirectory())
        cls.enterClassContext(patch.dict(os.environ, {"BH_HOME": harness}))

    async def asyncSetUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(config, "DATA_DIR", Path(tmp)))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        self.server.vision_seen = threading.Event()
        self.server.barrier = None
        self.server.invalid_evidence = False
        self.server.invalid_evidence_checked = False
        self.server.match_requests = []
        self.server.batch_requests = []
        self.server.reasoning_requests = []
        self.server.correct_on_review = False
        self.server.diagram_seen = False
        self.server.sign_in_submissions = []
        self.server.post_submissions = []
        self.server.match_result = ""
        self.server.change_question = threading.Event()
        self.server.old_question_requests = 0
        self.server.models_requested = threading.Event()
        self.server.release_models = threading.Event()
        self.server.release_models.set()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        self.settings = config.Settings(api=self.address, model="qwen-test")

    async def asyncTearDown(self):
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()

    async def test_stream_failure_retries_without_spending_steps(self):
        self.server.stream_requests = []
        self.server.failures_before_success = 7
        job = config.Mission("Retry", self.address + "/retry-stream", mode="auto", max_steps=1)
        queue = AIQueue(1, lambda _: None)
        events = []
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None,
                          queue)
        waits = []

        async def fast_wait(seconds, revision, label):
            self.assertFalse(queue.active)
            self.assertFalse(session.input_lock.locked())
            self.assertTrue(28 < seconds <= 30)
            waits.append(label)
            if len(waits) == 1:
                page, _ = await session.active_page(session.context)
                await page.command("Runtime.evaluate", {"expression":
                    "document.querySelector('main').append(' updated')"})

        with patch.object(session, "timed_wait", fast_wait):
            await asyncio.wait_for(session.run(self.settings, False), 75)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(waits, [f"AI retry #{n}" for n in range(1, 8)])
        self.assertEqual(len(self.server.stream_requests), 8)
        self.assertIn("updated", self.server.stream_requests[1][1])
        self.assertEqual({value[0] for kind, value in events if kind == "step"}, {1})
        self.assertFalse(any(kind == "pointer" for kind, _ in events))

    async def test_stream_retry_after_thirty_seconds(self):
        self.server.stream_requests = []
        self.server.failures_before_success = 1
        job = config.Mission("Reconnect", self.address + "/retry-stream", mode="auto", max_steps=1)
        events = []
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 90)
        self.assertEqual(events[-1], ("state", "done"), events)
        first, second = self.server.stream_requests
        self.assertGreaterEqual(second[0] - first[0], 30)
        self.assertIn(("phase", "AI retry #1 · 0:01"), events)
        self.assertEqual([value[0] for kind, value in events if kind == "step"], [1, 1])

    async def test_stream_retry_countdown_stops_immediately(self):
        self.server.stream_requests = []
        self.server.failures_before_success = 1
        job = config.Mission("Stop retry", self.address + "/retry-stream")
        started = asyncio.Event()

        def watch(_, kind, value):
            if kind == "phase" and value.startswith("AI retry #1"):
                started.set()

        session = Session(job, watch)
        task = asyncio.create_task(session.run(self.settings, False))
        try:
            await asyncio.wait_for(started.wait(), 40)
            self.assertTrue(session.context.running())
        finally:
            task.cancel()
            await asyncio.wait_for(task, 15)
        self.assertEqual(len(self.server.stream_requests), 1)

    async def test_live_session_tiles_during_wait(self):
        self.server.live_requests = []
        jobs = [config.Mission(key, self.address + "/live-" + key) for key in ("a", "b")]
        config.save_config(self.settings, jobs)
        desktop = Desktop()
        try:
            for index, job in enumerate(jobs):
                self.assertEqual(desktop.control(job.id, "start"), {})
                async with asyncio.timeout(35):
                    while len(self.server.live_requests) <= index:
                        current = desktop.state(job.id, -1)
                        self.assertNotEqual(current["sessions"][index]["state"], "blocked", current["detail"]["logs"])
                        await asyncio.sleep(.2)
            versions = {job.id: -1 for job in jobs}
            seen = {job.id: set() for job in jobs}
            async with asyncio.timeout(90):
                while min(map(len, seen.values())) < 2:
                    data = desktop.state(None, -1, visible=versions)
                    for key, frame in data["previews"].items():
                        self.assertGreater(frame["version"], versions[key])
                        versions[key] = frame["version"]
                        seen[key].add(frame["jpeg"])
                    self.assertFalse(any(row["state"] == "blocked" for row in data["sessions"]))
                    await asyncio.sleep(.2)
            self.assertTrue(seen[jobs[0].id].isdisjoint(seen[jobs[1].id]))
            self.assertEqual(len(self.server.live_requests), 2)
            self.assertFalse(desktop.state(None, -1)["previews"])
            await asyncio.sleep(.6)
            self.assertTrue(all(not session.overview_until for session in desktop._runtime.sessions.values()))
        finally:
            await asyncio.to_thread(desktop._close)
            desktop._runtime.thread.join(3)
            desktop._runtime.loop.close()

    async def test_session_workspace_at_high_dpi(self):
        job = config.Mission("Cours", self.address + "/index.html")
        context = await Session(job, lambda *_: None).open_browser()
        try:
            tab = await context.initial_tab()
            await tab.goto(job.url)
            # The overview only requests previews when its document is visible.
            await tab.command("Page.bringToFront")

            async def evaluate(expression):
                reply = await tab.command("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                               "awaitPromise": True})
                self.assertNotIn("exceptionDetails", reply)
                return reply["result"].get("value")

            await evaluate("""(async () => {
                if (document.readyState !== 'complete') await new Promise(resolve => addEventListener('load', resolve));
                api = {state: async (id, image, activity, show) => ({
                    build: "v2.1", browserName: "Chrome", goals: {}, settings: {model: "local"},
                    sessions: [{id:"test",name:"Cisco Geo",mode:"goal",goal:"Read",host:"localhost",state:"running",progressPercent:26},
                               {id:"test2",name:"English",mode:"auto",host:"localhost",state:"done"}],
                    ai: {active:[{owner:"test",startedAt:1}],waiting:[],now:3},
                    detail: {step:[4,150],phase:"Reading",logs:[],lastNote:"Question 3",turns:show ?
                        [{step:4,status:"Complete",reasoning:"Details here",effort:"low",
                          plan:"1. Quatre\\n2. Envoyer"}] : []}
                })};
                await refresh();
            })()""")
            self.assertEqual(await evaluate("""(async () => {
                const list = $('session-list');
                const result = [$('overview-view').hidden, list.children.length, list.querySelector('progress').value];
                const img = list.querySelector('.live-screen img');
                const jpeg = document.createElement('canvas').toDataURL('image/jpeg').split(',')[1];
                // The tile becomes visible in its load handler. decode() may
                // wait for a render frame that a hidden headless tab never gets.
                const loaded = new Promise((resolve, reject) => {
                    img.addEventListener('load', resolve, {once: true});
                    img.addEventListener('error', reject, {once: true});
                });
                updatePreviews({test:{version:5,jpeg}});
                await loaded;
                result.push(img.hidden, visiblePreviews()?.test, list.querySelectorAll('.live-screen img').length);
                $('session-search').value = 'cisco';
                $('session-search').dispatchEvent(new Event('input'));
                result.push(list.children.length);
                $('state-filter').value = 'done';
                $('state-filter').dispatchEvent(new Event('change'));
                result.push($('no-results').hidden);
                $('reset-search').click();
                result.push(list.children.length);
                list.firstChild.click();
                return result;
            })()"""), [False, 2, 26, False, 5, 1, 1, False, 2])
            for width, height, dpi in ((1280, 670, 3), (850, 430, 3), (640, 345, 3), (1050, 610, 1)):
                await tab.command("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": height, "deviceScaleFactor": dpi, "mobile": False})
                result = await evaluate("""(() => {
                    resizeWorkspace();
                    const box = document.querySelector('.shell').getBoundingClientRect();
                    return [Math.round(box.height), $('workspace').scrollWidth - $('workspace').clientWidth,
                        $('ai-indicator').classList.contains('busy'), $('reasoning-panel').open,
                        $('ai-turns').textContent, $('ai-phase').textContent, $('session-view').hidden];
                })()""")
                self.assertEqual(result, [height, 0, True, False, "", "Reading · 2s", False])
            self.assertIn("Details here", await evaluate("""(async () => {
                $('reasoning-panel').open = true; await refresh(); return $('ai-turns').textContent;
            })()"""))
            self.assertIn("1. Quatre\n2. Envoyer", await evaluate("$('ai-turns').textContent"))
            manual = await evaluate("""(() => {
                const m = session();
                m.state = 'paused';
                renderViews(m);
                renderSession(m, {logs:[],turns:[],browser:{token:'x',target:'t',tabs:[{id:'t',label:'localhost'}]}},
                    {active:[],waiting:[]});
                const toolbar = $('browser-toolbar');
                return [toolbar.hidden, !!toolbar.querySelector('[data-do=resume]'),
                    getComputedStyle(document.querySelector('.context-col')).display,
                    $('chrome-surface').getBoundingClientRect().bottom <= innerHeight,
                    toolbar.scrollWidth <= toolbar.clientWidth];
            })()""")
            self.assertEqual(manual, [False, True, "none", True, True])
            self.assertEqual(await evaluate("""(() => {
                renderUsage({total:{input:1000000,output:500000,requests:20},
                             current:{input:0,output:0,requests:1,missing:1}});
                const values = [$('usage-total').textContent, $('usage-cost').textContent];
                $('usage-period').value = 'current';
                $('usage-period').dispatchEvent(new Event('change'));
                return [...values, $('usage-total').textContent, $('usage-warning').hidden];
            })()"""), ["1,500,000", "$0.096", "0", False])
        finally:
            await context.close()

    async def test_provider_switch_during_model_discovery(self):
        job = config.Mission("Demo", self.address + "/index.html")
        context = await Session(job, lambda *_: None).open_browser()
        try:
            tab = await context.initial_tab()
            await tab.goto(job.url)
            presets = json.dumps({"Local": config.LOCAL_PROVIDERS, "Cloud": config.HOSTED_PROVIDERS})
            reply = await tab.command("Runtime.evaluate", {
                "expression": """(async (providers) => {
                    if (document.readyState !== 'complete') await new Promise(resolve => addEventListener('load', resolve));
                    settings = {provider: 'OpenAI', api: providers.Cloud.OpenAI, model: 'vision', hasKey: true, providers};
                    let finish;
                    api = {detect_models: () => new Promise(resolve => finish = resolve)};
                    showSettings();
                    const saved = settingsValues().keepKey;
                    $('api-key').value = 'demo';
                    $('detect').click();
                    $('provider').value = 'Ollama';
                    $('provider').dispatchEvent(new Event('change'));
                    finish({models: ['stale-model']});
                    await Promise.resolve();
                    const values = settingsValues();
                    $('provider').value = 'Custom';
                    $('provider').dispatchEvent(new Event('change'));
                    return [saved, values.api, values.key, values.keepKey, values.model,
                            $('models').children.length, $('api').readOnly, $('detect').disabled];
                })(""" + presets + ")",
                "returnByValue": True, "awaitPromise": True,
            })
            self.assertNotIn("exceptionDetails", reply)
            self.assertEqual(reply["result"]["value"], [True, config.PROVIDERS["Ollama"], "", False, "", 0, False, False])
        finally:
            await context.close()

    async def test_session_reasoning_form(self):
        job = config.Mission("Voltaire", self.address + "/index.html")
        context = await Session(job, lambda *_: None).open_browser()
        try:
            tab = await context.initial_tab()
            await tab.goto(job.url)
            reply = await tab.command("Runtime.evaluate", {
                "expression": """(async () => {
                    if (document.readyState !== 'complete') await new Promise(resolve => addEventListener('load', resolve));
                    showMission({name: 'Voltaire', reasoning: 'xhigh'});
                    const saved = new FormData(missionForm).get('reasoning');
                    dialog.close();
                    showMission(null);
                    return [saved, new FormData(missionForm).get('reasoning')];
                })()""",
                "returnByValue": True, "awaitPromise": True,
            })
            self.assertNotIn("exceptionDetails", reply)
            self.assertEqual(reply["result"]["value"], ["xhigh", ""])
        finally:
            await context.close()

    async def test_timed_wait_and_lesson_recall(self):
        self.server.lesson_requests = []
        job = config.Mission("Cours", self.address + "/course-notes")
        events = []
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        first, second, quiz = self.server.lesson_requests
        self.assertGreaterEqual(second[0] - first[0], 1)
        self.assertFalse(first[1]["areas"][0]["videos"][0]["playing"])
        self.assertEqual(second[1]["recentHistory"][0]["seconds"], 1)
        self.assertNotIn("recovery", second[1])
        notes = CourseNotes(job)
        self.assertEqual(len(notes.entries), 1)
        self.assertEqual(quiz[1]["courseNotes"], notes.entries)
        self.assertEqual(notes.entries[0]["section"], "1.7.6 Cloud")
        self.assertEqual(CourseNotes(config.Mission("Autre", job.url)).entries, [])
        self.assertEqual(CourseNotes(config.Mission("Autre", job.url + "/other", id=job.id)).entries, [])

    async def test_paced_batch_waits_for_site_without_extra_inference(self):
        self.server.group_radio = True
        job = config.Mission("Slow quiz", self.address + "/slow-quiz", mode="auto", max_steps=2)
        events = []
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(len(self.server.batch_requests), 1)
        self.assertIn(("countdown", 1), events)
        self.assertIn("1. Quatre\n2. Wait 1 s\n3. Soumettre", [v["plan"] for k, v in events if k == "turn"])

    async def test_nested_quiz_scroll_uses_nearest_panel_and_checks_movement(self):
        job = config.Mission("Nested", self.address + "/nested-quiz")
        session = Session(job, lambda *_: None)
        context = await session.open_browser()
        try:
            tab = await context.initial_tab()
            for suffix in ("", "?wheel", "?locked", "?coordinates"):
                with self.subTest(suffix=suffix):
                    await tab.goto(job.url + suffix)
                    await tab.command("Page.bringToFront")
                    page, _ = await session.active_page(context)
                    obs = Observation(page, job)
                    try:
                        area = (await obs.read())[0]
                        self.assertEqual(area["activeQuestion"], "Question 1")
                        panel = next(r for r in area["scrollRegions"] if r.get("currentQuestion"))
                        self.assertEqual(panel["label"], "QCM")
                        self.assertEqual(panel["height"], 240)
                        action = {"action": "scroll", "direction": "down"}
                        if suffix == "?coordinates":
                            action.update(x=150, y=200)
                        if suffix == "?locked":
                            with self.assertRaises(NoVisibleEffect):
                                await obs.act(action)
                            continue
                        result = await obs.act(action)
                        self.assertIn("wheel" if suffix == "?wheel" else "panel", result)
                    finally:
                        await obs.close()
                    fresh = Observation(page, job)
                    try:
                        area = (await fresh.read())[0]
                        self.assertEqual(area["activeQuestion"], "Question 2")
                        self.assertEqual(area["scroll"], 0)
                        for region in area["scrollRegions"]:
                            self.assertEqual(region["position"], 180 if region["label"] == "QCM" else 0)
                        up = await fresh.act({"action": "scroll", "direction": "up", "region": panel["id"]})
                        self.assertIn("180 → 0 px", up)
                    finally:
                        await fresh.close()
        finally:
            await context.close()

    async def test_batch_radio_and_submit_use_one_step(self):
        self.server.group_radio = True
        job = config.Mission("Radio", self.address + "/b", mode="auto", max_steps=3)
        events = []
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(len(self.server.batch_requests), 1)
        self.assertEqual([v for k, v in events if k == "step"], [(1, 3), (2, 3), (3, 3)])
        self.assertIn("1. Quatre\n2. Wait 1 s\n3. Valider la réponse", [v["plan"] for k, v in events if k == "turn"])

    async def test_batch_one_decision_with_delayed_submit_and_confirmation(self):
        events = []
        job = config.Mission("Batch", self.address + "/batch", mode="auto", max_steps=2)
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(len(self.server.batch_requests), 1)
        self.assertEqual([v for k, v in events if k == "step"], [(1, 2), (2, 2)])
        self.assertIn(("log", "Confirmed the quiz submission in Chrome."), events)
        journal = next(iter(QuestionMemory(job).records.values()))
        self.assertEqual(journal[-2]["selected"], ["Deux", "Quatre", "Pair"])
        self.assertEqual(journal[-1]["status"], "observed")

    async def test_uncertain_batch_reviewed_before_first_input(self):
        self.server.correct_on_review = True
        job = config.Mission("Review", self.address + "/batch", mode="goal")
        states = []
        session = Session(job, lambda _, kind, value: states.append(value) if kind == "state" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(states[-1], "done")
        first, second = self.server.batch_requests
        self.assertEqual(second["areas"], first["areas"])
        self.assertEqual(len(second["answerReview"]["proposal"]["actions"]), 4)

    async def test_batch_preflight_and_changed_question(self):
        mission = config.Mission("Dynamic batch", self.address + "/batch?change")
        pointers = []
        session = Session(mission, lambda _, kind, value: pointers.append(value) if kind == "pointer" else None)
        context = await session.open_browser()
        try:
            page = await context.initial_tab()
            await page.goto(mission.url)
            page, _ = await session.active_page(context)
            obs = Observation(page, mission)
            try:
                areas = await obs.read()
                actions = {c["label"]: {"action": "click", "target": c["id"]} for c in areas[0]["controls"]}
                first, second, submit = (actions[key] for key in ("Deux", "Quatre", "Envoyer"))
                for items in ([submit, first], [first, {"action": "click", "target": 200}],
                              [first, dict(actions["Parité"], action="choose", option=99)]):
                    with self.assertRaises(InvalidAction):
                        AnswerBatch(obs, items)
                self.assertEqual(pointers, [])
                batch = AnswerBatch(obs, [first, second, submit])
                with self.assertRaises(PageChanged):
                    await session.apply_choices(context, page, batch, session.revision)
                self.assertEqual(len(pointers), 1)
            finally:
                await obs.close()
        finally:
            await context.close()

    async def test_batch_manual_control_during_delay_cancels_submission(self):
        job = config.Mission("Delay", self.address + "/batch", mode="auto", answer_delay=1)
        countdown = asyncio.Event()
        session = Session(job, lambda _, kind, value: countdown.set() if kind == "countdown" and value else None)
        task = asyncio.create_task(session.run(self.settings, False))
        try:
            await asyncio.wait_for(countdown.wait(), 35)
            session.set_manual("paused")
            await asyncio.sleep(1.2)
            page = (await session.active_page(session.context))[0]
            obs = Observation(page, job)
            try:
                await obs.read()
                self.assertEqual(obs.selected_choices(), ["Deux", "Quatre", "Pair"])
                self.assertFalse(QuestionMemory(job).records)
            finally:
                await obs.close()
        finally:
            task.cancel()
            await task

    async def test_parallel_profiles_modes_and_evidence(self):
        self.server.barrier = threading.Barrier(2)
        self.server.invalid_evidence = True
        async with LocalModel(self.settings) as model:
            self.assertEqual(await model.list_models(), ["qwen-test"])
        reports = {"a": [], "b": []}
        a = Session(config.Mission("Atlas", self.address + "/a", max_steps=16),
                    lambda _, kind, value: reports["a"].append((kind, value)))
        b = Session(config.Mission("Boreal", self.address + "/b", mode="auto", max_steps=12),
                    lambda _, kind, value: reports["b"].append((kind, value)))
        await asyncio.wait_for(asyncio.gather(a.run(self.settings, False), b.run(self.settings, False)), 60)
        for report in reports.values():
            self.assertEqual(report[-1], ("state", "done"),
                             [entry for entry in report if entry[0] != "preview"])
            self.assertTrue(any(kind == "preview" and image and image.startswith(b"\xff\xd8")
                                for kind, image in report))
        self.assertTrue(self.server.vision_seen.is_set())
        self.assertTrue(self.server.invalid_evidence_checked)
        self.assertEqual(a.cookies[0]["value"], "a")
        self.assertEqual(b.cookies[0]["value"], "b")

    async def test_native_and_visual_drag_with_feedback(self):
        events = []
        job = config.Mission("Gestes", self.address + "/gestes", max_steps=2)
        session = Session(job, lambda _, kind, value: events.append((kind, value)))
        await asyncio.wait_for(session.run(self.settings, False), 75)
        report = [entry for entry in events if entry[0] != "preview"]
        self.assertEqual(report[-1], ("state", "done"), report)
        self.assertIn(("step", (5, 2)), report, report)
        self.assertEqual(report.count(("log", "Drag and drop · visible change verified.")), 2, report)
        self.assertTrue(any("no visible change" in msg for kind, msg in report if kind == "warning"))

    async def test_matching_recovers_from_drag_and_reports_goal_progress(self):
        events = []
        job = config.Mission("Vocabulaire", self.address + "/paires")
        settings = config.Settings(api=self.address, model="Qwen4-35B-test")
        session = Session(job, lambda _, kind, value: events.append((kind, value)))
        await asyncio.wait_for(session.run(settings, False), 65)
        report = [entry for entry in events if entry[0] != "preview"]
        self.assertEqual(report[-1], ("state", "done"), report)
        self.assertIn("Gestes de glissement exécutés : 0", self.server.match_result)
        self.assertEqual(report.count(("log", "Pair selection · visible change verified.")), 2)
        self.assertNotIn(("state", "login"), events)
        self.assertTrue(self.server.match_requests[1][0]["questionMemory"])

    async def test_quiz_uses_light_reasoning_and_reviews_a_rejected_answer(self):
        events = []
        mission = config.Mission("Raisonnement", self.address + "/raisonnement", mode="auto", max_steps=9)
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        requests = self.server.reasoning_requests
        self.assertEqual([kwargs["reasoning_effort"] for _, kwargs in requests],
                         ["off", "low", "low", "xhigh", "xhigh", "low"])
        self.assertEqual(requests[4][0]["answerReview"]["feedback"], ["réponse incorrecte."])
        self.assertNotIn("answerReview", requests[5][0])

    async def test_goal_reviews_rejected_answer_without_extra_submission_turn(self):
        mission = config.Mission("Goal", self.address + "/raisonnement", mode="goal")
        events = []
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        requests = self.server.reasoning_requests
        self.assertEqual([opts["reasoning_effort"] for _, opts in requests],
                         ["off", "low", "low", "xhigh", "low"])
        self.assertIn("feedback", requests[3][0]["answerReview"])

    async def test_manual_reasoning_levels_apply_to_every_request(self):
        for default, override, effort in (("low", "", "low"), ("low", "xhigh", "xhigh")):
            self.server.reasoning_requests.clear()
            mission = config.Mission("Reasoning", self.address + "/raisonnement", mode="auto", max_steps=9,
                                     reasoning=override)
            settings = config.Settings(api=self.address, model="qwen-test", reasoning=default)
            states = []
            session = Session(mission, lambda _, kind, value: states.append(value) if kind == "state" else None)
            await asyncio.wait_for(session.run(settings, False), 45)
            self.assertEqual(states[-1], "done")
            self.assertGreater(len(self.server.reasoning_requests), 1)
            self.assertEqual({opts["reasoning_effort"] for _, opts in self.server.reasoning_requests}, {effort})
            self.assertEqual(settings.reasoning, default)

    async def test_deep_review_can_correct_a_selected_answer_before_submission(self):
        events = []
        self.server.correct_on_review = True
        mission = config.Mission("Relecture", self.address + "/raisonnement", mode="auto", max_steps=9)
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        requests = self.server.reasoning_requests
        self.assertEqual([kwargs["reasoning_effort"] for _, kwargs in requests], ["off", "low", "low", "xhigh", "low"])
        self.assertIn("before submitting", requests[3][0]["answerReview"]["reason"])
        self.assertFalse(any("Réponse incorrecte." in area["text"] for data, _ in requests for area in data["areas"]))

    async def test_submission_confirmation_and_stale_chrome_session_recover_in_place(self):
        events = []
        stale = set()
        harness = Chrome.harness

        async def unstable(chrome, request, **kwargs):
            method = request.get("method")
            sid = request.get("session_id")
            if method == "Page.getFrameTree" and sid in stale:
                raise RuntimeError("Session with given id not found")
            reply = await harness(chrome, request, **kwargs)
            if method == "Page.handleJavaScriptDialog":
                stale.update(chrome.sessions.values())
            return reply

        mission = config.Mission("Confirmation", self.address + "/soumettre-iframe", mode="auto", max_steps=6,
                                 extra_sites=f"http://localhost:{self.server.server_port}")
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        with patch.object(Chrome, "harness", unstable):
            await asyncio.wait_for(session.run(self.settings, False), 50)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertIn(("log", "Confirmed the quiz submission in Chrome."), events)
        self.assertIn(("log", "Chrome recovered · read the current quiz tab."), events)
        self.assertNotIn(("state", "login"), events)

    async def test_quiz_recovers_in_place_after_runtime_stops_responding(self):
        events = []
        reloads = []
        confirmations = 0
        injected = 0
        screenshot_stale = False
        harness = Chrome.harness
        frame_origin = f"http://localhost:{self.server.server_port}"
        quiz_url = self.address + "/reload-quiz-frame#course"

        async def unstable(chrome, request, **kwargs):
            nonlocal confirmations, screenshot_stale, injected
            method = request.get("method")
            if method == "Runtime.evaluate" and confirmations and not reloads:
                if f'{frame_origin}/reload-quiz"' in request["params"]["expression"]:
                    if screenshot_stale and injected < 2:
                        injected += 1
                        raise TimeoutError("Injected Runtime.evaluate timeout after submission")
                    if not screenshot_stale and request["params"]["returnByValue"]:
                        screenshot_stale = True
                        return {"result": {"result": {"type": "object", "subtype": "null", "value": None}}}
            reply = await harness(chrome, request, **kwargs)
            if method == "Page.handleJavaScriptDialog":
                confirmations += 1
            elif method == "Page.navigate" and request["params"].get("transitionType") == "reload":
                reloads.append(request["params"]["url"])
            return reply

        mission = config.Mission("Relance", quiz_url, mode="goal",
                                 goal="Terminer le test de rechargement", extra_sites=frame_origin)
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        with patch.object(Chrome, "harness", unstable):
            await asyncio.wait_for(session.run(self.settings, False), 60)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(confirmations, 1)
        self.assertEqual(reloads, [])
        self.assertNotIn(("state", "login"), events)
        timeout = ("warning", "Chrome could not complete Runtime.evaluate · timed out.")
        reload_log = ("log", "Chrome still cannot read the quiz. Attempting to reload the same tab.")
        recovered = ("log", "Chrome recovered · read the current quiz tab.")
        self.assertIn(("warning", "The page changed while taking the screenshot."), events)
        self.assertGreaterEqual(events.count(timeout), 2, events)
        self.assertEqual(events.count(recovered), 1)
        self.assertNotIn(reload_log, events)
        # A second incident cannot reload the browser again during the same run.
        self.assertFalse(await session.recover_chrome(None, CHROME_RECOVERY_LIMIT, None, unreadable=True))

    async def test_chrome_uses_an_alternate_dom_command_when_evaluate_stays_stuck(self):
        events = []
        requests = []
        harness = Chrome.harness

        async def unstable(chrome, request, **kwargs):
            method = request.get("method")
            params = request.get("params", {})
            source = params.get("expression") or params.get("functionDeclaration", "")
            if "const elementsToRead" in source:
                requests.append(method)
                if method == "Runtime.evaluate":
                    raise TimeoutError("Injected persistent Runtime.evaluate timeout")
            return await harness(chrome, request, **kwargs)

        mission = config.Mission("Evaluation fallback", self.address + "/cases", mode="auto", max_steps=8)
        with patch.object(Chrome, "harness", unstable):
            session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
            await asyncio.wait_for(session.run(self.settings, False), 75)
        self.assertIn("Runtime.evaluate", requests)
        self.assertIn("Runtime.callFunctionOn", requests)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertNotIn(("state", "login"), events)

    async def test_recovery_keeps_unsent_selections_in_the_quiz(self):
        mission = config.Mission("Sélections", self.address + "/cases", mode="goal")
        session = Session(mission, lambda *_: None)
        page = Tab(None, "quiz-tab", mission.url)
        session.draft_tab = page.target
        with patch.object(session, "active_page", side_effect=AssertionError("The quiz should stay open")):
            self.assertFalse(await session.recover_chrome(None, CHROME_RECOVERY_LIMIT, page, unreadable=True))
            self.assertFalse(await session.retry_page(None, page, session.revision, None))
            session.draft_tab = None
            self.assertFalse(await session.retry_page(None, page, session.revision, "pending"))


    async def test_verification_timeouts_do_not_reload_a_readable_quiz(self):
        events = []
        timeouts = {f"Question de stabilité {i}": 0 for i in (2, 4, 6)}
        changed = Observation.changed
        reloads = []
        reload_tab = Tab.reload_for_recovery

        async def unstable(observation, *, effect=False):
            for _, _, data in observation.readings.values():
                question = data["text"].splitlines()[0] if data["text"] else ""
                if question in timeouts and timeouts[question] < CHROME_RECOVERY_LIMIT:
                    timeouts[question] += 1
                    raise BrowserError("Injected timeout verifying an already readable question.")
            return await changed(observation, effect=effect)

        async def track_reload(page, can_continue):
            reloads.append(page.url)
            return await reload_tab(page, can_continue)

        mission = config.Mission("Stabilité", self.address + "/successive-questions", mode="goal",
                                 goal="Terminer les six questions")
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        with (patch.object(Observation, "changed", unstable),
              patch.object(Tab, "reload_for_recovery", track_reload)):
            await asyncio.wait_for(session.run(self.settings, False), 90)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(list(timeouts.values()), [CHROME_RECOVERY_LIMIT] * 3)
        self.assertEqual(reloads, [])
        self.assertIs(self.server.clipped_choice_in_view, False)
        self.assertNotIn(("state", "login"), events)

    async def test_recovery_reload_does_not_repeat_a_post_submission(self):
        address = self.address + "/reload-post"
        context = await Chrome.open(config.DATA_DIR / "post-profile", headless=True)
        try:
            page = await context.initial_tab()
            await page.goto(address)
            page = Tab(context, page.target, address)
            loader = await page.document_id()
            await page.command("Runtime.evaluate", {"expression": "document.querySelector('form').submit()"})
            async with asyncio.timeout(5):
                while await page.document_id() == loader:
                    await asyncio.sleep(0.1)
            self.assertEqual(self.server.post_submissions, [b"answer=test"])
            posted = await page.document_id()
            await page.reload_for_recovery(lambda: True)
            self.assertNotEqual(await page.document_id(), posted)
            self.assertEqual(self.server.post_submissions, [b"answer=test"])
        finally:
            await context.close()

    async def test_continue_automation_recovers_when_the_open_quiz_cannot_be_read(self):
        events = []
        mission = config.Mission("Reprise", self.address + "/cases", mode="auto", max_steps=8)
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind not in {"preview", "browser"} else None)
        inspect = session.inspect_credentials
        refresh_sessions = Chrome.refresh_sessions
        reload_tab = Tab.reload_for_recovery
        attempts = 0
        refreshes = []
        reloads = []

        async def flaky(page):
            nonlocal attempts
            attempts += 1
            if attempts <= CHROME_RECOVERY_LIMIT:
                raise BrowserError("Chrome could not read the open quiz.")
            await inspect(page)

        async def flaky_refresh(chrome, *, reconnect=False):
            refreshes.append(reconnect)
            if not reconnect:
                raise BrowserError("The first refresh failed.")
            await refresh_sessions(chrome, reconnect=True)

        async def track_reload(page, can_continue):
            reloads.append(page.target)
            return await reload_tab(page, can_continue)

        with (patch.object(session, "inspect_credentials", flaky),
              patch.object(Chrome, "refresh_sessions", flaky_refresh),
              patch.object(Tab, "reload_for_recovery", track_reload)):
            task = asyncio.create_task(session.run(self.settings, True))
            try:
                async with asyncio.timeout(45):
                    while session.manual_frame is None and not task.done():
                        await asyncio.sleep(.05)
                    self.assertIsNotNone(session.lock)
                    session.lock.set()
                    await task
            finally:
                if not task.done():
                    task.cancel()
                    await task
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(attempts, CHROME_RECOVERY_LIMIT + 1)
        self.assertEqual(refreshes, [False, True])
        self.assertEqual(reloads, [])
        self.assertNotIn(("log", "Chrome still cannot read the quiz. Attempting to reload the same tab."), events)

    async def test_offscreen_matching_batch_and_live_ai(self):
        events = []
        mission = config.Mission("Association", self.address + "/iframe-paires", mode="auto", max_steps=6,
                                 extra_sites=f"http://localhost:{self.server.server_port}")
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(len(self.server.batch_requests), 3)
        self.assertEqual(self.server.match_requests, [])
        self.assertTrue(self.server.diagram_seen)
        self.assertTrue(any(kind == "turn" and value["status"] == "Receiving" and value["reasoning"]
                            for kind, value in events))
        self.assertTrue(any(kind == "turn" and value["answer"] == "Fruits → Pomme, Légumes → Carotte"
                            for kind, value in events))

    async def test_replaced_unchecked_choice_is_not_success(self):
        mission = config.Mission("Replacement", self.address + "/replaced-choice")
        session = Session(mission, lambda *_: None)
        context = await session.open_browser()
        try:
            page = await context.initial_tab()
            await page.goto(mission.url)
            page, _ = await session.active_page(context)
            obs = Observation(page, mission)
            try:
                await obs.read()
                target = next(n for n, value in obs.targets.items() if value[-1]["kind"] == "checkbox")
                with self.assertRaisesRegex(InvalidAction, "choice did not change"):
                    await obs.act({"action": "click", "target": target})
            finally:
                await obs.close()
        finally:
            await context.close()

    async def test_session_remembers_previous_run(self):
        mission = config.Mission("Memory", self.address + "/quiz-retour", mode="auto", max_steps=9)
        for _ in range(2):
            events = []
            session = Session(mission, lambda _, kind, value: events.append(value) if kind == "state" else None)
            self.server.reasoning_requests.clear()
            await asyncio.wait_for(session.run(self.settings, False), 60)
            self.assertEqual(events[-1], "done")
        previous = self.server.reasoning_requests[0][0]["questionMemory"]
        self.assertTrue(any("réponse incorrecte." in entry.get("feedback", []) for entry in previous))
        self.assertTrue(QuestionMemory(mission).records)

    async def test_context_reset_counts_individual_batch_choices(self):
        mission = config.Mission("Context", self.address + "/context", mode="auto", max_steps=2)
        events = []
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        with patch("cqmaster.runtime.CONTEXT_RESET_ACTIONS", 2):
            await asyncio.wait_for(session.run(self.settings, False), 60)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertIn(("log", "Refreshing AI context after 2 actions."), events)
        _, second = self.server.batch_requests
        self.assertEqual(second["recentHistory"], [])
        self.assertNotIn("questionMemory", second)
        self.assertTrue(QuestionMemory(mission).records)

    async def test_stuck_quiz_retries_xhigh_and_reloads_without_spending_steps(self):
        mission = config.Mission("Recovery", self.address + "/stuck", mode="auto", max_steps=2)
        events = []
        self.server.reloads = 0
        session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        with patch("cqmaster.runtime.RECOVERY_DELAYS", (.05, .1)):
            await asyncio.wait_for(session.run(self.settings, False), 75)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertNotIn(("state", "login"), events)
        self.assertEqual(self.server.reloads, 3)
        self.assertTrue(any(effort == "xhigh" for _, effort in self.server.reasoning_requests))
        self.assertEqual({v for k, v in events if k == "step"}, {(1, 2)})

    @patch("cqmaster.runtime.SUBMISSION_GRACE_SECONDS", .15)
    async def test_unconfirmed_submission_is_not_replayed_after_restart(self):
        mission = config.Mission("Pending", self.address + "/no-submit-effect")
        self.server.submit_count = 0
        for restart in (False, True):
            events = []
            self.server.reasoning_requests.clear()
            self.server.allow_skip = restart
            session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
            task = asyncio.create_task(session.run(self.settings, False))
            try:
                if restart:
                    await asyncio.wait_for(task, 60)
                    self.assertEqual(events[-1], ("state", "done"), events)
                    self.assertTrue(any("remains unverified" in v for k, v in events if k == "log"))
                else:
                    async with asyncio.timeout(60):
                        while not task.done() and len(self.server.reasoning_requests) < 2:
                            await asyncio.sleep(.1)
                    self.assertFalse(task.done(), events)
                self.assertNotIn(("state", "login"), events)
                self.assertTrue(self.server.reasoning_requests)
                self.assertEqual(self.server.reasoning_requests[0][1], "xhigh")
                self.assertEqual(self.server.submit_count, 1)
            finally:
                task.cancel()
                await task

    async def test_submitting_by_point_uses_current_quiz_control(self):
        mission = config.Mission("Active question", self.address + "/active-question")
        session = Session(mission, lambda *_: None)
        context = await session.open_browser()
        try:
            page = await context.initial_tab()
            await page.goto(mission.url)
            page, _ = await session.active_page(context)
            pointer = []
            observation = Observation(page, mission, lambda *event: pointer.append(event))
            try:
                areas = await observation.read()
                self.assertEqual(areas[0]["activeQuestion"], "Question 18")
                self.assertEqual(observation.selected_choices(), ["Réponse attendue"])
                self.assertNotIn("Ancien choix", json.dumps(areas, ensure_ascii=False))
                action = observation.resolve_submission({"action": "point", "x": 20, "y": 120, "submit": True})
                self.assertEqual(observation.action_choices(action), ["Soumettre"])
                await observation.act(action)
                self.assertEqual(len(pointer), 1)
                self.assertEqual(pointer[0][2], "click")
                frame = next(iter(observation.frames.values()))
                self.assertEqual(await frame.evaluate("document.body.innerText", await frame.world()),
                                 "Réponse conservée")
            finally:
                await observation.close()
        finally:
            await context.close()

    async def test_checkbox_accepts_trusted_click_on_label_and_reads_final_score(self):
        events = []
        job = config.Mission("Cases", self.address + "/cases", mode="auto", max_steps=8)
        session = Session(job, lambda _, kind, value: events.append((kind, value)))
        await asyncio.wait_for(session.run(self.settings, False), 45)
        report = [entry for entry in events if entry[0] != "preview"]
        self.assertEqual(report[-1], ("state", "done"), report)
        self.assertTrue(any("choice did not change" in msg for kind, msg in report if kind == "warning"), report)
        self.assertIn(("note", "Goal verified · Score final : 1/1"), report)

    async def test_auto_still_stops_at_its_step_limit(self):
        events = []
        job = config.Mission("Auto cap", self.address + "/a", mode="auto", max_steps=1)
        session = Session(job, lambda _, kind, value: events.append((kind, value)))
        await asyncio.wait_for(session.run(self.settings, False), 45)
        report = [entry for entry in events if entry[0] != "preview"]
        self.assertEqual(report[-1], ("state", "blocked"), report)
        self.assertIn(("error", "Step limit reached. The session can resume from its last screen."), report)
        self.assertEqual([value for kind, value in report if kind == "step"], [(1, 1)])

    async def test_same_url_question_is_reread_before_click(self):
        events = []
        job = config.Mission("Questions dynamiques", self.address + "/tour", max_steps=7)
        session = Session(job, lambda _, kind, value: events.append((kind, value)))
        await asyncio.wait_for(session.run(self.settings, False), 45)
        report = [entry for entry in events if entry[0] != "preview"]
        self.assertEqual(report[-1], ("state", "done"), report)
        self.assertTrue(any("changed during analysis" in msg for kind, msg in report if kind == "warning"))

    async def test_question_change_while_capturing_omits_the_old_question_from_the_request(self):
        events = []
        job = config.Mission("Transition", self.address + "/tour", mode="auto", max_steps=7)
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        capture = Tab.screenshot

        async def change_before_capture(tab):
            if asyncio.current_task() is task and not self.server.change_question.is_set():
                self.server.change_question.set()
                await asyncio.sleep(.25)
            return await capture(tab)

        with patch.object(Tab, "screenshot", change_before_capture):
            task = asyncio.create_task(session.run(self.settings, False))
            await asyncio.wait_for(task, 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertEqual(self.server.old_question_requests, 0)
        self.assertIn(("warning", "The page changed while taking the screenshot."), events)

    async def test_ai_queue_records_waiting_cancellation_and_http_status(self):
        snapshots = []
        logs = []
        queue = AIQueue(1, snapshots.append)
        self.server.release_models.clear()

        async def discover(owner, *, locked=False):
            settings = config.Settings(api=self.address + "/locked/v1") if locked else self.settings
            async with LocalModel(settings, queue=queue, owner=owner, log=lambda *row: logs.append((owner, *row))) as model:
                return await model.list_models()

        first = asyncio.create_task(discover("Atlas"))
        second = None
        try:
            self.assertTrue(await asyncio.to_thread(self.server.models_requested.wait, 4))
            second = asyncio.create_task(discover("Boreal"))
            async with asyncio.timeout(4):
                while not snapshots[-1]["waiting"]:
                    await asyncio.sleep(.01)
            self.assertEqual([row["owner"] for row in snapshots[-1]["active"]], ["Atlas"])
            self.assertEqual([row["owner"] for row in snapshots[-1]["waiting"]], ["Boreal"])
            second.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await second
            self.assertEqual(snapshots[-1]["waiting"], [])
            self.server.release_models.set()
            self.assertEqual(await first, ["qwen-test"])
            with self.assertRaisesRegex(ModelError, "rejected access"):
                await discover("Settings", locked=True)
            self.assertEqual(snapshots[-1]["active"], [])
            self.assertIn(("Boreal", "info", "Model discovery canceled before sending"), logs)
            self.assertTrue(any(owner == "Atlas" and "HTTP 200" in msg for owner, _, msg in logs))
            self.assertTrue(any(owner == "Settings" and "HTTP 401" in msg for owner, _, msg in logs))
        finally:
            self.server.release_models.set()
            await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)

    async def test_manual_login_handoff(self):
        mission = config.Mission("Session avec connexion", self.address + "/connexion", max_steps=12)
        report = []
        session = Session(mission, lambda _, kind, value: report.append((kind, value)))
        session.lock = asyncio.Event()
        task = asyncio.create_task(session.run(self.settings, True))
        try:
            async with asyncio.timeout(35):
                while ("state", "login") not in report and not task.done():
                    await asyncio.sleep(0.1)
                self.assertIn(("state", "login"), report, report)
                await asyncio.sleep(1)
                session.lock.set()
                await task
            self.assertEqual(report[-1], ("state", "done"),
                             [entry for entry in report if entry[0] != "preview"])
            self.assertEqual(session.cookies[0]["value"], "connexion")
        finally:
            if not task.done():
                task.cancel()
                await task

    async def test_redirect_allows_sign_in_inside_same_chrome_session(self):
        report = []
        job = config.Mission("Sign-in", self.address + "/sso", mode="auto", max_steps=8)
        job.login_origin = f"http://localhost:{self.server.server_port}"
        job.login_secret = protect("user@example.test", "demo")
        session = Session(job, lambda _, kind, value: report.append((kind, value)))
        task = asyncio.create_task(session.run(self.settings, False))
        try:
            async with asyncio.timeout(35):
                while session.manual_frame is None and not task.done():
                    await asyncio.sleep(.05)
                self.assertEqual(session.manual_mode, "login")
                self.assertFalse(self.server.vision_seen.is_set())
                original_context = session.context
                page, _, token = session.manual_frame
                self.assertIn("localhost", page.url)
                session.lock.set()
                while not any(kind == "intervention" and "allowed course" in (value or "") for kind, value in report):
                    await asyncio.sleep(.05)
                self.assertFalse(self.server.vision_seen.is_set())
                self.assertEqual(await session.interact(token, {"type": "credentials"}), {})
                self.assertEqual(page, session.manual_frame[0])
                location = await page.command("Runtime.evaluate", {
                    "expression": "(() => { const r = document.querySelector('#password').getBoundingClientRect(); "
                                  "return [(r.x + r.width / 2) / innerWidth, (r.y + r.height / 2) / innerHeight]; })()",
                    "returnByValue": True,
                })
                x, y = location["result"]["value"]
                self.assertEqual(await session.interact(token, {"type": "click", "x": x, "y": y}), {})
                entered = await page.command("Runtime.evaluate", {
                    "expression": "[document.getElementById('username').value, document.getElementById('password').value.length]",
                    "returnByValue": True,
                })
                self.assertEqual(entered["result"]["value"], ["user@example.test", 4])
                self.assertEqual(await session.interact(token, {
                    "type": "key", "key": "Enter", "code": "Enter", "modifiers": 0,
                }), {})
                while session.manual_frame[0].url != self.address + "/cases":
                    await asyncio.sleep(.05)
                self.assertIs(session.context, original_context)
                self.assertIn("error", await session.interact(token, {"type": "reload"}))
                self.assertIn("error", await session.interact(session.manual_frame[2], {"type": "credentials"}))
                session.lock.set()
                await task
            self.assertEqual(report[-1], ("state", "done"))
            self.assertIn(("note", "Goal verified · Score final : 1/1"), report)
        finally:
            if not task.done():
                task.cancel()
                await task

    async def test_saved_sign_in_submits_email_then_password_and_continues(self):
        events = []
        site = f"http://localhost:{self.server.server_port}"
        job = config.Mission("Sign-in", self.address + "/sso-two-step", mode="auto", max_steps=8,
                             login_origin=site, login_secret=protect("user@example.test", "demo"), extra_sites=site)
        session = Session(job, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
        await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertEqual(events[-1], ("state", "done"), events)
        self.assertNotIn(("state", "login"), events)
        self.assertEqual(self.server.sign_in_submissions, [
            ("/sso-email", {"account": ["user@example.test"]}),
            ("/sso-password", {"secret": ["demo"]}),
        ])
        signed_in = events.index(("log", "Signed in. Continuing the quiz in Chrome."))
        first_request = next(i for i, (kind, _) in enumerate(events) if kind == "turn")
        self.assertLess(signed_in, first_request)

    async def test_validation_delay_can_be_interrupted_by_manual_control(self):
        countdowns = []
        report = []
        job = config.Mission("Delay", self.address + "/cases", mode="auto", max_steps=8, answer_delay=1)

        def emit(_, kind, value):
            report.append((kind, value))
            if kind == "countdown" and value:
                countdowns.append(time.monotonic())

        session = Session(job, emit)
        task = asyncio.create_task(session.run(self.settings, False))
        try:
            async with asyncio.timeout(35):
                while not countdowns and not task.done():
                    await asyncio.sleep(.05)
                self.assertTrue(countdowns)
                session.set_manual("paused", "Checking the pending answer")
                await asyncio.sleep(1.2)
                page = (await session.active_page(session.context))[0]
                score = await page.command("Runtime.evaluate", {
                    "expression": "document.getElementById('score').hidden", "returnByValue": True,
                })
                self.assertTrue(score["result"]["value"])
                session.set_manual(None)
                await task
            self.assertEqual(report[-1], ("state", "done"))
            self.assertEqual(len(countdowns), 2)
            self.assertGreaterEqual(time.monotonic() - countdowns[-1], 1)
        finally:
            if not task.done():
                task.cancel()
                await task

    async def test_runtime_cancels_running_model(self):
        reports = []
        runtime = Runtime(lambda _, kind, value: reports.append((kind, value)))
        jobs = config.Mission("Arrêt", self.address + "/a")
        try:
            runtime.start(jobs, self.settings)
            async with asyncio.timeout(30):
                while ("state", "running") not in reports:
                    await asyncio.sleep(0.1)
                runtime.control(jobs.id, "pause")
                while ("state", "paused") not in reports:
                    await asyncio.sleep(0.1)
                runtime.control(jobs.id, "stop")
                while ("state", "stopped") not in reports:
                    await asyncio.sleep(0.1)
        finally:
            await asyncio.wrap_future(runtime.shutdown())
            runtime.dispatch(runtime.loop.stop)
            runtime.thread.join(3)
            runtime.loop.close()
