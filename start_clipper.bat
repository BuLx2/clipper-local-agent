@echo off
title Clipper Bot Launcher
set "ROOT_DIR=%~dp0"

REM Optional local keys (optional pyannote HF_TOKEN / B-roll stock keys).
REM Put personal keys in start_clipper.local.bat (gitignored).
set PEXELS_API_KEY=
set GIPHY_API_KEY=
set PIXABAY_API_KEY=
set HF_TOKEN=
if exist "%ROOT_DIR%start_clipper.local.bat" call "%ROOT_DIR%start_clipper.local.bat"

echo Starting backend (uvicorn)...
start "Clipper Backend" cmd /k "cd /d "%ROOT_DIR%backend" && venv\Scripts\activate && uvicorn main:app --reload --port 8000"

echo Waiting for backend to boot...
timeout /t 5 /nobreak >nul

echo Starting frontend (npm run dev)...
start "Clipper Frontend" cmd /k "cd /d "%ROOT_DIR%frontend" && npm run dev"

echo Waiting for frontend to boot...
timeout /t 5 /nobreak >nul

echo Opening dashboard in browser...
start "" "http://localhost:5173"

echo.
echo All set. Two terminal windows are running (backend + frontend).
