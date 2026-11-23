@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
    python -X utf8 workbuddy_setup.py %*
) else (
    py -3 -X utf8 workbuddy_setup.py %*
)
set "INSTALL_STATUS=%ERRORLEVEL%"
pause
exit /b %INSTALL_STATUS%
