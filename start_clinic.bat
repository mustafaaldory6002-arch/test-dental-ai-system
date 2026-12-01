@echo off
setlocal

cd /d "%~dp0"

if exist "venv\Scripts\activate.bat" (
    call "venv\Scripts\activate.bat"
)

start "Dental Clinic Server" cmd /k "python -m uvicorn main2:app --host 127.0.0.1 --port 8000 --reload"

timeout /t 3 /nobreak >nul

start "" "%~dp0clinical_workspace.html"

endlocal