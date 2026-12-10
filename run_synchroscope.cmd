@echo off
setlocal

set "VENV_PYTHONW=D:\var\python\venvs\venvNTPsynchroscope\Scripts\pythonw.exe"
set "SCRIPT=%~dp0ntpsynchroscope.py"

if not exist "%VENV_PYTHONW%" (
    echo [ERROR] Could not find virtual environment Python at:
    echo   %VENV_PYTHONW%
    pause
    exit /b 1
)

if not exist "%SCRIPT%" (
    echo [ERROR] Could not find script at:
    echo   %SCRIPT%
    pause
    exit /b 1
)

start "" /D "%~dp0" "%VENV_PYTHONW%" "%SCRIPT%" %*
