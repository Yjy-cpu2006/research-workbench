@echo off
setlocal EnableDelayedExpansion
c:\Windows\System32\schtasks.exe /delete /TN "Daily_Paper_Research" /F > D:\科研工作台\test.log 2>&1
echo %ERRORLEVEL%>>D:\科研工作台\test.log
c:\Windows\System32\schtasks.exe /create /XML test.xml >>D:\科研工作台\test.log 2>&1
c:\Windows\System32\tasklist /F >>D:\科研工作台\test.log 2>&1
echo Done >>D:\科研工作台\test.log
endlocal
