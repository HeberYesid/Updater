@echo off
setlocal
where pythonw.exe >nul 2>nul
if errorlevel 1 (
    echo No se encontro pythonw.exe en el PATH. Instala Python 3.13 con Tcl/Tk o abre Parte Semanal.pyw con tu Python.
    pause
    exit /b 1
)
start "" pythonw.exe "%~dp0app.py"
