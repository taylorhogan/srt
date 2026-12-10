@ECHO off
cd /d C:\Users\iriso\Documents\development\srt
REM the environment's own python, never `uv run`, which can rebuild .venv (see start_srt.bat)
C:\Users\iriso\Documents\development\srt\.venv\Scripts\python.exe C:\Users\iriso\Documents\development\srt\scripts\kasa_switch.py %1 %2
EXIT /b 0
