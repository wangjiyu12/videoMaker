@echo off
chcp 65001 >nul
cd /d F:\videoMaker
title videoMaker Studio
python pipeline\studio_server.py
pause