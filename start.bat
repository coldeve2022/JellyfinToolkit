@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

REM ===========================================================
REM  Setup + start. Prefer the other .bat (the launcher) for normal
REM  use: it keeps the console open on failure. This one installs
REM  dependencies first if they are missing.
REM
REM  Interpreter order: project .venv -> common install paths ->
REM  py -3 -> PATH python. Do NOT rely on "where python" first:
REM  on some machines PATH starts with a bundled runtime that has
REM  no PySide6.
REM
REM  NOTE: keep this file CRLF + pure ASCII (see the launcher).
REM ===========================================================

set "PYBIN="
set "PYARGS="

REM Diagnostics must never create an environment or install anything.
if /i "%~1"=="--check" goto :check

if exist ".venv\Scripts\python.exe" (
  set "PYBIN=.venv\Scripts\python.exe"
  goto :verify
)
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
  set "PYBIN=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
  goto :verify
)
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
  set "PYBIN=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  goto :verify
)
if exist "%ProgramFiles%\Python313\python.exe" (
  set "PYBIN=%ProgramFiles%\Python313\python.exe"
  goto :verify
)
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
  set "PYBIN=py"
  set "PYARGS=-3"
  goto :verify
)
where python >nul 2>nul
if not errorlevel 1 set "PYBIN=python"

:verify
if "%PYBIN%"=="" (
  echo [ERROR] Python 3.10+ not found. Install Python and try again.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [SETUP] Creating .venv with %PYBIN% ...
  "%PYBIN%" %PYARGS% -m venv .venv || goto :fail
  set "PYBIN=.venv\Scripts\python.exe"
  set "PYARGS="
)

"%PYBIN%" %PYARGS% -c "import PySide6, numpy; from PySide6 import QtWidgets" >nul 2>nul
if errorlevel 1 (
  echo [SETUP] Installing dependencies with %PYBIN% ...
  "%PYBIN%" %PYARGS% -m pip install -r requirements.txt || goto :fail
  "%PYBIN%" %PYARGS% -c "import PySide6, numpy; from PySide6 import QtWidgets" || goto :fail
)

REM Do not start a second console. The .pyw wrapper reports startup errors.
if exist ".venv\Scripts\pythonw.exe" (
  start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0main.pyw"
) else (
  "%PYBIN%" %PYARGS% "%~dp0main.py"
)
exit /b %ERRORLEVEL%

:check
if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] Project environment is missing.
  exit /b 1
)
".venv\Scripts\python.exe" -c "import sys, PySide6, numpy; from PySide6 import QtWidgets; print('[check]', sys.version.split()[0], '/ PySide6', PySide6.__version__, '/ NumPy', numpy.__version__)"
exit /b %ERRORLEVEL%

:fail
echo.
echo [ERROR] Setup failed. The messages above are the reason.
echo         Double-click the launcher .bat to see details in a console.
pause
exit /b 1
