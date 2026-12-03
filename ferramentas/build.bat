@echo off
REM Gera dist\AgenteImpressao.exe e dist\InstalarAgente.exe
REM Uso: ferramentas\build.bat   (na pasta do repositório, com o Python 3.12 e o requirements.txt instalados)
setlocal
cd /d "%~dp0.."
python ferramentas\gerar_icone.py || exit /b 1
python -m PyInstaller --noconfirm --clean --onefile --noconsole ^
  --name AgenteImpressao --icon ferramentas\icone.ico ^
  --paths agente --hidden-import pystray._win32 ^
  --exclude-module bleak ^
  agente\agente_impressao.py || exit /b 1
python -m PyInstaller --noconfirm --clean --onefile --console ^
  --name InstalarAgente --icon ferramentas\icone.ico ^
  --paths agente ^
  instalador\instalador.py || exit /b 1
echo.
echo Pronto: dist\AgenteImpressao.exe e dist\InstalarAgente.exe
