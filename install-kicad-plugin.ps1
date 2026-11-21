param(
    [string]$PluginsDir,
    [string]$KiCadBin
)

$ErrorActionPreference = 'Stop'
$kicadVersion = '10.0'
$registrationArgs = @()
if ($KiCadBin) {
    $binDir = (Resolve-Path -LiteralPath $KiCadBin).Path
    $kicadCli = Join-Path $binDir 'kicad-cli.exe'
    if (-not (Test-Path -LiteralPath $kicadCli -PathType Leaf)) {
        throw "KiCad CLI was not found at $kicadCli."
    }
    $kicadVersion = Split-Path (Split-Path $binDir -Parent) -Leaf
    if (-not $PluginsDir -and $kicadVersion -notmatch '^\d+\.\d+$') {
        throw 'Specify -PluginsDir when the KiCad installation directory does not include its version.'
    }
    $registrationArgs = @('--kicad-cli', $kicadCli)
}
if (-not $PluginsDir) {
    $documents = $env:KICAD_DOCUMENTS_HOME
    if (-not $documents) {
        $documents = [Environment]::GetFolderPath('MyDocuments')
    }
    $PluginsDir = Join-Path $documents "KiCad/$kicadVersion/plugins"
}
$PluginsDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PluginsDir)

$previousEnvironment = $env:UV_PROJECT_ENVIRONMENT
$previousPythonDir = $env:UV_PYTHON_INSTALL_DIR
Push-Location -LiteralPath $PSScriptRoot
try {
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $PSScriptRoot '.venv-kicad-plugin'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $PSScriptRoot '.uv-python'
    uv run --locked --extra kicad-plugin python -m eda_agent.kicad_plugin --register $PluginsDir @registrationArgs
    if ($LASTEXITCODE -ne 0) {
        throw "EDA Agent plugin installation failed (exit code $LASTEXITCODE)."
    }
} finally {
    Pop-Location
    $env:UV_PROJECT_ENVIRONMENT = $previousEnvironment
    $env:UV_PYTHON_INSTALL_DIR = $previousPythonDir
}
