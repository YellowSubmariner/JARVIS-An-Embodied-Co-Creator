@echo off
setlocal
pushd "%~dp0" || exit /b 1
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0pi05_trial\open-ui.ps1"
set "JARVIS_RESULT=%ERRORLEVEL%"
if not "%JARVIS_RESULT%"=="0" pause
popd
exit /b %JARVIS_RESULT%
