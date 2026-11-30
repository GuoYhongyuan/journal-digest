param(
    [string]$PythonPath,
    [switch]$Schedule
)

$ErrorActionPreference = 'Stop'
if ($PythonPath) {
    $basePython = (Resolve-Path -LiteralPath $PythonPath).Path
} else {
    $pythonCommand = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue
    if (!$pythonCommand) {
        throw 'Install Python 3.11 or newer, or pass -PythonPath with the full path to python.exe.'
    }
    $basePython = $pythonCommand.Source
}

& $basePython -B -c "import sys; raise SystemExit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) {
    throw 'Python 3.11 or newer is required. Use -PythonPath to select a different interpreter.'
}

$environmentPath = Join-Path $PSScriptRoot '.venv'
$environmentPython = Join-Path $environmentPath 'Scripts\python.exe'
if (!(Test-Path -LiteralPath $environmentPython)) {
    & $basePython -m venv $environmentPath
    if ($LASTEXITCODE -ne 0) { throw 'Unable to create the virtual environment.' }
}

$requirements = Join-Path $PSScriptRoot 'requirements.txt'
& $environmentPython -m pip --disable-pip-version-check install -r $requirements
if ($LASTEXITCODE -ne 0) { throw 'Unable to install Journal Digest dependencies.' }

if ($Schedule) {
    & (Join-Path $PSScriptRoot 'install_journal_tasks.ps1') -PythonPath $environmentPython
}

Write-Output 'Setup complete. Open open_journal_report_in_chrome.cmd to start Journal Digest.'
