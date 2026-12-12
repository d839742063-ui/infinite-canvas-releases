@echo off
setlocal
cd /d "%~dp0"
title Canvas Launcher
set PORT=8123
set URL=http://localhost:%PORT%/index.html

echo ============================================
echo    Local Infinite Canvas - Launcher
echo ============================================
echo.

REM Find a python that can ACTUALLY run (skips the Windows Store stub).
set "PYEXE="
call :find_py
if defined PYEXE goto have_python

echo Python 3 was NOT found on this computer.
echo Please install Python from python.org and CHECK "Add Python to PATH" during install, then run this file again.
echo.
echo Opening index.html directly as a fallback...
start "" "index.html"
echo.
pause
exit /b

:have_python
echo Using Python: %PYEXE%
echo [1/3] Starting local server...
start "Canvas Server - Do NOT close this window" "%PYEXE%" server.py
goto wait_ready

:wait_ready
echo [2/3] Waiting for the server to be ready...
set /a TRIES=0
:loop
set /a TRIES+=1
"%PYEXE%" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8123/index.html',timeout=1)" >nul 2>&1
if not errorlevel 1 goto ready
if %TRIES% GTR 25 goto failed
ping -n 2 127.0.0.1 >nul
goto loop

:ready
echo [3/3] Server is ready. Opening your browser...
start "" "%URL%"
echo.
echo --------------------------------------------
echo  Canvas is running at: %URL%
echo.
echo  IMPORTANT:
echo  - Keep the "Canvas Server" window OPEN.
echo    Closing it will stop the canvas.
echo  - You may close THIS launcher window anytime.
echo --------------------------------------------
echo.
pause
exit /b

:failed
echo.
echo [ERROR] Server did not respond in time.
echo Check the "Canvas Server" window for error messages, then try again.
echo Opening the address anyway - refresh the page if it fails.
start "" "%URL%"
echo.
pause
exit /b

REM ---------- find a WORKING python ----------
:find_py
for %%P in (
  "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
  "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
  "C:\Python313\python.exe"
  "C:\Python312\python.exe"
  "C:\Python311\python.exe"
  "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"
) do (
  if exist %%P (
    %%P -c "import http.server" >nul 2>&1
    if not errorlevel 1 (
      set "PYEXE=%%~P"
      goto :eof
    )
  )
)
for %%C in (python.exe py.exe) do (
  for /f "delims=" %%I in ('where %%C 2^>nul') do (
    "%%I" -c "import http.server" >nul 2>&1
    if not errorlevel 1 (
      set "PYEXE=%%I"
      goto :eof
    )
  )
)
goto :eof
