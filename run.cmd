@echo off
REM Windows entrypoint: run.cmd --input <folder> --output <folder>
setlocal
if not defined PYTHONIOENCODING set "PYTHONIOENCODING=utf-8"
set "SCRIPT_DIR=%~dp0"
where py >nul 2>nul
if %ERRORLEVEL%==0 (
  py -3 "%SCRIPT_DIR%run" %*
) else (
  python "%SCRIPT_DIR%run" %*
)
exit /b %ERRORLEVEL%
