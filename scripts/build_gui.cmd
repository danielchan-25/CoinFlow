@echo off
rem Build the single executable in the project root.
setlocal
chcp 65001 >nul
set "PY=%DROIDFLEET_PYTHON%"
if not defined PY set "PY=python"
cd /d "%~dp0.." || exit /b 1
rem Keep intermediate files outside the project.
"%PY%" -m PyInstaller --noconfirm --distpath "%CD%" --workpath "%TEMP%\CoinFlow\pyinstaller" CoinFlow.spec
if errorlevel 1 exit /b 1
echo.
echo Built: %CD%\CoinFlow.exe
