@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto start
echo Run setup.bat first to install Lunaria. 1>&2
popd
exit /b 1

:start
".venv\Scripts\python.exe" app.py %*
set "result=%errorlevel%"
popd
exit /b %result%
