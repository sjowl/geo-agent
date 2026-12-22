@echo off
chcp 65001 >nul
title geo-agent Stop
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop-demo.ps1"
pause
