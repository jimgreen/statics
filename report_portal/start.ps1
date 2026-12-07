param(
    [string]$BindHost = "127.0.0.1",
    [Nullable[int]]$Port = $null,
    [string]$PythonExe = "",
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

# 优先使用 Python 3.11，避免不同大版本环境混用
$pyCmd = $null
$pyPrefix = @()
if ($PythonExe) {
    $pyCmd = $PythonExe
} elseif (Test-Path "D:\Python\Python311\python.exe") {
    $pyCmd = "D:\Python\Python311\python.exe"
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    $pyCmd = "py"
    $pyPrefix = @("-3.11")
} else {
    $pyCmd = "python"
}

$argsList = @((Join-Path $PSScriptRoot "app.py"))
if ($BindHost) {
    $argsList += @("--host", $BindHost)
}
if ($null -ne $Port) {
    $argsList += @("--port", "$Port")
}

if ($Foreground) {
    $argsList += "--foreground"
    Write-Host "前台调试模式启动 Statics Report Portal ($pyCmd $($pyPrefix -join ' '))..." -ForegroundColor Cyan
} else {
    $argsList += "--daemon"
    Write-Host "后台脱离模式启动 Statics Report Portal ($pyCmd $($pyPrefix -join ' '))..." -ForegroundColor Cyan
}

& $pyCmd @pyPrefix @argsList
exit $LASTEXITCODE
