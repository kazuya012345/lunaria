@echo off
setlocal
pushd "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto install
where py >nul 2>&1
if errorlevel 1 goto usepython
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 'Python 3.10 or newer is required.')"
if errorlevel 1 goto failed
py -3 -m venv .venv
goto created

:usepython
python -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 'Python 3.10 or newer is required.')"
if errorlevel 1 goto failed
python -m venv .venv

:created
if errorlevel 1 goto failed

:install
".venv\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 'Please recreate .venv with Python 3.10 or newer.')"
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip --version >nul 2>&1
if not errorlevel 1 goto packages
".venv\Scripts\python.exe" -m ensurepip --default-pip
if errorlevel 1 goto failed

:packages
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo Setup complete. Run start.bat to start Lunaria.
popd
exit /b 0

:failed
echo Setup failed. Check the error above and run setup.bat again. 1>&2
popd
exit /b 1
