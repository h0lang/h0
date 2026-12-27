@echo off
setlocal DisableDelayedExpansion
rem Let Windows PowerShell resolve its own modules when called through
rem cmd or Python from a PowerShell 7 process. This scope ends on exit.
set "PSModulePath="
set "H0_CMD_ENTRY=1"
for %%P in ("%~dp0bootstrap\h0-cli.ps1") do set "H0_CMD_SCRIPT=%%~P"
if not "%H0_CMD_SCRIPT:[=%"=="%H0_CMD_SCRIPT%" goto literalPath
powershell -NoProfile -ExecutionPolicy Bypass -File "%H0_CMD_SCRIPT%" %*
exit /b %ERRORLEVEL%

:literalPath
rem Windows PowerShell can reject a bracketed path before -File starts.
rem Keep all arguments outside the fixed PowerShell command. Prefix each
rem value to preserve empty arguments and turn off delayed expansion above.
set "H0_CMD_COUNT=0"
:collect
if [%1]==[] goto dispatch
set "H0_CMD_VALUE_%H0_CMD_COUNT%=_%~1"
set /a H0_CMD_COUNT+=1 >nul
shift /1
goto collect
:dispatch
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $values=@(for ($i=0; $i -lt [int]$env:H0_CMD_COUNT; $i++) { $key='H0_CMD_VALUE_'+$i; [Environment]::GetEnvironmentVariable($key).Substring(1); [Environment]::SetEnvironmentVariable($key,$null) }); & ([Management.Automation.WildcardPattern]::Escape($env:H0_CMD_SCRIPT)) @values; exit $LASTEXITCODE"
exit /b %ERRORLEVEL%
