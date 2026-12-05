@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0Palimpsest.exe" (
    start "" "%~dp0Palimpsest.exe" %*
    exit /b 0
)
if exist "%~dp0python\pythonw.exe" (
    start "" "%~dp0python\pythonw.exe" "%~dp0palimpsest.py" %*
    exit /b 0
)
if exist "%~dp0python\python.exe" (
    "%~dp0python\python.exe" "%~dp0palimpsest.py" %*
    if errorlevel 1 pause
    exit /b %errorlevel%
)
where pythonw >nul 2>nul
if not errorlevel 1 (
    start "" pythonw "%~dp0palimpsest.py" %*
    exit /b 0
)
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.10+ not found in PATH. Install Python from https://www.python.org/downloads/
    pause
    exit /b 1
)
python "%~dp0palimpsest.py" %*
if errorlevel 1 pause
