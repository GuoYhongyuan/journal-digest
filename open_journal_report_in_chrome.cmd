@echo off
setlocal
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Run setup.ps1 once to install Journal Digest.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -B "%~dp0journal_report_chrome.py" --open
if errorlevel 1 pause
