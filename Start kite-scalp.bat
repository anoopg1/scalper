@echo off
rem kite-scalp launcher for Windows. Double-click it in Explorer.
rem First run creates the Python environment, installs requirements and a DRY RUN .env.
cd /d "%~dp0"

if not exist .venv\Scripts\python.exe (
  echo First run: setting up the Python environment...
  where py >nul 2>nul || (echo Python 3.12 is needed. Install it from https://www.python.org/downloads/ and run this again. & pause & exit /b 1)
  py -3.12 -m venv .venv || (echo Could not create the Python environment. & pause & exit /b 1)
)

rem Install requirements on first run and whenever requirements.txt changes.
set NEW=
for /f "skip=1 delims=" %%h in ('certutil -hashfile requirements.txt SHA256') do if not defined NEW set NEW=%%h
set OLD=
if exist .venv\requirements.sha256 set /p OLD=<.venv\requirements.sha256
if not "%NEW%"=="%OLD%" (
  echo Installing requirements...
  .venv\Scripts\python -m pip install -q --retries 10 --timeout 60 -r requirements.txt || (echo Installing requirements failed. & pause & exit /b 1)
  >.venv\requirements.sha256 echo %NEW%
)

if not exist .env (
  copy .env.example .env >nul
  echo Created .env in DRY RUN mode. Add your Kite API key and secret on the Settings page.
)

set KITE_SCALP_LAUNCHER=1
:loop
.venv\Scripts\python -m kite_scalp
if %ERRORLEVEL%==3 (echo Restarting with the new settings... & timeout /t 1 /nobreak >nul & goto loop)
if not %ERRORLEVEL%==0 (echo kite-scalp stopped with an error. See the messages above or logs\kite_scalp.log. & pause)
