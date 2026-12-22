@echo off
chcp 65001 >nul
title geo-agent Demo Launcher
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-demo.ps1"
pause
