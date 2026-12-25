param(
    [Parameter(Mandatory)][string] $Compiler,
    [Parameter(Mandatory)][string] $PythonZip,
    [Parameter(Mandatory)][string] $WebViewSdk,
    [Parameter(Mandatory)][string] $WebViewBootstrapper
)

$ErrorActionPreference = 'Stop'
$releaseCompiler = (Resolve-Path -LiteralPath $Compiler).ProviderPath
$releasePython = (Resolve-Path -LiteralPath $PythonZip).ProviderPath
$releaseWebViewSdk = (Resolve-Path -LiteralPath $WebViewSdk).ProviderPath
$releaseBootstrapper = (Resolve-Path -LiteralPath $WebViewBootstrapper).ProviderPath
$releaseCsc = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
$expectedPythonHash = '90905E64A840557D8C1BC4F5B74DB3D7EE85E3FFB217611CAC1C7813ACEA4159'
if ((Get-FileHash -LiteralPath $releasePython -Algorithm SHA256).Hash -ne $expectedPythonHash) {
    throw 'Expected the official Python 3.14.10 x64 embeddable package.'
}

$releaseRepo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).ProviderPath
$page = [System.IO.File]::ReadAllText((Join-Path $releaseRepo 'index.html'))
$coverVersion = [regex]::Match($page, '<p\b[^>]*\bid="coverVersion"[^>]*>\s*版本\s+([0-9]+\.[0-9]+\.[0-9]+)\s*</p>')
if (!$coverVersion.Success) { throw 'The canvas cover must specify a three-part release version.' }
$releaseVersion = $coverVersion.Groups[1].Value
$releaseOutput = Join-Path $releaseRepo '交付'
$releaseTempRoot = (Resolve-Path -LiteralPath ([System.IO.Path]::GetTempPath())).ProviderPath
$releaseStage = Join-Path $releaseTempRoot ('infinite-canvas-build-' + [guid]::NewGuid().ToString('N'))
$releasePayload = Join-Path $releaseStage 'payload'
$releaseRuntime = Join-Path $releasePayload 'runtime'
$releaseBuilt = Join-Path $releaseStage 'output'
$releaseFile = '无限画布-桌面版-Setup-Windows-x64.exe'
$versionedInstaller = '无限画布-桌面版-v' + $releaseVersion + '-Setup-Windows-x64.exe'
New-Item -ItemType Directory -Path $releaseRuntime, $releaseBuilt | Out-Null
$releaseSucceeded = $false

