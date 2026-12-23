@echo off
chcp 65001 >nul
setlocal
set "PYW=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\pythonw.exe"
if not exist "%PYW%" goto missing
start "" "%PYW%" -I -B "%~dp0程序\reader.pyw" "%~1"
exit /b 0

:missing
echo.
echo   阅稿无法启动：找不到 Codex 自带的 Python。
echo.
echo   应在此处：%PYW%
echo.
echo   请打开一次 Codex 让它恢复运行环境，然后再试。
echo.
pause
exit /b 1
