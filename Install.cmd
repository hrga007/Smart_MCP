@echo off
setlocal
powershell.exe -NoProfile -File "%~dp0Install.ps1"
set "rc=%ERRORLEVEL%"
if /i not "%~1"=="--quiet" pause
exit /b %rc%
