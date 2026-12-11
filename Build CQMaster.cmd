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
if exist "cqmaster\uBOLite.chromium.zip" (
    call :build --add-data "%~dp0cqmaster\uBOLite.chromium.zip:cqmaster"
) else (
    call :build
)
if errorlevel 1 goto failed
if not exist "dist\CQMaster.exe" goto failed
echo.
echo Built "%~dp0dist\CQMaster.exe"
if /i not "%~1"=="--no-pause" pause
exit /b 0

:build
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --windowed --onefile ^
    --name CQMaster --icon "cqmaster/desktop/CQMaster.ico" ^
    --distpath dist --workpath "build/portable" --specpath build ^
    --add-data "%~dp0cqmaster\observe.js:cqmaster" --add-data "%~dp0cqmaster\desktop:cqmaster/desktop" ^
    --collect-data browser_use --copy-metadata browser-use %* "%~dp0main.py"
exit /b %errorlevel%

:failed
echo.
echo Could not build CQMaster. Check the error above, your Python installation and your connection.
if /i not "%~1"=="--no-pause" pause
exit /b 1
