# 找不到 Codex 自带的 Python 时，由 安装.cmd 或 卸载.cmd 调用：安装时说明缺什么，卸载时用系统自带的 PowerShell 清理。
param([string]$Action)
$title = '阅稿 安装与卸载'
$shell = New-Object -ComObject WScript.Shell
$id = 'YueGao.LaTeX'
$classes = 'HKCU:\Software\Classes'
$windows = 'HKCU:\Software\Microsoft\Windows\CurrentVersion'

if ($Action -ne 'remove') {
    $path = "$env:USERPROFILE\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\pythonw.exe"
    [void]$shell.Popup("无法安装：找不到 Codex 自带的 Python。`n`n应在此处：`n$path`n`n请先在这台电脑上安装并打开一次 Codex，然后再试。", 0, $title, 0x10010)
    exit 1
}
if ($shell.Popup("要卸载阅稿吗？`n`n会清除：打开方式的登记、本机的窗口和阅读位置设置。`n不会动：你的文稿、备份，以及阅稿文件夹本身。", 0, $title, 0x10124) -ne 6) { exit 1 }

function Remove-Empty($key) {
    $k = Get-Item -LiteralPath $key -ErrorAction SilentlyContinue
    if ($k -and $k.ValueCount -eq 0 -and $k.SubKeyCount -eq 0) { Remove-Item -LiteralPath $key }
}
foreach ($e in '.tex', '.ltx', '.sty', '.cls', '.bib') {
    Remove-ItemProperty -LiteralPath "$classes\$e\OpenWithProgids" -Name $id -ErrorAction SilentlyContinue
    Remove-ItemProperty -LiteralPath "$windows\Explorer\FileExts\$e\OpenWithProgids" -Name $id -ErrorAction SilentlyContinue
    Remove-ItemProperty -LiteralPath "$windows\ApplicationAssociationToasts" -Name "${id}_$e" -ErrorAction SilentlyContinue
    Remove-Empty "$classes\$e\OpenWithProgids"
    Remove-Empty "$classes\$e"
}
Remove-ItemProperty -LiteralPath 'HKCU:\Software\RegisteredApplications' -Name 'YueGao' -ErrorAction SilentlyContinue
foreach ($key in 'HKCU:\Software\YueGao', "$classes\$id") {
    if (Test-Path -LiteralPath $key) { Remove-Item -LiteralPath $key -Recurse }
}
$settings = Join-Path $env:LOCALAPPDATA '阅稿'
foreach ($f in 'settings.json', 'error.log') { Remove-Item -LiteralPath (Join-Path $settings $f) -ErrorAction SilentlyContinue }
if ((Test-Path -LiteralPath $settings) -and -not (Get-ChildItem -LiteralPath $settings -Force)) { Remove-Item -LiteralPath $settings }
[void]$shell.Popup('已清理干净。不再需要的话，可以直接删除阅稿文件夹，删除前请先看一眼里面的“备份”。', 0, $title, 0x10040)
