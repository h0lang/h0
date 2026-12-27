@echo off
setlocal DisableDelayedExpansion
rem Let Windows PowerShell resolve its own modules when called through
rem cmd or Python from a PowerShell 7 process. This scope ends on exit.
set "PSModulePath="
set "H0_CMD_ENTRY=1"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap\h0-cli.ps1" %*
exit /b %ERRORLEVEL%
