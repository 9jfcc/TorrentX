@echo off
chcp 65001 >nul
rem Drag a movie (and optionally a subtitle, any name/format/zip) onto this file.
python "%~dp0subtitle_manager.py" %*
