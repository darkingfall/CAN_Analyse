@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m pip install -r requirements.txt --quiet --disable-pip-version-check
python server.py %*
pause
