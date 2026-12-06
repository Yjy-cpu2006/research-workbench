@echo off
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 goto RUNPY
py -3 workbench.py
goto END
:RUNPY
python workbench.py
:END
pause
