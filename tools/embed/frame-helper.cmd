@echo off
rem Starts the photo frame helper in the background (no window).
rem It waits for the "Add them now" button in the frame's web GUI, then computes
rem vectors for new photos on this PC's GPU. Log: tools\embed\.cache\helper.log
rem
rem Settings live in helper-settings.cmd next to this file (not in git), e.g.:
rem   set FRAME=http://192.168.1.29
rem   set ARCHIVE=D:\Photos\frame
rem To start it at login: Win+R, shell:startup, and put a shortcut to this file there.
cd /d "%~dp0"
if not exist "%~dp0helper-settings.cmd" (
  echo Create helper-settings.cmd first ^(see the top of this file^).
  pause
  exit /b 1
)
call "%~dp0helper-settings.cmd"
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0embed.py" --helper --pi "%FRAME%" --archive "%ARCHIVE%"
