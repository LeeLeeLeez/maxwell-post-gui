@echo off
cd /d "%~dp0"
set PYTHONPATH=
rem Console launcher: keeps the window open so tracebacks are visible.
where py >nul 2>nul && (py -3.12 "%~dp0aedt_gui.py" & goto :end)
where py >nul 2>nul && (py -3 "%~dp0aedt_gui.py" & goto :end)
if exist "C:\Users\admin\AppData\Local\Programs\Python\Python312\python.exe" (
    "C:\Users\admin\AppData\Local\Programs\Python\Python312\python.exe" "%~dp0aedt_gui.py"
    goto :end
)
echo [ERROR] No Python with tkinter found.
:end
pause
