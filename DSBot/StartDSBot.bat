@echo off
setlocal
title DSBot
chcp 65001 >nul
echo [1/5] DSBot - Проверка Python и компонентов Windows...
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "TESTPY=import sys,struct,tkinter,venv,ensurepip;assert (3,11) <= sys.version_info[:2] <= (3,14) and struct.calcsize('P')==8"
set "DEFAULTPY=%LocalAppData%\Programs\Python\Python314\python.exe"
if not exist "app\start.py" goto unpack
if exist "app\.venv\Scripts\python.exe" (
    "app\.venv\Scripts\python.exe" -I -c "%TESTPY%" >nul 2>&1
    if not errorlevel 1 goto local
)
py -3 -I -c "%TESTPY%" >nul 2>&1
if not errorlevel 1 goto launcher
if exist "%DEFAULTPY%" (
    "%DEFAULTPY%" -I -c "%TESTPY%" >nul 2>&1
    if not errorlevel 1 goto installed
)
python -I -c "%TESTPY%" >nul 2>&1
if not errorlevel 1 goto system
echo [1/5] Загрузка Python 3.14.4 x64 с python.org...
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; $file=Join-Path ([IO.Path]::GetTempPath()) ('dsbot-'+[guid]::NewGuid()+'.exe'); try { Invoke-WebRequest -UseBasicParsing 'https://www.python.org/ftp/python/3.14.4/python-3.14.4-amd64.exe' -OutFile $file; Write-Host '[1/5] Проверка установщика Python...'; if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne 'B571567BD11EA98FD7A2CF85791D2C8557A63B1E04E9D1DAE665A275CAC87F1B') {throw 'Python download failed verification'}; Write-Host '[1/5] Установка Python для текущего пользователя...'; $job=Start-Process -FilePath $file -ArgumentList '/quiet InstallAllUsers=0 PrependPath=0 Include_launcher=0 Include_test=0 Include_pip=1 Include_tcltk=1 AssociateFiles=0 Shortcuts=0' -WindowStyle Hidden -PassThru -Wait; if ($job.ExitCode -notin 0,3010) {throw 'Python setup failed'} } finally { if (Test-Path -LiteralPath $file) {Remove-Item -LiteralPath $file} }"
if errorlevel 1 goto missing
"%DEFAULTPY%" -I -c "%TESTPY%" >nul 2>&1
if errorlevel 1 goto missing
:installed
"%DEFAULTPY%" app\start.py
goto done
:local
"app\.venv\Scripts\python.exe" app\start.py
goto done
:launcher
py -3 app\start.py
goto done
:system
python app\start.py
goto done
:unpack
echo Сначала распакуйте весь архив в отдельную папку.
goto fail
:missing
echo Установите Python 3.11-3.14 x64 с Tcl/Tk с сайта https://www.python.org/downloads/windows/
goto fail
:done
if not errorlevel 1 exit /b 0
:fail
pause
exit /b 1
