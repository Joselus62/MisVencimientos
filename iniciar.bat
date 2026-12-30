@echo off
chcp 65001 > nul
title Control de Vencimientos

echo ========================================
echo   Iniciando Control de Vencimientos...
echo ========================================
echo.

REM Ir a la carpeta donde esta este archivo .bat
cd /d "%~dp0"

REM Verificar que exista el entorno virtual
if not exist "venv\Scripts\activate.bat" (
    echo [ERROR] No se encontro el entorno virtual "venv".
    echo Ejecuta primero en la terminal:
    echo   python -m venv venv
    echo   venv\Scripts\activate
    echo   pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

REM Activar el entorno virtual
call "venv\Scripts\activate.bat"

REM Abrir el navegador luego de 2 segundos para dar tiempo al servidor
start "" cmd /c "timeout /t 2 /nobreak > nul && start http://127.0.0.1:8000"

REM Iniciar FastAPI con Uvicorn
echo Servidor corriendo en http://127.0.0.1:8000
echo No cierres esta ventana mientras uses la aplicacion.
echo.
uvicorn main:app --host 127.0.0.1 --port 8000

echo.
echo El servidor se ha detenido.
pause