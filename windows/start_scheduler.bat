@echo off
rem Fallback entry point if the desktop shortcut is ever lost -- double-click this file.
rem It hands off to start_scheduler.vbs, which runs everything hidden; this window closes
rem itself immediately. The desktop shortcut (see setup_scheduler.ps1) points at the .vbs
rem directly and skips this hop, so it never flashes a window at all.
start "" wscript.exe "%~dp0start_scheduler.vbs"
exit
