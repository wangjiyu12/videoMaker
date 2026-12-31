@echo off
chcp 65001 >nul
cd /d "%~dp0"
title videoMaker Studio
where python >nul 2>nul
if errorlevel 1 (
  echo.
  echo   找不到 Python：请先安装 Python 3（安装时勾选 Add python.exe to PATH），再双击本文件。
  echo.
  pause
  exit /b 1
)
python pipeline\studio_server.py
pause