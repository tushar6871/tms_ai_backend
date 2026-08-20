@echo off
cd /d "%~dp0"
echo Starting TMS Flask API on http://127.0.0.1:5001 ...
".\.venv\Scripts\python.exe" src\api.py
