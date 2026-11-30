param(
    [string]$PythonPath = (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')
)

$ErrorActionPreference = 'Stop'
$projectDirectory = $PSScriptRoot
$pythonExecutable = (Resolve-Path -LiteralPath $PythonPath -ErrorAction Stop).Path
$pythonWindowless = Join-Path (Split-Path -Parent $pythonExecutable) 'pythonw.exe'
$collector = Join-Path $projectDirectory 'journal_weekly.py'
$reader = Join-Path $projectDirectory 'journal_report_chrome.py'
if (!(Test-Path -LiteralPath $pythonWindowless) -or !(Test-Path -LiteralPath $collector) -or !(Test-Path -LiteralPath $reader)) {
    throw 'Missing journal digest scripts or pythonw.exe.'
}
if ((Get-TimeZone).Id -ne 'China Standard Time') {
    throw 'This setup expects the Windows local time zone to be UTC+08:00 China Standard Time.'
}
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$collectionSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 15) -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$readerSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$tasks = @(
    @{
        Name='JournalDigest.DailyCollect'
        Script=$collector
        Mode='collect'
        Trigger=(New-ScheduledTaskTrigger -Daily -At (Get-Date -Hour 18 -Minute 30 -Second 0))
        Settings=$collectionSettings
        Description='Save journal records and source status once a day.'
    },
    @{
        Name='JournalDigest.WeeklyPublish'
        Script=$collector
        Mode='weekly'
        Trigger=(New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At (Get-Date -Hour 19 -Minute 0 -Second 0))
        Settings=$collectionSettings
        Description='Refresh records and publish the previous seven complete days at 19:00 on Sunday.'
    },
    @{
        Name='JournalDigest.ChromeReader'
        Script=$reader
        Mode=''
        Trigger=(New-ScheduledTaskTrigger -AtLogOn -User $principal.UserId)
        Settings=$readerSettings
        Description='Serve the latest digest and historical weeks on loopback port 8767.'
    }
)
foreach ($task in $tasks) {
    $existing = Get-ScheduledTask -TaskName $task.Name -TaskPath '\' -ErrorAction SilentlyContinue
    if ($existing -and $existing.Actions[0].WorkingDirectory -ne $projectDirectory) {
        throw "Existing task $($task.Name) belongs to another directory."
    }
}
foreach ($task in $tasks) {
    $argumentText = ('-B "{0}" {1}' -f $task.Script, $task.Mode).Trim()
    $action = New-ScheduledTaskAction -Execute $pythonWindowless -Argument $argumentText -WorkingDirectory $projectDirectory
    Register-ScheduledTask -TaskName $task.Name -TaskPath '\' -Action $action -Trigger $task.Trigger -Settings $task.Settings -Principal $principal -Description $task.Description -Force | Out-Null
}
foreach ($task in $tasks) {
    $registered = Get-ScheduledTask -TaskName $task.Name -TaskPath '\'
    $info = Get-ScheduledTaskInfo -InputObject $registered
    [PSCustomObject]@{Name=$registered.TaskName; State=$registered.State; NextRun=$info.NextRunTime; Action=$registered.Actions[0].Arguments}
}
