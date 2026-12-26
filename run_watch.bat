@echo off
cd /d "%~dp0"
echo [%date% %time%] BAT START >> "D:\StudyLab\literature\logs\task_debug.log"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
"C:\Users\huawei\AppData\Local\Programs\Python\Python314\python.exe" daily_watch.py >> "D:\StudyLab\literature\logs\task_debug.log" 2>&1
echo [%date% %time%] EXITCODE=%errorlevel% >> "D:\StudyLab\literature\logs\task_debug.log"
