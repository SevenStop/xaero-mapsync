@echo off
rem Double-click to run the MapSync client. The first start installs what it needs.
setlocal
cd /d "%~dp0"
if not exist venv\Scripts\python.exe (
    echo Preparing MapSync, this takes a minute...
    py -3 -m venv venv 2>nul || python -m venv venv
)
if not exist venv\Scripts\python.exe (
    echo.
    echo Python 3.10 or newer is needed: https://www.python.org/downloads/
    pause
    exit /b 1
)
venv\Scripts\python -m pip install -q --disable-pip-version-check -r client\requirements.txt
if errorlevel 1 echo Could not install all packages. If MapSync does not start, check your internet connection and try again.
venv\Scripts\python client\client.py %*
pause
