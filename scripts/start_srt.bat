  @ECHO off
  cd /d C:\Users\iriso\Documents\development\srt
  REM Deploy the last GREEN commit: CI fast-forwards `release` only when the
  REM tests pass, so a red main never reaches the running observatory. ff-only
  REM because this checkout is also the dev machine -- if local work is ahead
  REM of release the merge refuses and the boot runs the local code as-is.
  git fetch origin release
  git merge --ff-only origin/release

  REM Launch Pegasus Unity in the background and wait for it to be ready
  start "" "C:\Program Files (x86)\Pegasus Astro\Unity Platform\Peg.UI.exe"
  :WAIT_UNITY
  curl -s -o NUL http://localhost:32000/Server/DeviceManager/Connected
  IF %ERRORLEVEL% NEQ 0 (
    timeout /t 3 /nobreak >NUL
    GOTO WAIT_UNITY
  )
  echo Pegasus Unity is ready.

  SET ASTROPY_CACHE_DIR=C:\Users\iriso\Documents\development\srt\local\astropy_cache
  REM The environment's own python, never `uv run`. `uv run` first syncs the
  REM project environment to uv.lock and recreates .venv when it judges it
  REM broken: on 2026-12-10, the first boot after a Windows feature update, it
  REM rebuilt .venv with the lock's 66 packages, the launcher died on
  REM `import librosa`, this file returned 0, and nothing ran at noon.
  REM Packages are installed by hand, never at boot:
  REM   uv pip install -r requirements.txt
  IF NOT EXIST .venv\Scripts\python.exe (
    echo No .venv\Scripts\python.exe: the environment is gone. docs\HANDBOOK.md section 6.
    python scripts\boot_alert.py 1 no .venv\Scripts\python.exe in the checkout
    EXIT /b 1
  )
  REM 0 is a clean stop. Anything else is the launcher dying, and every other
  REM alert is sent by a process it starts: push from here, with the import
  REM that failed when that is the cause, and hand the code to Task Scheduler.
  REM One block, on purpose: cmd reads a block whole before running it, and
  REM otherwise reads a batch file line by line from a byte offset, so a pull
  REM that changes this file while the launcher runs (`update` does one) would
  REM have cmd pick up in the middle of some other line when the launcher
  REM ends. Hence the delayed !RC! too: %RC% in a block is read too early.
  SETLOCAL EnableDelayedExpansion
  (
    .venv\Scripts\python.exe end_points\start_srt.py
    SET RC=!ERRORLEVEL!
    IF NOT "!RC!"=="0" .venv\Scripts\python.exe scripts\boot_alert.py !RC!
    EXIT /b !RC!
  )
