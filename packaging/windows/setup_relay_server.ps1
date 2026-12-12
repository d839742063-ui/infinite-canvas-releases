# 国内中转服务器一键部署脚本（在腾讯云 Windows 服务器上以管理员 PowerShell 执行）
# 作用：安装 OpenSSH 服务端 + 生成自签 HTTPS 证书 + 配置端口转发所需的防火墙规则
$ErrorActionPreference = 'Stop'

Write-Host "=== 无限画布 · 国内中转服务器部署 ===" -ForegroundColor Cyan

# 1. 安装 OpenSSH 服务端（Windows 自带可选功能，无需外网下载）
Write-Host "[1/4] 检查并安装 OpenSSH 服务端..."
$cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' -ErrorAction SilentlyContinue
if ($cap -and $cap.State -ne 'Installed') {
    Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' | Out-Null
    Write-Host "  已安装 OpenSSH 服务端" -ForegroundColor Green
} elseif ($cap -and $cap.State -eq 'Installed') {
    Write-Host "  OpenSSH 服务端已存在" -ForegroundColor Green
} else {
    Write-Host "  无法查询系统功能，跳过安装（若 sshd 已存在不影响）" -ForegroundColor Yellow
}

# 2. 启动 sshd 服务并设为自动启动
Write-Host "[2/4] 启动 SSH 服务..."
$svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
if (-not $svc) {
    if (Test-Path "$env:WINDIR\System32\OpenSSH\sshd.exe") {
        & "$env:WINDIR\System32\OpenSSH\sshd.exe" --install | Out-Null
        $svc = Get-Service -Name sshd -ErrorAction SilentlyContinue
    }
}
if ($svc) {
    Set-Service -Name sshd -StartupType Automatic
    Start-Service -Name sshd -ErrorAction SilentlyContinue
    Write-Host "  sshd 状态: $($svc.Status)" -ForegroundColor Green
} else {
    Write-Host "  sshd 未安装成功，请检查系统版本" -ForegroundColor Red
}

# 3. 生成自签 HTTPS 证书（用于账号入口加密， CN = 服务器公网 IP）
Write-Host "[3/4] 生成自签 HTTPS 证书..."
$ip = '124.222.78.91'
$cert = Get-ChildItem -Path Cert:\LocalMachine\My | Where-Object { $_.Subject -eq "CN=$ip" } | Select-Object -First 1
if (-not $cert) {
    $cert = New-SelfSignedCertificate -DnsName $ip -TextExtension @("2.5.29.17={text}IPAddress=$ip") -CertStoreLocation "Cert:\LocalMachine\My" -NotAfter (Get-Date).AddYears(5) -KeyUsage DigitalSignature,KeyEncipherment -KeyAlgorithm RSA -KeyLength 2048
    Write-Host "  已生成证书，指纹: $($cert.Thumbprint)" -ForegroundColor Green
} else {
    Write-Host "  证书已存在，指纹: $($cert.Thumbprint)" -ForegroundColor Green
}

# 4. 开放防火墙端口
Write-Host "[4/4] 配置防火墙..."
foreach ($port in @(22, 9443, 10000)) {
    $ruleName = "InfiniteCanvas-Relay-$port"
    if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP -LocalPort $port -Action Allow | Out-Null
    }
    Write-Host "  端口 $port 已放行"
}

Write-Host ""
Write-Host "=== 服务器部署完成 ===" -ForegroundColor Cyan
Write-Host "证书指纹: $($cert.Thumbprint)"
Write-Host "下一步请在腾讯云控制台「防火墙/安全组」放行 TCP 22、9443、10000 端口。"
