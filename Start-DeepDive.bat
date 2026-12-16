@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0dist\DeepDive.exe" (
    start "" "%~dp0dist\DeepDive.exe"
    exit /b 0
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_windows_ui.ps1"
if errorlevel 1 pause
