@echo off
setlocal
set "HERE=%~dp0"
set "REPO=%HERE%..\..\.."
set "PY=%REPO%\.venv\Scripts\pythonw.exe"
if not exist "%PY%" set "PY=%REPO%\.venv\Scripts\python.exe"
start "" "%PY%" "%HERE%companion.py"
