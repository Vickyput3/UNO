@echo off
chcp 65001 >nul
title UNO Room Server
echo Starting UNO room server...
python "%~dp0server.py" %1
if errorlevel 1 (
  echo.
  echo Python was not found. Install Python 3.9+ from https://www.python.org/downloads/
  pause
)
