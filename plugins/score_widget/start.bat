@echo off
setlocal
pushd "%~dp0..\.."
if exist "environment.bat" call "environment.bat"
set "PY=pythonw.exe"
if exist ".venv\Scripts\pythonw.exe" set "PY=.venv\Scripts\pythonw.exe"
if exist "runtime\python\pythonw.exe" set "PY=runtime\python\pythonw.exe"
start "" "%PY%" -B -m plugins.score_widget.main
popd
