@echo off
chcp 65001 >nul
title geo-agent Reset Memory
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0reset-memory.ps1"
pause
