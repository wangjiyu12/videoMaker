@echo off
chcp 65001 >nul
cd /d "%~dp0"
title videoMaker Studio

rem 依次找可用的 Python：PATH 里的 python / py 启动器 / 常见安装位置（本机在 D:\soft\miniconda）
set "PY="
call :try python
call :try py
call :try "D:\soft\miniconda\python.exe"
call :try "%USERPROFILE%\miniconda3\python.exe"
call :try "%USERPROFILE%\anaconda3\python.exe"
call :try "%LOCALAPPDATA%\miniconda3\python.exe"
call :try "%ProgramData%\miniconda3\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
call :try "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"

if not defined PY (
  echo.
  echo   找不到可用的 Python：请安装 Python 3（安装时勾选 Add python.exe to PATH），或把 python.exe 所在目录加进 PATH。
  echo.
  pause
  exit /b 1
)

echo 使用 Python: %PY%
%PY% pipeline\studio_server.py
pause
exit /b 0

:try
if defined PY exit /b 0
%~1 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=%~1"
exit /b 0