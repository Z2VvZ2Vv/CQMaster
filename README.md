<p align="center">
  <img src="docs/images/cqmaster-logo.png" alt="CQMaster logo" width="80" height="80">
</p>
<h1 align="center">CQMaster</h1>
<p align="center">
  Work through a course in <strong>Goal mode</strong> or run a single quiz in <strong>Auto mode</strong>.<br>
  CQMaster uses a vision model to read the page and control Chrome on Windows.
</p>
<p align="center">
  <a href="https://github.com/Z2VvZ2Vv/CQMaster/releases/latest">Download for Windows</a>
</p>

![CQMaster's All sessions view with two sample quizzes and their browser previews](docs/images/session-overview.png)

*Two sample sessions running side by side, each with its own Chrome profile.*

## Goal mode

**Goal is the default for new sessions.** Open **New session**, enter the course address, and describe what you want to finish. Include a clear stopping point.

> Complete modules 1 through 3, including their practice quizzes. Stop when the course shows all three as complete.

CQMaster follows the course navigation, keeps lesson excerpts for later questions, and updates the progress estimate when the course shows evidence of progress. It displays 100% once it verifies the objective. Open **Lesson notes** to review the saved excerpts or **Control Chrome** to take over.

![Goal mode with a sample networking quiz, the Assistant panel and estimated course progress](docs/images/quiz-session.png)

For a single quiz, choose **Auto**. It stops at the result or the step limit.

## Launch

Download `CQMaster.exe` from the latest GitHub release and double-click it. The portable Windows x64 executable bundles Python and Python.NET. Install Google Chrome and the Microsoft Edge WebView2 Runtime before launching. CQMaster uses Browser Use 1.0.12 for browser control.

The launcher `CQMaster.cmd` uses the executable in `dist` first. Run `.venv\Scripts\python.exe main.py` directly to test source changes. If the executable is missing, the launcher uses Python 3.11 or later and installs dependencies in `.venv` on first launch.

Chrome loads uBlock Origin Lite.

## Connect your model

Open **Settings** and choose a **Provider**. Each decision sends page text and a browser screenshot to the selected API.

| Provider | Setup |
| --- | --- |
| Local | Start llama.cpp, LM Studio, or Ollama and choose the matching preset. |
| Cloud | Choose OpenAI, Google Gemini, OpenRouter, Mistral AI, or Groq and enter your API key. |
| Custom API | Enter the base URL of another OpenAI-compatible server, including any required path. CQMaster adds `/v1` to addresses with no path. |

Select **Discover models** and choose a model that supports images and chat, or enter its exact ID. Model lists can also include text-only models. Select **Save settings** to use the provider for new sessions. API keys stay in memory and must be entered again after restarting CQMaster.

Fresh installations point to `http://localhost:8080/v1` with no model selected. The API client uses `GET /models` for discovery and `POST /chat/completions` for decisions.

With automatic reasoning, CQMaster uses fast navigation and light reasoning for quiz answers. Both modes can select and submit an answer in a single AI response. Uncertain or rejected answers trigger a deeper review. Auto mode also reviews separate submission decisions when needed. For repeated failures or an unconfirmed submission, the app requests deeper reasoning where supported, even if the session normally uses Low. Available reasoning levels depend on the provider and model. **Advanced Logs** shows API fallbacks.

## Workspace

The title bar identifies the version and the first eight characters of the executable fingerprint. **All sessions** opens at startup. Visible tiles show live snapshots of active Chrome sessions, including manual control and sign-in screens. The overview stops requesting frames for hidden tiles. Closed browsers show a placeholder. Search by name or site, filter by status and select a tile to open it. Viewing another session leaves running sessions active. Progress and step counters reflect the current app run.

The zoom selector adjusts the interface independently of the course page. **Auto** uses 67% at Windows scaling of 300%. The sidebar button makes room for Chrome. During manual control, use the arrows and tab selector in the browser toolbar. **Shift+Esc** moves keyboard focus to the tab selector.

## Run a session

1. Select **New session**, enter a name and starting address, then choose **Goal** or **Auto**.
2. Select **Start** to begin automation or **Open Chrome** to use the page manually first. When a sign-in or verification interrupts automation, finish it in the browser panel and select **Continue** once the quiz is visible.
3. Use a separate session for each account. **Control Chrome** pauses automation so you can click, scroll, drag, type, or switch tabs in the panel. **Resume AI** rereads the current page. **Stop** closes that session’s browser process.

In **Edit session**, open **Sign-in credentials** to save a username and password. NetAcad courses use `https://auth.netacad.com` by default. For other providers, enter the separate sign-in address if needed. With **Start**, CQMaster can fill and submit an email page followed by a password page, then continue when the quiz loads. If the site asks for verification or needs manual input, use the browser panel and select **Continue** when back on the quiz. **Fill saved sign-in** is also available in the manual browser panel. Windows encrypts the credentials for the current Windows user.

On a single question, the model can group up to 12 actions into one step. It can select a radio button, toggle several checkboxes or choose list options and finish with one submission. Chrome applies the actions in order. CQMaster checks the selections between actions and discards the remaining actions if the question changes or a selection fails. Other sessions can use the AI while Chrome applies the choices. The next decision reads the site's feedback. Expand **Reasoning & responses** to see the proposed actions.

CQMaster checks that controls have stopped moving before clicking them. It holds the mouse button for 80 ms and gives the site 350 ms to apply a selection before checking it. When a group ends with Submit, the app then waits at least one second and checks the answers and button again. A longer **Wait before validating an answer** setting replaces that second. **Control Chrome** cancels the remaining actions and leaves the current selections in place.

When several questions share a scrolling panel, CQMaster looks for the nearest panel containing the answers. It scrolls by three quarters of its visible height, up to 560 pixels. If the panel returns to its original position, CQMaster tries the mouse wheel there. The session log shows the panel number and measured movement.

Every 150 actions, CQMaster clears recent history and earlier question records from the model's working context. A group counts as one step, but each selection and submission counts separately for this refresh. The local submission journal, course notes, goal and progress are preserved.

If the model gets stuck, CQMaster retries with deeper reasoning. After several failures it refreshes the context and retries after 5, 15, 30 and then 60 seconds between recovery cycles, with no retry limit. It can reopen a disconnected browser or reload the current quiz URL without repeating a form POST. When a draft or an unconfirmed submission is detected, it keeps the tab open. Failed attempts do not consume Auto steps. The normal Auto step limit and sign-in checks still apply.

If the site has not confirmed submission after six seconds, CQMaster checks for feedback and a way to continue. It can skip an inaccessible question when the site offers that option. An unconfirmed answer stays in the journal to prevent duplicate submissions, including after a restart. If no way forward is visible, the app retries automatically. Use **Stop** to end a session.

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

## Token usage and estimated cost

**AI activity** tracks completed chat responses across sessions. Choose **This launch** or **All time**. Only aggregate counters and a start date are saved in `usage.sqlite3` in the app data folder. Older logs lack token counts. The app uses server usage or falls back to llama.cpp timings, which can omit cached input. Responses without counts are flagged. Tokens without an input/output split contribute only to the total.

The USD estimate applies [OpenRouter Qwen4 35B A3B reference rates](https://openrouter.ai/qwen/qwen4-35b-a3b?view=api) from December 2026 to all models ($0.024 input and $0.144 output per million tokens). It excludes cache discounts and does not measure local Q8 electricity or hardware costs.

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
