@ECHO off
cd /d C:\Users\iriso\Documents\development\srt
REM The roof check before the unpark of a gap park (end_points\handover_roof_check.py).
REM The exit code is the verdict: N.I.N.A aborts the sequence on anything but 0.
REM the environment's own python, never `uv run`, which can rebuild .venv (see start_srt.bat)
C:\Users\iriso\Documents\development\srt\.venv\Scripts\python.exe C:\Users\iriso\Documents\development\srt\end_points\handover_roof_check.py %1
EXIT /b %ERRORLEVEL%
