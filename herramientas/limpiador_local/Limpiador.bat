@echo off
cd /d "%~dp0"
python limpiador.py
if errorlevel 1 pause
