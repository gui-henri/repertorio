@echo off
setlocal
set "py=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if not exist "%py%" set "py=python"
"%py%" -B -X utf8 "%~dp0backend\catalog.py" tela
if errorlevel 1 pause
