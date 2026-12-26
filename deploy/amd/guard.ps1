$ErrorActionPreference='Stop'
$body = @'
$ErrorActionPreference='Stop'
while ($true) {
  $state = if (Get-Process | Where-Object ProcessName -Like 'PathOfExile*') {'game'} else {'free'}
  [IO.File]::WriteAllText('D:\Compute\paddleocr.guard', $state)
  Start-Sleep 3
}
'@
$encoded=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($body))
$a=New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument "-NoProfile -NonInteractive -EncodedCommand $encoded"
$t=New-ScheduledTaskTrigger -AtStartup
$o=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 50 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName PaddleOCR-GameGuard -Action $a -Trigger $t -Settings $o -User SYSTEM -Force | Out-Null
Start-ScheduledTask -TaskName PaddleOCR-GameGuard
