@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0dist\CQMaster\CQMaster.exe" (
    start "" "%~dp0dist\CQMaster\CQMaster.exe"
    exit /b 0
)
if not exist ".venv\Scripts\pythonw.exe" (
    where py >nul 2>nul
    if errorlevel 1 (
        python -m venv .venv
    ) else (
        py -3 -m venv .venv
    )
    if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "from browser_use.browser import BrowserSession; import webview, httpx, PIL" >nul 2>nul
if errorlevel 1 (
    echo Installing CQMaster dependencies...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 goto failed
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0main.py"
exit /b 0

:failed
echo CQMaster could not start. Check Python 3.11+ and your internet connection, then try again.
pause
exit /b 1
