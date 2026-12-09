@echo off
rem Anvil Quant app for Windows: double-click this file. The first start sets everything up.
cd /d "%~dp0"
title Anvil Quant app
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY (
  python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "PY=python"
)
if not defined PY call :findpy
if defined PY goto setup

echo Python 3.11 or newer is needed. Installing it now, this takes a few minutes...
winget install -e --id Python.Python.3.12 --scope user --accept-source-agreements --accept-package-agreements
call :findpy
if defined PY (
  echo.
  echo Python is installed. Carrying on...
  goto setup
)
echo.
echo Python could not be installed automatically.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo then double-click start-windows.bat again.
start "" https://www.python.org/downloads/
pause
exit /b 1

:setup
if not exist ".venv\Scripts\python.exe" (
  echo First start: setting up the app, about a minute...
  %PY% -m venv .venv
  if errorlevel 1 (
    echo Could not set up the app. Make sure the app folder is unzipped, not opened inside the zip.
    pause
    exit /b 1
  )
)
".venv\Scripts\python.exe" -m pip install -r requirements.txt --quiet --disable-pip-version-check
".venv\Scripts\python.exe" -m anvil_connector
pause
exit /b 0

rem Python installed for this user but not on this window's PATH yet (for example just installed)
:findpy
for %%V in (313 312 311) do (
  if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY="%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe""
)
exit /b 0
