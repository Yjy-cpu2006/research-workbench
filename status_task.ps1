$i = Get-ScheduledTaskInfo -TaskName 'Daily_Paper_Research'
Write-Host ("State      : " + (Get-ScheduledTask -TaskName 'Daily_Paper_Research').State)
Write-Host ("LastRunTime: " + $i.LastRunTime)
Write-Host ("LastResult : " + $i.LastTaskResult)
Write-Host ("NextRunTime: " + $i.NextRunTime)
