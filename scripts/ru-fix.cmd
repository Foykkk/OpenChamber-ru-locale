@echo off
chcp 65001 >nul
rem =============================================================================
rem ru-fix.cmd - double-click wrapper: runs ru-fix.ps1 -Mode auto interactively.
rem
rem RESPONSIBILITY: confirm with the user (recommend closing OpenChamber from
rem   the tray first), then launch the main orchestrator and pause so the exit
rem   code/output stay readable. Owns no logic - all of it is in ru-fix.ps1.
rem CALLED BY:      the user (desktop double-click); not invoked by other scripts.
rem KEY OUTPUT:     inherits ru-fix.ps1 output; the Y/N choice gates the run
rem   (errorlevel 2 = canceled). Exit code is always 0 after the pause - the
rem   interesting result lives in the transcript and automatic-restart.log.
rem INVARIANTS:     chcp 65001 keeps Cyrillic verdicts readable; the wrapper must
rem   stay a thin launcher (no patching logic here).
rem MAINTENANCE:    see locale/notes/script-annotations.md.
rem =============================================================================
title OpenChamber RU fix
echo.
echo OpenChamber: restoration of Russian interface after update.
echo.
choice /C YN /M "Start the RU patch now? (Recommended: close OpenChamber from the tray first)"
if errorlevel 2 goto :cancel
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ru-fix.ps1" -Mode auto
echo.
pause
exit /b 0
:cancel
echo Canceled.
pause