param([switch]$DryRun)

# 事务管家 - 修复手机连接（局域网访问）
# 作用：让手机通过 WiFi 访问电脑上的后端服务
# 所有改动均可逆：禁用的是规则（不是删除），网络类型可随时改回
# 用法：双击 修复手机连接.bat
#      手动排查：powershell -ExecutionPolicy Bypass -File 修复手机连接.ps1 -DryRun

$ErrorActionPreference = 'Continue'
$log = Join-Path $PSScriptRoot '_手机连接诊断.log'
$PORT = 8000

function Write-Log {
    param([string]$Text, [string]$Color = 'Gray')
    Write-Host $Text -ForegroundColor $Color
    Add-Content -Path $log -Value $Text -Encoding UTF8
}

function Write-Step {
    param([string]$Text)
    Write-Host $Text -ForegroundColor White
    Add-Content -Path $log -Value $Text -Encoding UTF8
}

"" | Out-File -FilePath $log -Encoding UTF8
Write-Log "==== 诊断开始 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===="
if ($DryRun) { Write-Log "[模式] 演练（不修改任何系统设置）" }

# ---------- 0. 管理员 ----------
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin -and -not $DryRun) {
    Write-Log "[失败] 没有管理员权限，无法修改防火墙" 'Red'
    Write-Log "       请右键 修复手机连接.bat -> 以管理员身份运行" 'Yellow'
    exit 1
}
if ($isAdmin) { Write-Log "[1/6] 管理员权限: 已获得" } else { Write-Log "[1/6] 管理员权限: 演练模式跳过" }

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "   事务管家 · 修复手机连接" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""

# ---------- 1. 解除针对 Python 的公用网络阻断 ----------
Write-Step "  [1/6] 检查系统对 Python 的入站阻断 ..."
$pyBlocks = @()
try {
    $allBlocks = Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True -ErrorAction SilentlyContinue
    foreach ($r in $allBlocks) {
        $af = $r | Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue
        if ($af -and $af.Program -and $af.Program -like '*python*') {
            $pyBlocks += $r
        }
    }
} catch { }

if ($pyBlocks.Count -gt 0) {
    foreach ($r in $pyBlocks) {
        if ($DryRun) {
            Write-Log ("        [演练] 将禁用阻止规则: " + $r.DisplayName + " [" + $r.Profile + "]")
        } else {
            try {
                Disable-NetFirewallRule -Name $r.Name -ErrorAction Stop
                Write-Log ("        [完成] 已禁用阻止规则: " + $r.DisplayName + " [" + $r.Profile + "]") 'Green'
            } catch {
                Write-Log ("        [失败] 无法禁用 " + $r.DisplayName + ": " + $_.Exception.Message) 'Yellow'
            }
        }
    }
} else {
    Write-Log "        没有针对 Python 的阻止规则，跳过" 'Green'
}

# ---------- 2. 放行端口 ----------
Write-Step "  [2/6] 放行入站 TCP $PORT ..."
$ruleName = "事务管家 $PORT"
if ($DryRun) {
    Write-Log ("        [演练] 将重建允许规则: $ruleName (TCP $PORT, 所有配置文件)")
} else {
    try {
        Remove-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow -Protocol TCP -LocalPort $PORT -Profile Any -Enabled True -ErrorAction Stop | Out-Null
        Write-Log "        [完成] 端口 $PORT 已放行（域/专用/公用 全部生效）" 'Green'
        Write-Log "[2/6] 端口放行: 成功"
    } catch {
        Write-Log ("        [失败] " + $_.Exception.Message) 'Red'
        Write-Log ("[2/6] 端口放行: 失败 " + $_.Exception.Message)
    }
}

# ---------- 3. 放行程序 ----------
Write-Step "  [3/6] 放行后端程序 ..."
$pyCandidates = @(
    (Join-Path $PSScriptRoot '.venv\Scripts\python.exe'),
    (Join-Path $env:USERPROFILE '.workbuddy\binaries\python\versions\3.13.12\python.exe')
)
$idx = 0
$ok = 0
foreach ($exe in $pyCandidates) {
    if (-not (Test-Path $exe)) {
        Write-Log ("        [跳过] 不存在: " + $exe) 'DarkGray'
        continue
    }
    $idx++
    $pname = "事务管家 Python $idx"
    if ($DryRun) {
        Write-Log ("        [演练] 将放行程序: " + $exe)
        $ok++
        continue
    }
    try {
        Remove-NetFirewallRule -DisplayName $pname -ErrorAction SilentlyContinue
        New-NetFirewallRule -DisplayName $pname -Direction Inbound -Action Allow -Program $exe -Profile Any -Enabled True -ErrorAction Stop | Out-Null
        $ok++
        Write-Log ("        [完成] 已放行: " + $exe) 'Green'
    } catch {
        Write-Log ("        [失败] " + $exe + " : " + $_.Exception.Message) 'Yellow'
    }
}
Write-Log "[3/6] 程序放行: $ok 个"

