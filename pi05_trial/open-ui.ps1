$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
Add-Type -AssemblyName System.Windows.Forms
$folder = Join-Path $env:LOCALAPPDATA 'JarvisArmTrial'
$saved = Join-Path $folder 'python.txt'

function Test-KortexPython([string]$Path) {
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    if ([IO.Path]::GetFileName($Path) -notmatch '^python(?:3(?:\.\d+)?)?\.exe$' -or
        $Path -match '\\WindowsApps\\') { return $false }
    try {
        & $Path -X utf8 -c "import tkinter; from kortex_api.autogen.client_stubs.BaseClientRpc import BaseClient" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

try {
    if (-not (Get-Command ssh.exe -CommandType Application -ErrorAction SilentlyContinue)) {
        throw '请先在 Windows“可选功能”中安装 OpenSSH 客户端，再重新打开。'
    }
    $previous = if (Test-Path -LiteralPath $saved) { (Get-Content -LiteralPath $saved -Raw -Encoding UTF8).Trim() }
    $standard = Join-Path $env:USERPROFILE 'Documents\KinovaKortex\work\kortex-env\Scripts\python.exe'
    $usingPath = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $pythonPath = $null
    $candidates = @($env:JARVIS_KORTEX_PYTHON, $previous, $standard, $usingPath.Source) | Select-Object -Unique
    foreach ($item in $candidates) {
        if (Test-KortexPython $item) { $pythonPath = $item; break }
    }
    while (-not $pythonPath) {
        $dialog = New-Object System.Windows.Forms.OpenFileDialog
        $dialog.Title = '请选择装有 Kinova Kortex SDK 的 python.exe'
        $dialog.Filter = 'Python 解释器 (python*.exe)|python*.exe'
        $choice = $dialog.ShowDialog()
        $selected = $dialog.FileName
        $dialog.Dispose()
        if ($choice -ne 'OK') { exit 0 }
        if (Test-KortexPython $selected) { $pythonPath = $selected; break }
        [void][System.Windows.Forms.MessageBox]::Show('这个解释器无法导入 Kortex SDK 或 tkinter。请选择原来能读取机械臂的 Python 环境。', '选择 Kortex Python')
    }
    New-Item -ItemType Directory -Path $folder -Force | Out-Null
    Set-Content -LiteralPath $saved -Value $pythonPath -Encoding UTF8
    & $pythonPath -X utf8 -c "import cv2, cv2_enumerate_cameras"
    if ($LASTEXITCODE -ne 0) {
        $answer = [System.Windows.Forms.MessageBox]::Show('这台电脑的 Kortex Python 缺少相机组件，现在安装吗？', '首次设置', 'YesNo')
        if ($answer -ne 'Yes') { exit 0 }
        & $pythonPath -X utf8 -m pip install -r (Join-Path $PSScriptRoot 'pi05_arm\requirements-camera.txt')
        if ($LASTEXITCODE -ne 0) { throw '相机组件安装失败，请检查网络并重新打开。' }
    }
    & $pythonPath -X utf8 -m pi05_arm.desktop
    if ($LASTEXITCODE -ne 0) { throw '试跑窗口异常退出，后台窗口有详细错误。' }
} catch {
    [void][System.Windows.Forms.MessageBox]::Show($_.Exception.Message, '启动机械臂试跑')
    exit 1
}
