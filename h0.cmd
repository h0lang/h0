@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap\h0-cli.ps1" %*
exit /b %ERRORLEVEL%