try {
    Expand-Archive -LiteralPath $releasePython -DestinationPath $releaseRuntime
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'CanvasSetup.nsi') -Destination $releaseStage
    foreach ($file in @('canvas_packaged_launcher.py', 'canvas.ico', '安装与使用.txt')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $releasePayload
    }
    foreach ($file in @('server.py', 'canvas_transfer.py', 'canvas_harness.py', 'roughcut.mjs')) {
        Copy-Item -LiteralPath (Join-Path $releaseRepo $file) -Destination $releasePayload
    }
    $vendor = New-Item -ItemType Directory -Path (Join-Path $releasePayload 'vendor')
    foreach ($lib in @('mediabunny.min.mjs','mediabunny-LICENSE.txt')) {
        Copy-Item -LiteralPath (Join-Path $releaseRepo "vendor/$lib") -Destination $vendor.FullName
    }
    $mobilePayload = Join-Path $releasePayload 'mobile'
    New-Item -ItemType Directory -Path $mobilePayload | Out-Null
    foreach ($file in @('server.py','relay.py','pool.py','canvas_mcp.py','pool_comfy.py','pool_presets.json','relay-ca.crt','desktop_sharing.py','client.js','mobile.css','manifest.webmanifest','icon-192.png','icon-512.png')) {
        Copy-Item -LiteralPath (Join-Path $releaseRepo ('mobile/' + $file)) -Destination $mobilePayload
    }
    & (Join-Path $releaseRuntime 'python.exe') -B (Join-Path $PSScriptRoot 'pool_presets.py') (Join-Path $mobilePayload 'pool_presets.json')
    if ($LASTEXITCODE -ne 0) { throw 'Canvas workflow registration failed.' }
    $desktopSdkFiles = @(
        'lib/net462/Microsoft.Web.WebView2.Core.dll',
        'lib/net462/Microsoft.Web.WebView2.WinForms.dll',
        'runtimes/win-x64/native/WebView2Loader.dll'
    )
    foreach ($file in $desktopSdkFiles) {
        $signedDll = Join-Path $releaseWebViewSdk $file
        $signature = Get-AuthenticodeSignature -LiteralPath $signedDll
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Microsoft Corporation') {
            throw "Unverified WebView2 SDK binary: $signedDll"
        }
        Copy-Item -LiteralPath $signedDll -Destination $releasePayload
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $releaseBootstrapper
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Microsoft Corporation') {
        throw 'Expected a signed Microsoft WebView2 Evergreen bootstrapper.'
    }
    Copy-Item -LiteralPath $releaseBootstrapper -Destination (Join-Path $releaseStage 'MicrosoftEdgeWebview2Setup.exe')
    Copy-Item -LiteralPath (Join-Path $releaseWebViewSdk 'LICENSE.txt') -Destination (Join-Path $releasePayload 'WebView2-LICENSE.txt')
    Copy-Item -LiteralPath (Join-Path $releaseWebViewSdk 'NOTICE.txt') -Destination (Join-Path $releasePayload 'WebView2-NOTICE.txt')
    $desktopExe = Join-Path $releasePayload 'InfiniteCanvas.exe'
    $desktopSource = Join-Path $PSScriptRoot 'desktop/CanvasDesktop.cs'
    $desktopIcon = Join-Path $releasePayload 'canvas.ico'
    $desktopCore = Join-Path $releasePayload 'Microsoft.Web.WebView2.Core.dll'
    $desktopWinForms = Join-Path $releasePayload 'Microsoft.Web.WebView2.WinForms.dll'
    $desktopArguments = @(
        '/nologo', '/target:winexe', '/platform:x64', '/langversion:5', '/optimize+', '/warnaserror+', '/codepage:65001'
        ('/out:' + $desktopExe), ('/win32icon:' + $desktopIcon)
        '/reference:System.Windows.Forms.dll', '/reference:System.Drawing.dll'
        ('/reference:' + $desktopCore), ('/reference:' + $desktopWinForms), $desktopSource
    )
    & $releaseCsc @desktopArguments
    if ($LASTEXITCODE -ne 0) { throw 'Desktop window compilation failed.' }
    $updateWorker = Join-Path $releasePayload 'CanvasUpdate.exe'
    $updateArguments = @(
        '/nologo', '/target:winexe', '/platform:x64', '/langversion:5', '/optimize+', '/warnaserror+', '/codepage:65001'
        ('/out:' + $updateWorker), ('/win32icon:' + $desktopIcon), '/reference:System.Windows.Forms.dll'
        (Join-Path $PSScriptRoot 'desktop/CanvasUpdate.cs')
    )
    & $releaseCsc @updateArguments
    if ($LASTEXITCODE -ne 0) { throw 'Update helper compilation failed.' }
    $thumbnailArguments = @(
        '/nologo', '/target:exe', '/platform:x64', '/langversion:5', '/optimize+', '/warnaserror+', '/codepage:65001'
        ('/out:' + (Join-Path $mobilePayload 'CanvasThumbnail.exe')), '/reference:System.Drawing.dll'
        (Join-Path $PSScriptRoot 'desktop/CanvasThumbnail.cs')
    )
    & $releaseCsc @thumbnailArguments
    if ($LASTEXITCODE -ne 0) { throw 'Mobile preview helper compilation failed.' }

    $launchHint = '请从开始菜单重新打开「无限画布」，并确认 ComfyUI 已启动'
    $page = $page.Replace('请双击 start.bat 启动，并保持「Canvas Server」窗口打开，再点生成', $launchHint)
    $page = $page.Replace('请双击 start.bat 启动并保持「Canvas Server」窗口打开，再点生成', $launchHint)
    $page = $page.Replace('画布服务未运行：' + $launchHint, $launchHint)
    $page = $page.Replace('失败：画布服务未启动', '失败：无法连接 ComfyUI')
    $page = $page.Replace('用 start.bat 打开画布', '从开始菜单打开「无限画布」')
    $page = $page.Replace('双击 start.bat 启动画布', '从开始菜单打开「无限画布」')
    $page = $page.Replace('双击 start.bat 启动', '从开始菜单打开「无限画布」')
    $page = $page.Replace('双击 start.bat 打开画布', '从开始菜单打开「无限画布」')
    $page = $page.Replace('packaging/windows/canvas.ico', 'canvas.ico')
    if ($page.Contains('start.bat') -or $page.Contains('「Canvas Server」窗口')) {
        throw 'An installation message still refers to the development launcher.'
    }
    [System.IO.File]::WriteAllText((Join-Path $releasePayload 'index.html'), $page, [System.Text.UTF8Encoding]::new($false))

    $releasePythonExe = Join-Path $releaseRuntime 'python.exe'
    # 自测会向 stderr 打印 HTTP 访问日志; PS5.1 在 ErrorActionPreference=Stop 下会把
    # native 命令的 stderr 转成终止错误。仅在自测这一条命令期间临时放宽 EAP,
    # 之后立即恢复, 并只用退出码判定结果。
    $selfTestEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $releasePythonExe -B (Join-Path $releasePayload 'canvas_packaged_launcher.py') --self-test 2>$null
        $selfTestCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $selfTestEap
    }
    if ($selfTestCode -ne 0) { throw 'Packaged runtime self-test failed.' }

    $runtimeFiles = Get-ChildItem -LiteralPath $releaseRuntime -File -Recurse
    $runtimeDirs = Get-ChildItem -LiteralPath $releaseRuntime -Directory -Recurse | Sort-Object { $_.FullName.Length } -Descending
    $runtimeHashes = $runtimeFiles | ForEach-Object {
        (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash + ' ' + $_.FullName.Substring($releaseRuntime.Length + 1)
    }
    [IO.File]::WriteAllLines((Join-Path $releaseStage 'runtime.sha256'), [string[]]$runtimeHashes)
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'legacy-files.txt') -Destination $releaseStage
    $uninstallLines = @(
        $runtimeFiles | ForEach-Object {
            'Delete "$INSTDIR\runtime\' + $_.FullName.Substring($releaseRuntime.Length + 1) + '"'
        }
        $runtimeDirs | ForEach-Object {
            'RMDir "$INSTDIR\runtime\' + $_.FullName.Substring($releaseRuntime.Length + 1) + '"'
        }
    )
    [System.IO.File]::WriteAllLines((Join-Path $releaseStage 'runtime-uninstall.nsh'), [string[]]$uninstallLines, [System.Text.UTF8Encoding]::new($true))
    & $releaseCompiler '/V3' ("/DCANVAS_VERSION=" + $releaseVersion) (Join-Path $releaseStage 'CanvasSetup.nsi')
    if ($LASTEXITCODE -ne 0) { throw 'NSIS compilation failed.' }
    $builtFile = Join-Path $releaseBuilt $releaseFile
    if ((Get-Item -LiteralPath $builtFile).Length -gt 128MB) {
        throw 'Installer exceeds the existing client download limit of 128 MiB.'
    }
    $signatureBytes = [System.IO.File]::ReadAllBytes($builtFile)
    if ($signatureBytes.Length -lt 2 -or $signatureBytes[0] -ne 77 -or $signatureBytes[1] -ne 90) {
        throw 'The compiled installer is not a Windows executable.'
    }
    if ((Get-Item -LiteralPath $builtFile).VersionInfo.FileVersion -ne $releaseVersion) {
        throw 'The installer file version does not match the canvas cover.'
    }

    New-Item -ItemType Directory -Path $releaseOutput -Force | Out-Null
    $destination = Join-Path $releaseOutput $versionedInstaller
    $previousInstaller = $null
    if (-not (Test-Path -LiteralPath $destination -PathType Leaf)) {
        $previousInstaller = Get-ChildItem -LiteralPath $releaseOutput -File | ForEach-Object {
            $match = [regex]::Match($_.Name, '^无限画布-桌面版-v(\d+\.\d+\.\d+)-Setup-Windows-x64\.exe$')
            if ($match.Success) {
                $version = [version]$match.Groups[1].Value
                if ($version -lt [version]$releaseVersion) {
                    [pscustomobject]@{ Version = $version; Path = $_.FullName }
                }
            }
        } | Sort-Object Version -Descending | Select-Object -First 1
    }
    Move-Item -LiteralPath $builtFile -Destination $destination -Force
    if ($previousInstaller) { Remove-Item -LiteralPath $previousInstaller.Path }
    $releaseSucceeded = $true
    Get-Item -LiteralPath $destination | Select-Object FullName, Length
    Get-FileHash -LiteralPath $destination -Algorithm SHA256
} finally {
    if (-not $releaseSucceeded) { Write-Host "Build files retained at $releaseStage" }
}
