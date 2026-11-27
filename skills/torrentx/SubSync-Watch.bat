@echo off
chcp 65001 >nul
rem Watches every TorrentX folder (Movies / Series / Anime on all drives): finished downloads and dropped subtitles are synced automatically.
python "%~dp0subtitle_manager.py" watch-folder %*
pause
