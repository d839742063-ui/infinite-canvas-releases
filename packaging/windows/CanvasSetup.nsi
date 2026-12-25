Unicode True
RequestExecutionLevel user
ManifestDPIAware true
ManifestSupportedOS all
!cd "${__FILEDIR__}"

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "WinVer.nsh"
!include "x64.nsh"

!ifndef CANVAS_OUTPUT
  !define CANVAS_OUTPUT "output\无限画布-桌面版-Setup-Windows-x64.exe"
!endif
!ifndef CANVAS_VERSION
  !error "Build with build.ps1 to use the version shown on the canvas cover."
!endif
!define CANVAS_UNINSTALL "Software\Microsoft\Windows\CurrentVersion\Uninstall\InfiniteCanvas"
!define CANVAS_MARKER ".infinite-canvas-install"
!define WEBVIEW2_CLIENT "Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
!define CANVAS_MENU "$SMPROGRAMS\无限画布"

Name "无限画布"
VIProductVersion "${CANVAS_VERSION}.0"
VIAddVersionKey /LANG=2052 "ProductName" "无限画布"
VIAddVersionKey /LANG=2052 "FileDescription" "无限画布 Windows 安装包"
VIAddVersionKey /LANG=2052 "FileVersion" "${CANVAS_VERSION}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "无限画布"
OutFile "${CANVAS_OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\InfiniteCanvas"
InstallDirRegKey HKCU "${CANVAS_UNINSTALL}" "InstallLocation"
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUninstDetails show

!define MUI_ABORTWARNING
!define MUI_ICON "payload\canvas.ico"
!define MUI_UNICON "payload\canvas.ico"
!define MUI_WELCOMEPAGE_TITLE "安装无限画布"
!define MUI_WELCOMEPAGE_TEXT "安装无限画布桌面版和运行所需组件。安装后从独立应用窗口使用画布。$\r$\n$\r$\nAI 生图和视频生成支持本地 ComfyUI 和火山方舟。"
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipUpdateWizardPage
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipUpdateWizardPage
!insertmacro MUI_PAGE_DIRECTORY
!define MUI_PAGE_CUSTOMFUNCTION_SHOW ShowUpdateProgressPage
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "启动无限画布"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchCanvas
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipUpdateWizardPage
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Var NoIcons
Var CanvasUpdateMode
Var ReuseRuntime

Function .onInit
  SetShellVarContext current
  ${IfNot} ${RunningX64}
  ${OrIfNot} ${AtLeastWin10}
    IfSilent +2
    MessageBox MB_OK|MB_ICONSTOP "无限画布需要 64 位 Windows 10 或更新版本。"
    SetErrorLevel 2
    Abort
  ${EndIf}
  StrCpy $NoIcons "0"
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} "$R0" "/NOICONS" $R1
  IfErrors +2
  StrCpy $NoIcons "1"
  ClearErrors
  StrCpy $CanvasUpdateMode "0"
  ${GetOptions} "$R0" "/CANVASUPDATE" $R1
  ${IfNot} ${Errors}
    IfFileExists "$INSTDIR\${CANVAS_MARKER}" canvas_update_ready
    MessageBox MB_OK|MB_ICONSTOP "无法确认要更新的无限画布安装。"
    SetErrorLevel 2
    Abort
    canvas_update_ready:
    StrCpy $CanvasUpdateMode "1"
    SetAutoClose true
  ${EndIf}
  ClearErrors
FunctionEnd

Function SkipUpdateWizardPage
  ${If} $CanvasUpdateMode == "1"
    Abort
  ${EndIf}
FunctionEnd

Function ShowUpdateProgressPage
  ${If} $CanvasUpdateMode == "1"
    SendMessage $HWNDPARENT ${WM_SETTEXT} 0 "STR:正在更新无限画布 ${CANVAS_VERSION}"
  ${EndIf}
FunctionEnd

Function LaunchCanvas
  SetOutPath "$INSTDIR"
  Exec '"$INSTDIR\InfiniteCanvas.exe"'
FunctionEnd

