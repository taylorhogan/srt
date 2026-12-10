@ECHO off
cd /d C:\Users\iriso\Documents\development\srt
REM the environment's own python, never `uv run`, which can rebuild .venv (see start_srt.bat)
C:\Users\iriso\Documents\development\srt\.venv\Scripts\python.exe C:\Users\iriso\Documents\development\srt\end_points\start.py
EXIT /b 0

