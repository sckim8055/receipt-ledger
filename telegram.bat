@echo off
cd /d "%~dp0"
chcp 65001 >nul
rem If python.local.bat exists, it pins the exact Python for THIS machine.
if exist "%~dp0python.local.bat" call "%~dp0python.local.bat"
rem Otherwise prefer the "py" launcher (picks the newest installed Python 3).
if not defined PYCMD (where py >nul 2>nul && (set "PYCMD=py -3") || (set "PYCMD=python"))
echo [telegram] Realtime collection started. Keep this window open.
echo            (stop: Ctrl+C or close this window)
%PYCMD% -m receipt_ledger telegram
pause
