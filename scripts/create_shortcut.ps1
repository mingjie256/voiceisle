# Creates a zero-console Desktop shortcut for 声屿 · VoiceIsle using your local Python environment.
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $Pyw) {
    $LocalVenv = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
    if (Test-Path $LocalVenv) { $Pyw = $LocalVenv }
}
if (-not $Pyw) {
    throw "pythonw.exe not found. Activate your Python venv or install Python 3.11+."
}
$Desktop = [Environment]::GetFolderPath("Desktop")
$LnkPath = Join-Path $Desktop "声屿 VoiceIsle.lnk"
$Shell = New-Object -ComObject WScript.Shell
$Sc = $Shell.CreateShortcut($LnkPath)
$Sc.TargetPath = $Pyw
$Sc.Arguments = "`"$RepoRoot\voiceisle.py`""
$Sc.WorkingDirectory = $RepoRoot
$Sc.IconLocation = "$RepoRoot\assets\voiceisle.ico,0"
$Sc.Description = "声屿 · VoiceIsle — 全双工语音桌面智能体"
$Sc.Save()
Write-Host "Created shortcut: $LnkPath"
