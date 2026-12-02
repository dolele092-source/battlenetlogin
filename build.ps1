$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    # The spec uses these files for the executable icon and the app's bundled assets.
    foreach ($iconName in 'app_icon.ico', 'app_icon.png') {
        $iconPath = Join-Path $PSScriptRoot "src\bnet_switcher\assets\$iconName"
        if (-not (Test-Path -LiteralPath $iconPath -PathType Leaf)) {
            throw "Missing icon asset $iconPath. Regenerate it with scripts/generate_icon.py."
        }
    }

    $venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw "Virtual environment creation failed (exit $LASTEXITCODE)." }
    }

    & $venvPython -m pip install -e '.[build]'
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed (exit $LASTEXITCODE)." }

    $dist = Join-Path $PSScriptRoot 'dist'
    $work = Join-Path $PSScriptRoot 'build'
    $spec = Join-Path $PSScriptRoot 'BattleNetLoginSwitcher.spec'
    & $venvPython -m PyInstaller --noconfirm --clean --distpath $dist --workpath $work $spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit $LASTEXITCODE)." }

    $executable = Join-Path $dist 'BattleNetLoginSwitcher.exe'
    if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
        throw "PyInstaller did not produce $executable."
    }
    $smoke = Start-Process -FilePath $executable -ArgumentList '--smoke-test' -Wait -PassThru
    if ($smoke.ExitCode -ne 0) { throw "Executable smoke test failed (exit $($smoke.ExitCode))." }
    Write-Output "Built $executable (smoke test exit 0)."
}
finally {
    Pop-Location
}
