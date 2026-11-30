@echo off
setlocal
pushd "%~dp0" || exit /b 1
if defined JARVIS_KORTEX_PYTHON (
    set "JARVIS_PY=%JARVIS_KORTEX_PYTHON%"
) else if exist "%USERPROFILE%\Documents\KinovaKortex\work\kortex-env\Scripts\python.exe" (
    set "JARVIS_PY=%USERPROFILE%\Documents\KinovaKortex\work\kortex-env\Scripts\python.exe"
) else (
    set "JARVIS_PY=python"
)
if /I "%~1"=="--setup" goto setup
"%JARVIS_PY%" -m pi05_arm %*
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
