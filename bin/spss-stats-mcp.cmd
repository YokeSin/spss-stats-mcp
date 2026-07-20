@echo off
rem ============================================================
rem spss-stats-mcp launcher (Windows)
rem
rem Set the absolute path of this file as "command" in your MCP
rem client config (mcp.json etc.). It auto-selects a suitable
rem Python and starts the server. Works regardless of cwd,
rem PYTHONPATH, or whether the package is pip-installed.
rem
rem NOTE: keep this file ASCII-only. cmd.exe parses batch files
rem in the OEM codepage, so UTF-8 comments would break parsing.
rem Japanese guidance lives in bin/bootstrap.py (UTF-8 safe).
rem
rem Python search order:
rem   1. SPSS_STATS_MCP_PYTHON environment variable
rem   2. .venv under this repository (created by setup.cmd)
rem   3. %USERPROFILE%\.venvs\spss-stats-mcp
rem   4. any python on PATH that can import the mcp SDK
rem   5. the py launcher's default Python 3 (same check)
rem ============================================================
setlocal
set "REPO=%~dp0.."
for %%I in ("%REPO%") do set "REPO=%%~fI"
set "BOOTSTRAP=%REPO%\bin\bootstrap.py"

if defined SPSS_STATS_MCP_PYTHON if exist "%SPSS_STATS_MCP_PYTHON%" (
  set "PY=%SPSS_STATS_MCP_PYTHON%"
  goto :run
)
if exist "%REPO%\.venv\Scripts\python.exe" (
  set "PY=%REPO%\.venv\Scripts\python.exe"
  goto :run
)
if exist "%USERPROFILE%\.venvs\spss-stats-mcp\Scripts\python.exe" (
  set "PY=%USERPROFILE%\.venvs\spss-stats-mcp\Scripts\python.exe"
  goto :run
)
rem Pythons on PATH (Microsoft Store stubs fail the import check)
for /f "delims=" %%P in ('where python 2^>nul') do (
  "%%P" -c "import mcp" >nul 2>nul && (
    set "PY=%%P"
    goto :run
  )
)
rem py launcher fallback (for machines without python on PATH)
for /f "delims=" %%P in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do (
  "%%P" -c "import mcp" >nul 2>nul && (
    set "PY=%%P"
    goto :run
  )
)

echo [spss-stats-mcp] No usable Python found. 1>&2
echo   Run "%REPO%\setup.cmd" once (recommended), or set the 1>&2
echo   SPSS_STATS_MCP_PYTHON environment variable to a Python 1>&2
echo   that has the mcp SDK installed. 1>&2
exit /b 1

:run
"%PY%" "%BOOTSTRAP%" %*
