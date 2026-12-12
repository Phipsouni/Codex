@echo off
setlocal
title DSBot
cd /d "%~dp0"
py -3 -V >nul 2>&1
if not errorlevel 1 (
    py -3 start.py
) else (
    python -V >nul 2>&1
    if errorlevel 1 (
        echo Install Python 3.11-3.14 x64 from https://www.python.org/downloads/ and enable Add Python to PATH.
        pause
        exit /b 1
    )
    python start.py
)
if errorlevel 1 (
    pause
    exit /b 1
)
