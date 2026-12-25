@echo off
title Ripcord Flight Deck
cd /d "%~dp0"
".venv\Scripts\python.exe" "scripts\launch_gui.py"
if errorlevel 1 pause
