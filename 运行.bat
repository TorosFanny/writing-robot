@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY="C:\Program Files\Python312\python.exe"
if not exist %PY% set PY=python
%PY% app.py
pause
