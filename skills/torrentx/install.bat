@echo off
chcp 65001 >nul
echo ============================================
echo   TorrentX - Installing Dependencies
echo ============================================
echo.
echo [1/2] Installing Python packages...
python -m pip install -r "%~dp0requirements.txt"
echo.
echo [2/2] Installing aria2c, ffmpeg, and MKVToolNix via winget...
winget install -e --id aria2.aria2 --accept-package-agreements --accept-source-agreements
winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
winget install -e --id MoritzBunkus.MKVToolNix --accept-package-agreements --accept-source-agreements
echo.
echo Done!
pause
