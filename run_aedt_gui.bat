@echo off
cd /d "%~dp0"
set PYTHONPATH=
rem Prefer pyw (windowed launcher). PATH pythonw may point to a build without tkinter.
where pyw >nul 2>nul && (start "" pyw -3.12 "%~dp0aedt_gui.py" & exit /b 0)
where pyw >nul 2>nul && (start "" pyw -3 "%~dp0aedt_gui.py" & exit /b 0)
if exist "C:\Users\admin\AppData\Local\Programs\Python\Python312\pythonw.exe" (
    start "" "C:\Users\admin\AppData\Local\Programs\Python\Python312\pythonw.exe" "%~dp0aedt_gui.py" & exit /b 0
)
echo [ERROR] No Python with tkinter found. Install Python 3.9+ and tick "tcl/tk and IDLE".
pause
