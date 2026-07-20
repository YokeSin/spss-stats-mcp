@echo off
rem ============================================================
rem spss-stats-mcp setup (run once)
rem
rem Creates .venv under this repository and installs the mcp
rem dependency. After this, just set bin\spss-stats-mcp.cmd as
rem "command" in your MCP client config (no Python path needed).
rem
rem If a Python with the mcp SDK is already on PATH, running this
rem setup is optional: the launcher will find that Python itself.
rem
rem NOTE: keep this file ASCII-only (cmd.exe parses batch files
rem in the OEM codepage; UTF-8 comments would break parsing).
rem ============================================================
setlocal
set "REPO=%~dp0"
set "VENV=%REPO%.venv"

if exist "%VENV%\Scripts\python.exe" (
  echo [spss-stats-mcp] Reusing existing venv: %VENV%
  goto :install
)

echo [spss-stats-mcp] Creating venv: %VENV%
py -3 -m venv "%VENV%" 2>nul || python -m venv "%VENV%"
if not exist "%VENV%\Scripts\python.exe" (
  echo [spss-stats-mcp] Python 3.10+ not found. Install it from python.org first. 1>&2
  exit /b 1
)

:install
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip
"%VENV%\Scripts\python.exe" -m pip install -e "%REPO%."
if errorlevel 1 (
  echo [spss-stats-mcp] Install failed. Check network/proxy settings. 1>&2
  exit /b 1
)

echo.
echo [spss-stats-mcp] Setup complete.
echo Set this as "command" in your MCP client config (mcp.json etc.):
echo   %REPO%bin\spss-stats-mcp.cmd
exit /b 0
