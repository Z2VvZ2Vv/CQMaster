# CQMaster

CQMaster is a Windows app that runs quizzes using an OpenAI-compatible API. Each session has its own browser profile, and multiple sessions can run at once.

## Launch

Double-click `dist\CQMaster.exe`. CQMaster uses Google Chrome with Browser Use 1.0.12 and Microsoft Edge WebView2 for the desktop interface.

The launcher `CQMaster.cmd` uses the executable in `dist` first. Run `.venv\Scripts\python.exe main.py` directly to test source changes. If the executable is missing, the launcher uses Python 3.11 or later and installs dependencies in `.venv` on first launch.

To share CQMaster with another Windows x64 PC, copy `dist\CQMaster.exe`. The executable bundles Python and Python.NET. Install Google Chrome and WebView2 Runtime on the destination PC.

Chrome loads uBlock Origin Lite.

## Connect your model

Open **Settings**, enter the local API address, and select **Discover models**. Choose the exact model ID returned by the server. CQMaster adds `/v1` to an address supplied without a path. It uses `GET /models` and `POST /chat/completions`. The optional API key is kept in memory until you close the app.

The default address is `http://pop-os-comfyui.tail917fd3.ts.net:8080`. Windows must be able to reach it over your Tailscale network. CQMaster sends a browser screenshot with each decision, so the selected model must accept images.

With automatic reasoning, CQMaster uses fast navigation and light reasoning for quiz answers and action retries. Both modes can select and submit an answer in a single AI response. Uncertain or rejected answers trigger a deeper review. Auto mode also reviews separate submission decisions when needed. Advanced Logs show API fallbacks.

## Workspace

The title bar identifies the version and the first eight characters of the executable fingerprint. **All sessions** opens at startup. Visible tiles show live snapshots of active Chrome sessions, including manual control and sign-in screens. The overview stops requesting frames for hidden tiles. Closed browsers show a placeholder. Search by name or site, filter by status and select a tile to open it. Viewing another session leaves running sessions active. Progress and step counters reflect the current app run.

The zoom selector adjusts the interface independently of the course page. **Auto** uses 67% at Windows scaling of 300%. The sidebar button makes room for Chrome. During manual control, use the arrows and tab selector in the browser toolbar. **Shift+Esc** moves keyboard focus to the tab selector.

## Run a quiz

1. Select **New session** and enter a name, starting address, and goal. **Auto** stops at the result of one quiz or at its step limit. **Goal** follows the requested objective and shows an estimate of overall progress when the course provides enough evidence. CQMaster shows 100% once it verifies the result.
2. Select **Start** to begin automation or **Open Chrome** to use the page manually first. When a sign-in or verification interrupts automation, finish it in the browser panel and select **Continue** once the quiz is visible.
3. Use a separate session for each account. **Control Chrome** pauses automation so you can click, scroll, drag, type, or switch tabs in the panel. **Resume AI** rereads the current page. **Stop** closes that session’s browser process.

In **Edit session**, open **Sign-in credentials** to save a username and password. NetAcad courses use `https://auth.netacad.com` by default. For other providers, enter the separate sign-in address if needed. With **Start**, CQMaster can fill and submit an email page followed by a password page, then continue when the quiz loads. If the site asks for verification or needs manual input, use the browser panel and select **Continue** when back on the quiz. **Fill saved sign-in** is also available in the manual browser panel. Windows encrypts the credentials for the current Windows user.

On a single question, the model can group up to 12 actions into one step. It can select a radio button, toggle several checkboxes or choose list options and finish with one submission. Chrome applies the actions in order. CQMaster checks the selections between actions and discards the remaining actions if the question changes or a selection fails. Other sessions can use the AI while Chrome applies the choices. The next decision reads the site's feedback. Expand **Reasoning & responses** to see the proposed actions.

Set **Wait before validating an answer** in the session settings to delay automated submissions. The countdown starts after the choices are made. **Control Chrome** cancels the remaining actions and leaves the current selections in place.

