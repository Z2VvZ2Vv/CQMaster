# CQMaster

CQMaster is a Windows app that runs quizzes in Google Chrome using an OpenAI-compatible API. Each session has a separate Chrome profile, and multiple sessions can run at once.

## Launch

Double-click `dist\CQMaster\CQMaster.exe`. Keep the `_internal` folder next to the executable. CQMaster uses Microsoft Edge WebView2 for its desktop interface and [Browser Use](https://github.com/browser-use/browser-use) to control the installed Google Chrome. Its light and dark colors follow the Windows app theme.

To run from source, double-click `CQMaster.cmd`. If the executable is missing, the launcher uses Python 3.11 or later and installs dependencies in `.venv` on first launch.

To share CQMaster with another Windows x64 PC, send `dist\CQMaster-Windows-x64.zip`. Extract the ZIP and open the included `CQMaster.exe`. The portable executable contains its Python and Python.NET files and extracts them when it starts.

CQMaster loads [uBlock Origin Lite](https://github.com/uBlockOrigin/uBOL-home) before opening the quiz. Lite is the Manifest V3 version for current Chrome. A source installation downloads the official archive from GitHub on first use and verifies its checksum before extracting it into the CQMaster data folder.

## Connect your model

Open **Settings**, enter the local API address, and select **Discover models**. Choose the exact model ID returned by the server. CQMaster adds `/v1` to an address supplied without a path. It uses `GET /models` and `POST /chat/completions`. The optional API key is kept in memory until you close the app.

The default address is `http://pop-os-comfyui.tail917fd3.ts.net:8080`. Windows must be able to reach it over your Tailscale network. CQMaster sends a Chrome screenshot with each decision, so the selected model must accept images.

**Reasoning effort** defaults to **Extra high (xhigh)**. Higher levels can take longer. If the server rejects the selected level, CQMaster reports the fallback in **AI activity**.

## Run a quiz

1. Select **New session** and enter a name, starting address, and goal. **Auto** stops at the result of one quiz or at its step limit. **Goal** follows the requested objective and shows an estimate of overall progress when the course provides enough evidence. CQMaster shows 100% once it verifies the result.
2. Select **Start** to begin automation or **Open Chrome** to use the page manually first. When a sign-in or verification interrupts automation, finish it in the Chrome panel and select **Continue automation** once the quiz is visible. CQMaster continues in the same Chrome session.
3. Use a separate session for each account. **Control Chrome** pauses automation so you can click, scroll, drag, type, or switch tabs in the panel. **Resume automation** rereads the current page. **Stop** closes that session’s Chrome process.

Set **Wait before validating an answer** in the session settings to delay automated submissions. CQMaster shows the countdown in the Chrome panel and rereads the question if it changes before validation.

To delete a session, stop it first if it is running, then select **Edit**, **Delete session**, and confirm. CQMaster removes the session and its saved Chrome profile from the PC.

Add extra course addresses in the session’s **Advanced options** if a course spans several origins. CQMaster checks for visible feedback after a click or drop, uses successive clicks for category and possibility exercises, and rereads the question to change strategy after a failed gesture. If the quiz still needs help after several approaches, the page stays open in the Chrome panel.

## Read logs and monitor the model

The **Session log** lists browser startup, sign-in, pause, stop, and model events. **AI activity** shows requests waiting locally, their queue position and wait time, active requests, HTTP status codes, and connection failures. A response such as HTTP 401 shows that the server was reached and rejected access.

CQMaster sends one AI request at a time by default. Change **Simultaneous AI requests** in **Settings** if your server handles more concurrent work. Chrome sessions can run in parallel while they share those request slots.

Configuration, Chrome profiles, and the rotating `CQMaster.log` file are stored in `%LOCALAPPDATA%\CQMaster`. Screenshots, session notes, and the activity lists are kept in memory. Server and model settings apply to new sessions, and changes to the queue limit apply to the current queue.

## Test and build

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests use Chrome and a local mock server. They cover checkbox state and quiz scores, separate profiles, both modes, manual sign-in, screenshots, drag and drop, changing questions, pause and stop, and the AI queue.

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --onedir --name CQMaster --icon "cqmaster/desktop/CQMaster.ico" --add-data "cqmaster/observe.js:cqmaster" --add-data "cqmaster/desktop:cqmaster/desktop" --collect-data browser_use --copy-metadata browser-use main.py
```

Build the shareable ZIP with the single-executable option.

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --windowed --onefile --name CQMaster --icon "cqmaster/desktop/CQMaster.ico" --add-data "cqmaster/observe.js:cqmaster" --add-data "cqmaster/desktop:cqmaster/desktop" --collect-data browser_use --copy-metadata browser-use --distpath "dist/portable" --workpath "build/portable" main.py
Compress-Archive -LiteralPath 'dist\portable\CQMaster.exe' -DestinationPath 'dist\CQMaster-Windows-x64.zip' -Force
```

For packaging with the extension included, download the Chromium ZIP for the version in `cqmaster/chrome.py` from the official releases, name it `uBOLite.chromium.zip` and add it to the PyInstaller command with `--add-data "uBOLite.chromium.zip:cqmaster"`.
