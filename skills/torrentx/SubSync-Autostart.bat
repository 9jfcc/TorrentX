@echo off
chcp 65001 >nul
rem Turns the subtitle watcher on at every Windows sign-in (hidden, no window). To turn it off:  python subtitle_manager.py uninstall-autostart
python "%~dp0subtitle_manager.py" install-autostart %*
pause
