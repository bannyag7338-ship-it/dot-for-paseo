# Dot for Paseo uninstaller (Windows PowerShell 5.1 or later). Run:
#   powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
# Test mode (for the project's own tests only): DOT_TEST_MODE=1 with LOCALAPPDATA under the temp folder honors
# DOT_TASK_SUFFIX, DOT_ASSUME_YES, DOT_DELETE, DOT_SKIP_PLUGIN. Otherwise they are ignored.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$Root = Join-Path $env:LOCALAPPDATA 'DotForPaseo'
$Script:TestMode = $false
if ($env:DOT_TEST_MODE -eq '1' -and $env:LOCALAPPDATA -and $env:TEMP) {
  $tempFull = [IO.Path]::GetFullPath($env:TEMP).TrimEnd([char]92) + [char]92
  $localFull = [IO.Path]::GetFullPath($env:LOCALAPPDATA).TrimEnd([char]92) + [char]92
  if ($localFull.StartsWith($tempFull, [StringComparison]::OrdinalIgnoreCase)) { $Script:TestMode = $true }
}
function Hook([string]$name) {
  if (-not $Script:TestMode) { return $null }
  return [Environment]::GetEnvironmentVariable($name)
}
$TaskName = 'DotForPaseo Bridge (' + $env:USERNAME + ')' + (Hook 'DOT_TASK_SUFFIX')
$Lang = 'ko'
$JsonPath = Join-Path $Root 'paseo.json'
if (Test-Path $JsonPath) {
  try {
    $saved = Get-Content -Raw -Encoding UTF8 $JsonPath | ConvertFrom-Json
    if ($saved.lang -eq 'en') { $Lang = 'en' }
  } catch { }
}

$Msg = @{
  ko = @{
    admin = '관리자 권한으로 실행하지 마세요. 일반 PowerShell 창에서 다시 실행하세요.'
    task = '예약 작업을 멈추고 삭제했습니다.'
    notask = '삭제할 예약 작업이 없습니다.'
    plugin = '파세오 플러그인을 제거했습니다. 목록에서 사라지기까지 몇 초 걸립니다.'
    noplugin = '제거할 파세오 플러그인이 없습니다.'
    nopaseo = '파세오 명령(paseo)을 찾지 못해 플러그인은 건드리지 않았습니다.'
    ask = '설치 폴더도 지울까요? 키, 작업 기록, 로그와 가상환경이 모두 지워집니다. (y/N)'
    deleted = '설치 폴더를 지웠습니다.'
    kept = '설치 폴더는 그대로 두었습니다.'
    note = '이 제거는 ChatGPT 계정에 준 권한을 취소하지 않고, 이미 시작된 작업도 멈추지 않습니다. 직접 켠 브릿지 창이 있으면 직접 닫으세요.'
    fail = '제거가 중단됐습니다. 단계'
  }
  en = @{
    admin = 'Do not run this as administrator. Run it again in a normal PowerShell window.'
    task = 'Stopped and deleted the scheduled task.'
    notask = 'There is no scheduled task to delete.'
    plugin = 'Removed the Paseo plugin. It takes a few seconds to disappear from the list.'
    noplugin = 'There is no Paseo plugin to remove.'
    nopaseo = 'The paseo command was not found, so the plugin was left alone.'
    ask = 'Delete the installation folder too? This removes keys, job history, logs and the virtual environment. (y/N)'
    deleted = 'Deleted the installation folder.'
    kept = 'Kept the installation folder.'
    note = 'Uninstalling does not revoke the permissions you gave your ChatGPT account and does not stop jobs that already started. If you started the bridge in a window yourself, close that window.'
    fail = 'Uninstall stopped. Step'
  }
}
function T([string]$key) { return $Msg[$Lang][$key] }

function Invoke-Native([string]$exe, [string[]]$arguments) {
  $old = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    $out = & $exe @arguments 2>&1
    $code = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $old
  }
  return @{ Code = $code; Text = (($out | ForEach-Object { [string]$_ }) -join "`n") }
}

function Stop-OwnBridge {
  # Stopping the task can leave the bridge child running. End every process that runs from this venv.
  $prefix = (Join-Path $Root 'venv').TrimEnd([char]92) + [char]92
  $procs = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) }
  foreach ($proc in $procs) { Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 1
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if ((New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Write-Host ($Msg.ko.admin + ' / ' + $Msg.en.admin)
  exit 1
}

$step = 'task'
try {
  $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  if ($task) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host (T 'task')
  } else {
    Write-Host (T 'notask')
  }

  Stop-OwnBridge

  $step = 'plugin'
  if ((Hook 'DOT_SKIP_PLUGIN') -ne '1') {
    $paseo = $null
    foreach ($name in @('paseo.cmd', 'paseo')) {
      $cmd = Get-Command $name -ErrorAction SilentlyContinue
      if ($cmd) { $paseo = $cmd.Source; break }
    }
    if (-not $paseo) {
      Write-Host (T 'nopaseo')
    } else {
      $list = Invoke-Native $paseo @('plugin', 'ls')
      if ($list.Text -match '(?m)^\s*dot-for-paseo\s') {
        $remove = Invoke-Native $paseo @('plugin', 'remove', 'dot-for-paseo')
        if ($remove.Code -ne 0) { throw 'plugin-remove' }
        Write-Host (T 'plugin')
      } else {
        Write-Host (T 'noplugin')
      }
    }
  }

  $step = 'folder'
  $delete = $false
  if (Hook 'DOT_DELETE') {
    $delete = ((Hook 'DOT_DELETE') -eq '1')
  } elseif ((Hook 'DOT_ASSUME_YES') -ne '1') {
    $answer = (Read-Host (T 'ask')).Trim().ToLower()
    $delete = ($answer -eq 'y' -or $answer -eq 'yes')
  }
  if ($delete -and (Test-Path $Root)) {
    $full = [IO.Path]::GetFullPath($Root)
    $base = [IO.Path]::GetFullPath($env:LOCALAPPDATA)
    if ((Split-Path -Leaf $full) -ne 'DotForPaseo' -or -not $full.StartsWith($base, [StringComparison]::OrdinalIgnoreCase)) { throw 'path' }
    Remove-Item -LiteralPath $full -Recurse -Force
    Write-Host (T 'deleted')
  } else {
    Write-Host (T 'kept')
  }
  Write-Host (T 'note')
  exit 0
} catch {
  Write-Host ((T 'fail') + ': ' + $step)
  exit 1
}
