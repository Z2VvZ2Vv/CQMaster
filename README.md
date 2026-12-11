# CQMaster

CQMaster is a Windows app that runs quizzes using an OpenAI-compatible API. Each session has its own browser profile, and multiple sessions can run at once.

## Launch

Double-click `dist\CQMaster.exe`. CQMaster prefers Firefox and controls it through [Mozilla WebDriver BiDi](https://developer.mozilla.org/en-US/docs/Web/WebDriver/How_to/Create_BiDi_connection). It can use an installed Firefox or the copy in the `Firefox` directory beside the executable. When Firefox is absent, it uses Google Chrome through [Browser Use 1.0.12](https://pypi.org/project/browser-use/1.0.12/). Microsoft Edge WebView2 displays the desktop interface.

To run from source, double-click `CQMaster.cmd`. If the executable is missing, the launcher uses Python 3.11 or later and installs dependencies in `.venv` on first launch.

To share CQMaster with another Windows x64 PC, copy `dist\CQMaster.exe` and its `Firefox` directory if present. The executable bundles Python and Python.NET. The destination PC also needs the WebView2 Runtime and a supported browser.

CQMaster loads signed [uBlock Origin](https://addons.mozilla.org/en-US/firefox/addon/ublock-origin/) in Firefox and [uBlock Origin Lite](https://github.com/uBlockOrigin/uBOL-home) in Chrome. Browser profiles and saved cookies are separate, so the first Firefox run can require signing in again.

## Connect your model

Open **Settings**, enter the local API address, and select **Discover models**. Choose the exact model ID returned by the server. CQMaster adds `/v1` to an address supplied without a path. It uses `GET /models` and `POST /chat/completions`. The optional API key is kept in memory until you close the app.

The default address is `http://pop-os-comfyui.tail917fd3.ts.net:8080`. Windows must be able to reach it over your Tailscale network. CQMaster sends a browser screenshot with each decision, so the selected model must accept images.

CQMaster uses fast mode for navigation and light reasoning (`low`) for quiz answers. It requests `xhigh` to review selected answers before submitting when a deep review is still needed, when the model flags uncertainty, when the quiz reports a wrong answer, or when several browser actions fail to make progress. When the API rejects a reasoning setting, CQMaster records the fallback in **Advanced Logs**.

## Run a quiz

1. Select **New session** and enter a name, starting address, and goal. **Auto** stops at the result of one quiz or at its step limit. **Goal** follows the requested objective and shows an estimate of overall progress when the course provides enough evidence. CQMaster shows 100% once it verifies the result.
2. Select **Start** to begin automation or **Open Firefox** to use the page manually first. When a sign-in or verification interrupts automation, finish it in the browser panel and select **Continue automation** once the quiz is visible.
3. Use a separate session for each account. **Control Firefox** pauses automation so you can click, scroll, drag, type, or switch tabs in the panel. **Resume automation** rereads the current page. **Stop** closes that session’s browser process.

In **Edit session**, open **Sign-in credentials** to save a username and password. NetAcad courses use `https://auth.netacad.com` by default. For other providers, enter the separate sign-in address if needed. With **Start**, CQMaster can fill and submit an email page followed by a password page, then continue when the quiz loads. If the site asks for verification or needs manual input, use the browser panel and select **Continue automation** when back on the quiz. **Fill saved sign-in** is also available in the manual browser panel. Windows encrypts the credentials for the current Windows user.

Set **Wait before validating an answer** in the session settings to delay automated submissions. CQMaster shows the countdown in the browser panel and rereads the question if it changes before validation.

CQMaster first retries the open quiz in place when the browser reports a problem. It can reload the tab once per run if the same page stays unreadable after checking its browser connection. When it sees selected answers that have not been submitted, it keeps the quiz tab open to preserve them. **Continue automation** uses the same recovery steps.

To delete a session, stop it first if it is running, then select **Edit**, **Delete session**, and confirm. CQMaster removes the session and its saved browser profiles from the PC.

Add extra course addresses in the session’s **Advanced options** if a course spans several origins. CQMaster reads category and possibility controls inside embedded quiz panels and includes matching illustrations with the browser view. It scrolls to the choices, clicks the category and its answer, and verifies a visible change before applying the next pair.

## Read logs and monitor the model

**Live AI responses** shows the answer, a short explanation, and any reasoning text returned by the model server. Updates arrive as the server streams them, or together if the server responds with a single JSON object. Expand **Advanced Logs** under **Goal** to see browser and API events. **AI activity** shows shared queue positions, wait times, HTTP status codes, and connection failures.

CQMaster sends one AI request at a time by default. Change **Simultaneous AI requests** in **Settings** if your server handles more concurrent work. Chrome sessions can run in parallel while they share those request slots.

Configuration, Chrome profiles, and the rotating `CQMaster.log` file are stored in `%LOCALAPPDATA%\CQMaster`. Screenshots, session notes, and the activity lists are kept in memory. Server and model settings apply to new sessions, and changes to the queue limit apply to the current queue.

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

The tests use Chrome and a local mock server. They cover scoring, separate profiles, both quiz modes, sign-in, live responses, matching, drag and drop, changing questions, manual control, and the request queue.
