@echo off
setlocal
set "py=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if not exist "%py%" set "py=python"
echo Iniciando API local do Repertorio em http://127.0.0.1:8765 ...
echo Pressione Ctrl+C para encerrar.
"%py%" -B -X utf8 "%~dp0backend\server.py" --host 127.0.0.1 --port 8765 %*
if errorlevel 1 pause
