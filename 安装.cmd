@echo off
chcp 65001 >nul
setlocal
set "PYW=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\pythonw.exe"
cd /d "%~dp0程序"
if exist "%PYW%" (start "" "%PYW%" -I -B register.pyw install) else (powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File nopython.ps1 install)