Function ReadWebView2Version
  SetRegView 32
  ReadRegStr $R1 HKLM "${WEBVIEW2_CLIENT}" "pv"
  ${If} $R1 == ""
  ${OrIf} $R1 == "0.0.0.0"
    ReadRegStr $R1 HKCU "${WEBVIEW2_CLIENT}" "pv"
  ${EndIf}
FunctionEnd

Function EnsureWebView2
  Call ReadWebView2Version
  ${If} $R1 != ""
  ${AndIf} $R1 != "0.0.0.0"
    Return
  ${EndIf}

  DetailPrint "正在安装 Microsoft WebView2 运行时..."
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "MicrosoftEdgeWebview2Setup.exe"
  ExecWait '"$PLUGINSDIR\MicrosoftEdgeWebview2Setup.exe" /silent /install' $R2
  Call ReadWebView2Version
  ${If} $R1 == ""
  ${OrIf} $R1 == "0.0.0.0"
    IfSilent +2
    MessageBox MB_OK|MB_ICONSTOP "未能安装 Microsoft WebView2 运行时。请连接网络后重新运行安装程序。"
    SetErrorLevel 3
    Abort
  ${EndIf}
FunctionEnd

Section "无限画布"
  SetShellVarContext current
  IfFileExists "$INSTDIR\${CANVAS_MARKER}" upgrade 0
  IfFileExists "$INSTDIR\index.html" occupied
  IfFileExists "$INSTDIR\server.py" occupied
  IfFileExists "$INSTDIR\canvas_packaged_launcher.py" occupied
  IfFileExists "$INSTDIR\harness\*.*" occupied
  IfFileExists "$INSTDIR\runtime\*.*" occupied
  IfFileExists "$INSTDIR\Uninstall.exe" occupied
  Goto install

  occupied:
    IfSilent +2
    MessageBox MB_OK|MB_ICONSTOP "所选目录已有同名文件。请选择一个新的安装目录。"
    SetErrorLevel 2
    Abort

  upgrade:
    IfFileExists "$INSTDIR\runtime\pythonw.exe" 0 install
    IfFileExists "$INSTDIR\canvas_packaged_launcher.py" 0 install
    ClearErrors
    ExecWait '"$INSTDIR\runtime\pythonw.exe" -B "$INSTDIR\canvas_packaged_launcher.py" --shutdown --quiet' $0
    IfErrors upgrade_busy
    StrCmp $0 "0" 0 upgrade_busy
    DetailPrint "等待画布后台组件退出..."
    InitPluginsDir
    SetOutPath "$PLUGINSDIR"
    File /oname=CanvasCloseCheck.exe "payload\CanvasUpdate.exe"
    ClearErrors
    File "runtime.sha256"
    File "legacy-files.txt"
    ExecWait '"$PLUGINSDIR\CanvasCloseCheck.exe" --check-upgrade "$INSTDIR" "$PLUGINSDIR\runtime.sha256"' $0
    IfErrors upgrade_busy
    StrCmp $0 "0" install
    StrCmp $0 "10" 0 upgrade_busy
    StrCpy $ReuseRuntime "1"
    Goto install

  upgrade_busy:
    IfSilent +2
    MessageBox MB_OK|MB_ICONSTOP "无限画布的后台组件仍在退出。请退出画布。若需更换 Python 运行库，请同时退出使用它的 MiaoBot 后重试。"
    SetErrorLevel 2
    Abort

  install:
    Call EnsureWebView2
    SetOutPath "$INSTDIR"
    File /r /x runtime "payload\*.*"
    StrCmp $ReuseRuntime "1" runtime_ready
    SetOutPath "$INSTDIR\runtime"
    File /r "payload\runtime\*.*"
    SetOutPath "$INSTDIR"
    runtime_ready:
    IfFileExists "$PLUGINSDIR\legacy-files.txt" 0 legacy_done
    ExecWait '"$PLUGINSDIR\CanvasCloseCheck.exe" --clean-legacy "$INSTDIR" "$PLUGINSDIR\legacy-files.txt"' $0
    legacy_done:
    Delete "$INSTDIR\canvas_network.py"
    Delete "$INSTDIR\mobile\desktop_account.py"
    Delete "$INSTDIR\mobile\account_directory.py"
    Delete "$INSTDIR\mobile\central_account.py"
    Delete "$INSTDIR\canvas_resume.py"
    Delete "$INSTDIR\InfiniteCanvasUpload\__init__.py"
    Delete "$INSTDIR\InfiniteCanvasUpload\README.txt"
    RMDir "$INSTDIR\InfiniteCanvasUpload"
    Delete "$INSTDIR\mobile\accounts.py"
    Delete "$INSTDIR\mobile\account_pages.py"
    ClearErrors
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    FileOpen $0 "$INSTDIR\${CANVAS_MARKER}" w
    FileWrite $0 "InfiniteCanvas Installer"
    FileClose $0
    WriteRegStr HKCU "${CANVAS_UNINSTALL}" "DisplayName" "无限画布"
    WriteRegStr HKCU "${CANVAS_UNINSTALL}" "DisplayVersion" "${CANVAS_VERSION}"
    WriteRegStr HKCU "${CANVAS_UNINSTALL}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${CANVAS_UNINSTALL}" "DisplayIcon" "$INSTDIR\canvas.ico"
    WriteRegStr HKCU "${CANVAS_UNINSTALL}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
    WriteRegStr HKCU "${CANVAS_UNINSTALL}" "QuietUninstallString" '$\"$INSTDIR\Uninstall.exe$\" /S'
    WriteRegDWORD HKCU "${CANVAS_UNINSTALL}" "NoModify" 1
    WriteRegDWORD HKCU "${CANVAS_UNINSTALL}" "NoRepair" 1

    ${If} $NoIcons == "0"
      WriteRegDWORD HKCU "${CANVAS_UNINSTALL}" "HasShortcuts" 1
      CreateDirectory "${CANVAS_MENU}"
      CreateShortCut "${CANVAS_MENU}\无限画布.lnk" "$INSTDIR\InfiniteCanvas.exe" "" "$INSTDIR\InfiniteCanvas.exe" 0
      CreateShortCut "${CANVAS_MENU}\停止画布服务.lnk" "$INSTDIR\runtime\pythonw.exe" '-B $\"$INSTDIR\canvas_packaged_launcher.py$\" --shutdown' "$INSTDIR\canvas.ico" 0
      CreateShortCut "${CANVAS_MENU}\安装与使用.lnk" "$INSTDIR\安装与使用.txt"
      CreateShortCut "$DESKTOP\无限画布.lnk" "$INSTDIR\InfiniteCanvas.exe" "" "$INSTDIR\InfiniteCanvas.exe" 0
      System::Call 'shell32::SHChangeNotify(i 0x00002000, i 0x00001005, w "$INSTDIR\InfiniteCanvas.exe", p 0)'
      System::Call 'shell32::SHChangeNotify(i 0x00002000, i 0x00001005, w "${CANVAS_MENU}\无限画布.lnk", p 0)'
      System::Call 'shell32::SHChangeNotify(i 0x00002000, i 0x00001005, w "$DESKTOP\无限画布.lnk", p 0)'
    ${EndIf}
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  IfFileExists "$INSTDIR\${CANVAS_MARKER}" 0 unknown_install
  IfFileExists "$INSTDIR\runtime\pythonw.exe" 0 remove
  IfFileExists "$INSTDIR\canvas_packaged_launcher.py" 0 remove
  ClearErrors
  ExecWait '"$INSTDIR\runtime\pythonw.exe" -B "$INSTDIR\canvas_packaged_launcher.py" --shutdown --quiet' $0
  IfErrors uninstall_busy
  StrCmp $0 "0" remove uninstall_busy

  unknown_install:
    IfSilent +2
    MessageBox MB_OK|MB_ICONSTOP "找不到无限画布的安装记录，卸载已终止。"
    SetErrorLevel 2
    Abort

  uninstall_busy:
    IfSilent +2
    MessageBox MB_OK|MB_ICONSTOP "暂时无法关闭正在运行的无限画布。请稍后重试。"
    SetErrorLevel 2
    Abort

  remove:
    SetOutPath "$TEMP"
    ReadRegStr $0 HKCU "${CANVAS_UNINSTALL}" "InstallLocation"
    ${If} $0 == $INSTDIR
      ReadRegDWORD $1 HKCU "${CANVAS_UNINSTALL}" "HasShortcuts"
      ${If} $1 == 1
        Delete "$DESKTOP\无限画布.lnk"
        Delete "${CANVAS_MENU}\无限画布.lnk"
        Delete "${CANVAS_MENU}\停止画布服务.lnk"
        Delete "${CANVAS_MENU}\安装与使用.lnk"
        RMDir "${CANVAS_MENU}"
      ${EndIf}
      DeleteRegKey HKCU "${CANVAS_UNINSTALL}"
    ${EndIf}

    Delete "$INSTDIR\InfiniteCanvas.exe"
    Delete "$INSTDIR\CanvasUpdate.exe"
    Delete "$INSTDIR\Microsoft.Web.WebView2.Core.dll"
    Delete "$INSTDIR\Microsoft.Web.WebView2.WinForms.dll"
    Delete "$INSTDIR\WebView2Loader.dll"
    Delete "$INSTDIR\WebView2-LICENSE.txt"
    Delete "$INSTDIR\WebView2-NOTICE.txt"
    Delete "$INSTDIR\index.html"
    Delete "$INSTDIR\server.py"
    Delete "$INSTDIR\canvas_network.py"
    Delete "$INSTDIR\canvas_transfer.py"
    Delete "$INSTDIR\canvas_harness.py"
    Delete "$INSTDIR\roughcut.mjs"
    Delete "$INSTDIR\vendor\mediabunny.min.mjs"
    Delete "$INSTDIR\vendor\mediabunny-LICENSE.txt"
    RMDir "$INSTDIR\vendor"
    Delete "$INSTDIR\canvas_resume.py"
    Delete "$INSTDIR\InfiniteCanvasUpload\__init__.py"
    Delete "$INSTDIR\InfiniteCanvasUpload\README.txt"
    RMDir "$INSTDIR\InfiniteCanvasUpload"
    Delete "$INSTDIR\canvas_packaged_launcher.py"
    Delete "$INSTDIR\mobile\server.py"
    Delete "$INSTDIR\mobile\CanvasThumbnail.exe"
    Delete "$INSTDIR\mobile\desktop_sharing.py"
    Delete "$INSTDIR\mobile\relay.py"
    Delete "$INSTDIR\mobile\pool.py"
    Delete "$INSTDIR\mobile\pool_comfy.py"
    Delete "$INSTDIR\mobile\canvas_mcp.py"
    Delete "$INSTDIR\mobile\pool_presets.json"
    Delete "$INSTDIR\mobile\relay-ca.crt"
    Delete "$INSTDIR\mobile\desktop_account.py"
    Delete "$INSTDIR\mobile\account_directory.py"
    Delete "$INSTDIR\mobile\account-directory.json"
    Delete "$INSTDIR\mobile\accounts.py"
    Delete "$INSTDIR\mobile\account_pages.py"
    Delete "$INSTDIR\mobile\client.js"
    Delete "$INSTDIR\mobile\mobile.css"
    Delete "$INSTDIR\mobile\manifest.webmanifest"
    Delete "$INSTDIR\mobile\icon-192.png"
    Delete "$INSTDIR\mobile\icon-512.png"
    RMDir "$INSTDIR\mobile"
    Delete "$INSTDIR\canvas.ico"
    Delete "$INSTDIR\安装与使用.txt"
    Delete "$INSTDIR\${CANVAS_MARKER}"
    Delete "$INSTDIR\Uninstall.exe"
    Delete "$INSTDIR\__pycache__\server.cpython-*.pyc"
    RMDir "$INSTDIR\__pycache__"
    !include "runtime-uninstall.nsh"
    RMDir "$INSTDIR\runtime"
    RMDir "$INSTDIR"
SectionEnd