CQMaster first retries the open quiz in place when the browser reports a problem. It can reload the tab once per run if the same page stays unreadable after checking its browser connection. When it sees selected answers that have not been submitted, it keeps the quiz tab open to preserve them. **Continue** uses the same recovery steps.

To delete a session, stop it first if it is running, then select **Edit**, **Delete session**, and confirm. CQMaster removes the session and its saved browser profiles from the PC.

Add extra course addresses in the session’s **Advanced options** if a course spans several origins. CQMaster reads category and possibility controls inside embedded quiz panels and includes matching illustrations with the browser view. It scrolls to the choices, clicks the category and its answer, and verifies a visible change before applying the next pair.

## Waiting and lesson notes

The model can request a timed wait of 1 to 3600 seconds. When a video exposes its duration and playback state, CQMaster provides the estimated time remaining. No model request is active for this session during the countdown. **Control Chrome** interrupts the wait. The next decision checks the page again. The timer never counts as site confirmation.

In Goal mode, **Lesson notes** shows up to 500 visible text excerpts kept locally per session and starting URL. CQMaster reads lesson paragraphs and lists, not audio or text inside images. It sends up to three keyword matches to the configured model when reading quiz questions. This does not train the model. Deleting the session also removes its notes.

## Read logs and monitor the model

If a session loses the AI connection, receives a server error or encounters an interrupted stream, it waits 30 seconds before each retry, without an attempt limit. The countdown appears in the session and on its overview tile. The session releases its request slot and rereads the page before asking again. Retries do not consume quiz steps. **Control Chrome** interrupts the countdown and **Stop** cancels the session. If the API key or address is wrong, stop the session and correct the settings before restarting.

The **Assistant** panel shows the current step and last proposal. Expand **Reasoning & responses** to see the answer, a short explanation, and any reasoning text returned by the model server. Updates arrive as the server streams them, or together if the server responds with a single JSON object. Expand **Advanced Logs** under **Goal** to see browser and API events. **AI activity** shows shared queue positions, wait times, HTTP status codes, and connection failures.

CQMaster sends one AI request at a time by default. Change **Simultaneous AI requests** in **Settings** if your server handles more concurrent work. Chrome sessions can run in parallel while they share those request slots.

Set the default in **Settings → Default reasoning**. In **New session** or **Edit session**, use **Reasoning for this session** to inherit that default or select **Auto**, **Low**, or **High (xhigh)**. The selected mode takes effect when the session starts.

Configuration, browser profiles, question history and the rotating `CQMaster.log` file are stored in `%LOCALAPPDATA%\CQMaster`. Screenshots and raw AI conversations are kept in memory. Server and model settings apply to new sessions, and changes to the queue limit apply to the current queue.

## Browser diagnostics

Open **Advanced Logs → Open diagnostic logs**. Each application launch writes a dated file to `%TEMP%\CQMaster`. It includes the executable fingerprint, browser version, mission ID, quiz actions, selected labels, submission outcomes, recovery attempts and timings. It may contain course text and server names. The activity log excludes screenshots, credentials and raw AI conversations.

During analysis the preview shows the snapshot sent to the model. CQMaster checks for page changes every two seconds and cancels outdated requests. The final check still runs before acting.

Run `.\CQMaster.cmd large` for a 1600 x 1000 viewport.

## Build the executable on Windows

Install Python 3.11 or newer, open the repository folder in File Explorer, and double-click **Build CQMaster.cmd**. The first build goes online to install dependencies. When the console reports success, find the executable at `dist\CQMaster.exe`.

The script uses the exact Browser Use pin from `requirements.txt` and includes its local helper in the executable.

To bundle uBlock Origin Lite, save the official Chromium ZIP for the version in `cqmaster/chrome.py` as `cqmaster\uBOLite.chromium.zip` before building. With the default build, the app downloads and verifies the archive on first use.

## Test from source

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests use a local mock server and Chrome. Coverage includes scoring, separate profiles, quiz modes, sign-in, matching, drag and drop, changing questions, manual control, question history, and the request queue.