# ---------- 4. 网络类型 ----------
Write-Step "  [4/6] 检查网络类型 ..."
$publicProfiles = @()
try {
    $publicProfiles = @(Get-NetConnectionProfile -ErrorAction SilentlyContinue | Where-Object { $_.NetworkCategory -eq 'Public' })
} catch { }

if ($publicProfiles.Count -gt 0) {
    foreach ($p in $publicProfiles) {
        if ($DryRun) {
            Write-Log ("        [演练] 将把 " + $p.Name + " 从「公用」改为「专用」")
            continue
        }
        try {
            Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private -ErrorAction Stop
            Write-Log ("        [完成] " + $p.Name + " 已改为「专用」网络") 'Green'
            Write-Log ("[4/6] 网络类型: " + $p.Name + " Public -> Private")
        } catch {
            Write-Log ("        [失败] " + $p.Name + " 改不了: " + $_.Exception.Message) 'Yellow'
            Write-Log ("[4/6] 网络类型: " + $p.Name + " 修改失败")
        }
    }
} else {
    Write-Log "        当前已是「专用」网络，无需修改" 'Green'
    Write-Log "[4/6] 网络类型: 已是专用"
}

# ---------- 5. 地址与监听 ----------
Write-Step "  [5/6] 读取地址并检查服务 ..."
$lanIp = $null
try {
    $pyexe = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    $lanpy = Join-Path $PSScriptRoot 'scripts\lan_info.py'
    if ((Test-Path $pyexe) -and (Test-Path $lanpy)) {
        $out = & $pyexe $lanpy 2>$null
        foreach ($line in $out) {
            if ($line -match '^IP=(.+)$') { $lanIp = $Matches[1].Trim() }
        }
    }
} catch { }
if (-not $lanIp) { $lanIp = '127.0.0.1' }

$conn = Get-NetTCPConnection -LocalPort $PORT -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($conn) {
    $procPath = ''
    try { $procPath = (Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue).Path } catch { }
    Write-Log ("        [正常] 端口 $PORT 正在监听（PID " + $conn.OwningProcess + "）") 'Green'
    Write-Log ("[5/6] 监听: 正常 PID=" + $conn.OwningProcess)
    Write-Log ("        进程: " + $procPath)
} else {
    Write-Log "        [未运行] 请先双击「启动局域网服务.bat」" 'Yellow'
    Write-Log "[5/6] 监听: 无"
}

# ---------- 6. 复查 ----------
Write-Step "  [6/6] 复查端口规则 ..."
if ($DryRun) {
    Write-Log "        [演练] 跳过复查"
} else {
    $check = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($check -and $check.Action -eq 'Allow' -and "$($check.Enabled)" -eq 'True') {
        Write-Log "        [确认] 端口规则已生效" 'Green'
        Write-Log "[6/6] 规则复查: 存在且允许"
    } else {
        Write-Log "        [异常] 规则状态不对" 'Red'
        Write-Log "[6/6] 规则复查: 异常"
    }
}

# ---------- 输出 ----------
Write-Host ""
Write-Host "------------------------------------------------------------" -ForegroundColor Cyan
Write-Host "  下一步，用手机验证（这一步只有手机能做）：" -ForegroundColor White
Write-Host ""
Write-Host ("     手机浏览器打开    http://" + $lanIp + ":" + $PORT + "/healthz") -ForegroundColor Yellow
Write-Host ""
Write-Host "     看到 ok:true  ->  网络已通，回 App 点连接"
Write-Host "     打不开        ->  不是电脑的问题，是 WiFi 隔离或手机不在同一网络"
Write-Host "------------------------------------------------------------" -ForegroundColor Cyan
Write-Host ""
Write-Log ("局域网地址: " + $lanIp)
Write-Log "==== 诊断结束 ===="
Write-Host "  诊断日志：_手机连接诊断.log" -ForegroundColor DarkGray
Write-Host ""
