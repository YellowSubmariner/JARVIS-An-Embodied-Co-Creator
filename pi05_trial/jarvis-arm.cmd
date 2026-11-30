@echo off
setlocal
pushd "%~dp0" || exit /b 1
if "%~1"=="" goto desktop
if defined JARVIS_KORTEX_PYTHON (
    set "JARVIS_PY=%JARVIS_KORTEX_PYTHON%"
) else if exist "%USERPROFILE%\Documents\KinovaKortex\work\kortex-env\Scripts\python.exe" (
    set "JARVIS_PY=%USERPROFILE%\Documents\KinovaKortex\work\kortex-env\Scripts\python.exe"
) else (
    set "JARVIS_PY=python"
)
for %%I in ("%JARVIS_PY%") do set "JARVIS_EXE=%%~nxI"
if /I "%JARVIS_EXE%"=="python.exe" goto valid_python
if /I "%JARVIS_EXE%"=="python3.exe" goto valid_python
if /I "%JARVIS_EXE%"=="python" goto valid_python
goto no_sdk
:valid_python
if /I "%~1"=="--setup" goto setup
"%JARVIS_PY%" -m pi05_arm %*
goto finish
:desktop
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0open-ui.ps1"
if errorlevel 1 pause
goto finish
:setup
"%JARVIS_PY%" -c "from kortex_api.autogen.client_stubs.BaseClientRpc import BaseClient" || goto no_sdk
"%JARVIS_PY%" -m pip install -r "%~dp0pi05_arm\requirements-camera.txt"
goto finish
:no_sdk
echo Set JARVIS_KORTEX_PYTHON to the python.exe used with your Kinova Kortex SDK.
popd
exit /b 1
:finish
set "JARVIS_RESULT=%ERRORLEVEL%"
popd
exit /b %JARVIS_RESULT%
