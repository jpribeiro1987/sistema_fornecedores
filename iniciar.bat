@echo off
setlocal
chcp 65001 >nul
title Hospital Santo Antonio - Gestao de Fornecedores

cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
    echo [HSA] Ambiente virtual .venv nao encontrado. Criando automaticamente...
    set "SYS_PY="
    where python >nul 2>&1 && (
        python --version >nul 2>&1 && set "SYS_PY=python"
    )
    if not defined SYS_PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
        set "SYS_PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    )
    if not defined SYS_PY (
        echo [ERRO] Python 3 nao encontrado. Instale o Python 3 e tente novamente.
        pause
        exit /b 1
    )

    "%SYS_PY%" -m venv .venv
    if errorlevel 1 (
        echo [ERRO] Falha ao criar o ambiente virtual .venv.
        pause
        exit /b 1
    )

    echo [HSA] Instalando dependencias de requirements.txt...
    "%VENV_PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERRO] Falha ao instalar dependencias.
        pause
        exit /b 1
    )
)

echo Iniciando servidor em http://localhost:8800 ...
"%VENV_PY%" run.py

if errorlevel 1 (
    echo.
    echo [ERRO] O servidor foi encerrado com erro.
    pause
)
endlocal
