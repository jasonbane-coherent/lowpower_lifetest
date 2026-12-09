$ErrorActionPreference = 'Stop'
$Bundle = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonInstaller = Join-Path $Bundle 'python-3.13.14-amd64.exe'
$Wheels = Join-Path $Bundle 'wheels'
if (-not (Test-Path $PythonInstaller)) { throw "Missing $PythonInstaller" }
if (-not (Test-Path $Wheels)) { throw "Missing $Wheels" }
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Start-Process -FilePath $PythonInstaller -ArgumentList '/quiet InstallAllUsers=0 PrependPath=1 Include_test=0' -Wait
}
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { throw 'Python was not found after installation. Open a new PowerShell window and run this script again.' }
& python -m pip install --no-index --find-links $Wheels --requirement (Join-Path $Bundle 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Offline package installation failed.' }
Write-Host 'Offline Zaber test environment is ready.' -ForegroundColor Green
python --version
