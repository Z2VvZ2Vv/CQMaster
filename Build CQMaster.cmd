@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    where py >nul 2>nul
    if errorlevel 1 (
        python -m venv .venv
    ) else (
        py -3 -m venv .venv
    )
    if errorlevel 1 goto failed
)

".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt "pyinstaller==6.22.3"
if errorlevel 1 goto failed

set "PYINSTALLER_CONFIG_DIR=%~dp0build\cache"
set "CQMASTER_EXTENSION_DATA="
if exist "cqmaster\uBOLite.chromium.zip" set CQMASTER_EXTENSION_DATA=--add-data "../cqmaster/uBOLite.chromium.zip:cqmaster"
if exist "cqmaster\uBlockOrigin.xpi" set CQMASTER_EXTENSION_DATA=%CQMASTER_EXTENSION_DATA% --add-data "../cqmaster/uBlockOrigin.xpi:cqmaster"

".venv\Scripts\python.exe" -m PyInstaller --noconfirm --windowed --onefile ^
    --name CQMaster --icon "%~dp0cqmaster\desktop\CQMaster.ico" ^
    --distpath dist --workpath "build/portable" --specpath build ^
    --add-data "%~dp0cqmaster\observe.js:cqmaster" --add-data "%~dp0cqmaster\desktop:cqmaster/desktop" ^
    --collect-data browser_use --collect-data browser_harness --copy-metadata browser-use ^
    --hidden-import browser_harness.daemon %CQMASTER_EXTENSION_DATA% "%~dp0main.py"
if errorlevel 1 goto failed
if not exist "dist\CQMaster.exe" goto failed
echo.
echo Built "%~dp0dist\CQMaster.exe"
if /i not "%~1"=="--no-pause" pause
exit /b 0

:failed
echo.
echo Could not build CQMaster. Check the error above, your Python installation and your connection.
if /i not "%~1"=="--no-pause" pause
exit /b 1
