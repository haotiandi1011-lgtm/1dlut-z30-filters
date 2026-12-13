@echo off
setlocal
cd /d "%~dp0"
title Z30 WiFi C9 Test

echo ============================================================
echo  Z30 WiFi test - ONE connection: read C9, ask, write, verify
echo ============================================================
echo.
echo BEFORE YOU START:
echo   1. Connect this PC to the camera Wi-Fi hotspot.
echo   2. On the camera: Network - Connect to PC - New profile.
echo      When it shows "pairing / searching computer", LEAVE IT THERE.
echo      Do NOT open WTU (it would claim the profile first).
echo   3. Close Nikon Wireless Transmitter Utility AND NkPtpipStorage.exe.
echo      Do NOT kill NkPtpEnum.
echo.
echo This script only touches C9. It backs up C9 before writing.
echo Keep this window open while it runs.
echo.

where python >nul 2>&1
if errorlevel 1 (
  echo [ERROR] python not found in PATH.
  goto :done
)

python -c "import numpy" >nul 2>&1
if errorlevel 1 (
  echo Installing numpy - first run only...
  python -m pip install --quiet --upgrade numpy
)

echo [1/1] Connect once, read C9, ask, write, read back
python wifi_c9_test.py
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" echo [OK] Done.
if "%RC%"=="2" echo [CANCELLED] Nothing was written.
if "%RC%"=="3" echo [FAILED] Could not read C9 - see the slot scan above.
if "%RC%"=="4" echo [STOPPED] C9 already has a full curve; nothing was written.
if "%RC%"=="5" echo [FAILED] Camera rejected the write.
if "%RC%"=="6" echo [FAILED] Wrote, but could not read back.
if "%RC%"=="7" echo [FAILED] Read back did not match byte-for-byte.
if "%RC%"=="8" echo [FAILED] Could not connect to camera Wi-Fi.
if "%RC%"=="9" echo [WARN] Write verified, but restoring the original C9 failed - see backup path above.
if "%RC%"=="0" goto :done
if "%RC%"=="2" goto :done
if "%RC%"=="4" goto :done
echo [NOTE] See the messages above for the exact reason.

:done
echo.
echo Switch back to your normal Wi-Fi manually, then report the output above.
pause
endlocal
