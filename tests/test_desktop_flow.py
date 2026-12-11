import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cqmaster import config
from cqmaster.ai_queue import AIQueue
from cqmaster.chrome import BrowserError, Chrome, Tab
from cqmaster.driver import Observation
from cqmaster.firefox import firefox_executable
from cqmaster.model import LocalModel, ModelError
from cqmaster.memory import QuestionMemory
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
        if path == "/v1/models":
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
            self.reply("""<h1>Question 10 du test de confirmation</h1>
                <input type=radio checked><button onclick="fetch('/count-submit')">Soumettre</button>""")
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

        if "Ouvrir le quiz de raisonnement" in text:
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


class SessionSettings(unittest.TestCase):
    def test_reasoning_setting_round_trips_and_defaults_for_existing_config(self):
        with TemporaryDirectory() as folder, patch.object(config, "DATA_DIR", Path(folder)):
            (Path(folder) / "config.json").write_text('{"settings":{},"missions":[]}', encoding="utf-8")
            self.assertEqual(config.load_config()[0].reasoning, "auto")
            config.save_config(config.Settings(reasoning="xhigh"), [])
            self.assertEqual(config.load_config()[0].reasoning, "xhigh")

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
        cls.enterClassContext(patch.dict(os.environ, {"BH_HOME": harness, "CQMASTER_BROWSER": os.environ.get("CQMASTER_TEST_BROWSER", "chrome")}))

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

    async def test_manual_reasoning_levels_apply_to_every_request(self):
        for effort in ("low", "xhigh"):
            self.server.reasoning_requests.clear()
            mission = config.Mission("Reasoning", self.address + "/raisonnement", mode="auto", max_steps=9)
            settings = config.Settings(api=self.address, model="qwen-test", reasoning=effort)
            states = []
            session = Session(mission, lambda _, kind, value: states.append(value) if kind == "state" else None)
            await asyncio.wait_for(session.run(settings, False), 45)
            self.assertEqual(states[-1], "done")
            self.assertGreater(len(self.server.reasoning_requests), 1)
            self.assertEqual({opts["reasoning_effort"] for _, opts in self.server.reasoning_requests}, {effort})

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
        with patch.dict(os.environ, {"CQMASTER_BROWSER": "chrome"}), patch.object(Chrome, "harness", unstable):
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

    async def test_firefox_continues_in_embedded_quiz_frames(self):
        if not firefox_executable():
            self.skipTest("Firefox is not available")
        with patch.dict(os.environ, {"CQMASTER_BROWSER": "firefox"}):
            await self.test_offscreen_matching_batch_and_live_ai()
            self.server.batch_requests.clear()
            events = []
            mission = config.Mission("Confirmation Firefox", self.address + "/soumettre-iframe", max_steps=8,
                                     extra_sites=f"http://localhost:{self.server.server_port}")
            session = Session(mission, lambda _, kind, value: events.append((kind, value)) if kind != "preview" else None)
            await asyncio.wait_for(session.run(self.settings, False), 45)
        self.assertTrue(any(kind == "log" and "Firefox connected via WebDriver BiDi" in text for kind, text in events))
        self.assertIn(("log", "Confirmed the quiz submission in Firefox."), events)
        self.assertEqual(events[-1], ("state", "done"), events)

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

    async def test_unconfirmed_submission_is_not_replayed_after_restart(self):
        mission = config.Mission("Pending", self.address + "/no-submit-effect")
        self.server.submit_count = 0
        for restart in (False, True):
            events = []
            session = Session(mission, lambda _, kind, value: events.append(value) if kind == "intervention" else None)
            task = asyncio.create_task(session.run(self.settings, False))
            self.server.vision_seen.clear()
            try:
                async with asyncio.timeout(45):
                    while not task.done() and not any("outcome is unknown" in (msg or "") for msg in events):
                        await asyncio.sleep(.1)
                self.assertFalse(task.done())
                self.assertEqual(self.server.submit_count, 1)
                if restart:
                    self.assertFalse(self.server.vision_seen.is_set())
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
