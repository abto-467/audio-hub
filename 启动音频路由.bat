@echo off
cd /d "%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
  start "" pythonw "%~dp0audio_hub.py"
) else (
  start "" python "%~dp0audio_hub.py"
)
exit
