; ============================================================
; Buddy-atlas 安装包脚本（NSIS 3.11 / Unicode）
;
; 设计要点
;   1. 默认按“当前用户”安装到 %LOCALAPPDATA%\Programs\Buddy-atlas，不需要管理员权限；
;      需要全机安装时用 /DPERMACHINE 另编一份（Program Files + UAC）。
;   2. 二次安装自动扫描：HKCU 卸载项 → HKLM 卸载项（64/32 位视图）→ 默认安装目录。
;      命中“当前用户”安装则把原目录预填到目录页（仍可改成别的路径）；换目录安装时
;      清掉旧目录里的程序文件，避免两份并存、旧卸载器误删新装。命中“系统级”安装只提示不覆盖。
;   3. 完成页“在桌面上创建快捷方式”默认勾选；静默安装（/S）等价于勾选，可用 /NOICONS 关闭。
;   4. 卸载只删程序文件、快捷方式与注册表项，不碰 %USERPROFILE%\.workbuddy。
;
; 由 installer/build_installer.py 调用，勿手工改路径常量。
; ============================================================

Unicode true

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "WordFunc.nsh"

; ---------- 可被命令行覆盖的常量 ----------
!ifndef APP_NAME
  !define APP_NAME "Buddy-atlas"
!endif
!ifndef APP_EXE
  !define APP_EXE "Buddy-atlas.exe"
!endif
!ifndef APP_PUBLISHER
  !define APP_PUBLISHER "Buddy-atlas"
!endif
!ifndef APP_URL
  !define APP_URL "https://github.com/kelisidina725/Buddy-atlas"
!endif
!ifndef APP_VERSION
  !define APP_VERSION "0.0.0"
!endif
!ifndef APP_VERSION4
  !define APP_VERSION4 "0.0.0.0"
!endif
!ifndef PAYLOAD_EXE
  !define PAYLOAD_EXE "..\release\Buddy-atlas.exe"
!endif
!ifndef OUTFILE
  !define OUTFILE "..\release\Buddy-atlas-Setup-${APP_VERSION}.exe"
!endif

!define APP_ICON "..\wbsync\assets\appicon.ico"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP_NAME}"

; ---------- 安装范围 ----------
!ifdef PERMACHINE
  !define REG_ROOT HKLM
  !define DEFAULT_INSTDIR "$PROGRAMFILES64\${APP_NAME}"
  RequestExecutionLevel admin
!else
  !define REG_ROOT HKCU
  !define DEFAULT_INSTDIR "$LOCALAPPDATA\Programs\${APP_NAME}"
  RequestExecutionLevel user
!endif

Name "${APP_NAME} ${APP_VERSION}"
OutFile "${OUTFILE}"
InstallDir "${DEFAULT_INSTDIR}"
BrandingText "${APP_NAME} ${APP_VERSION}"
ShowInstDetails show
ShowUninstDetails show
SetCompressor /SOLID lzma
SetCompressorDictSize 32
XPStyle on

VIProductVersion "${APP_VERSION4}"
VIAddVersionKey /LANG=2052 "ProductName" "${APP_NAME}"
VIAddVersionKey /LANG=2052 "FileDescription" "${APP_NAME} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${APP_VERSION}"
VIAddVersionKey /LANG=2052 "CompanyName" "${APP_PUBLISHER}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "MIT License"

; ---------- 全局状态 ----------
Var /GLOBAL IsUpgrade          ; 1 = 命中当前用户已有安装
Var /GLOBAL ExplicitDir        ; 1 = 命令行显式指定了 /D=安装目录
Var /GLOBAL OrigDir            ; 升级场景下原有安装目录（用于判断用户是否换了路径）
Var /GLOBAL UserDir            ; 进入 .onInit 时的 $INSTDIR（默认目录或 /D 值）
Var /GLOBAL DetectedScope      ; "" / "user" / "machine"
Var /GLOBAL DetectedPath
Var /GLOBAL DetectedVersion
Var /GLOBAL WantDesktopIcon    ; 1 = 需要创建桌面快捷方式
Var /GLOBAL DialogText

; ---------- 界面 ----------
!define MUI_ICON "${APP_ICON}"
!define MUI_UNICON "${APP_ICON}"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "欢迎安装 ${APP_NAME} ${APP_VERSION}"
!define MUI_WELCOMEPAGE_TEXT "${APP_NAME} 用于在多个 WorkBuddy 账号之间同步会话与配置。$\r$\n$\r$\n本向导会把程序安装到当前用户目录，无需管理员权限；已有安装会被自动识别并就地升级。$\r$\n$\r$\n点击「下一步」继续。"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
!define MUI_DIRECTORYPAGE_TEXT_TOP "${APP_NAME} 默认装在当前用户目录，不需要管理员权限。已有安装时这里预填原位置，想换地方直接改下面的路径（请选当前用户可写的目录，比如 D 盘下自建的文件夹）。"
!insertmacro MUI_PAGE_DIRECTORY
!define MUI_PAGE_CUSTOMFUNCTION_PRE InstFilesPagePre
!insertmacro MUI_PAGE_INSTFILES

!define MUI_FINISHPAGE_TITLE "安装完成"
!define MUI_FINISHPAGE_TEXT "${APP_NAME} ${APP_VERSION} 已安装到：$\r$\n$INSTDIR$\r$\n$\r$\n用户配置与会话数据保持不变。"
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "立即运行 ${APP_NAME}"
!define MUI_FINISHPAGE_SHOWREADME ""
!define MUI_FINISHPAGE_SHOWREADME_TEXT "在桌面上创建快捷方式"
!define MUI_FINISHPAGE_SHOWREADME_FUNCTION CreateDesktopShortcut
!define MUI_FINISHPAGE_NOREBOOTSUPPORT
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

!insertmacro MUI_LANGUAGE "SimpChinese"

; ============================================================
; 安装前：扫描已有安装
; ============================================================
Function DetectPrevious
  ; 1) 当前用户卸载项（本安装包写的位置）
  ReadRegStr $DetectedPath HKCU "${UNINST_KEY}" "InstallLocation"
  ReadRegStr $DetectedVersion HKCU "${UNINST_KEY}" "DisplayVersion"
  ${If} $DetectedPath != ""
  ${AndIf} ${FileExists} "$DetectedPath\${APP_EXE}"
    StrCpy $DetectedScope "user"
    Return
  ${EndIf}

  ; 2) 系统级卸载项：64 位视图
  StrCpy $DetectedPath ""
  StrCpy $DetectedVersion ""
  SetRegView 64
  ReadRegStr $DetectedPath HKLM "${UNINST_KEY}" "InstallLocation"
  ReadRegStr $DetectedVersion HKLM "${UNINST_KEY}" "DisplayVersion"
  SetRegView 32
  ${If} $DetectedPath == ""
    ReadRegStr $DetectedPath HKLM "${UNINST_KEY}" "InstallLocation"
    ReadRegStr $DetectedVersion HKLM "${UNINST_KEY}" "DisplayVersion"
  ${EndIf}
  SetRegView lastused
  ${If} $DetectedPath != ""
  ${AndIf} ${FileExists} "$DetectedPath\${APP_EXE}"
    StrCpy $DetectedScope "machine"
    Return
  ${EndIf}

  ; 3) 注册表缺失但默认目录里已有程序（旧版手工解压 / 清理过注册表）
  StrCpy $DetectedPath ""
  StrCpy $DetectedVersion ""
  ${If} ${FileExists} "${DEFAULT_INSTDIR}\${APP_EXE}"
    StrCpy $DetectedPath "${DEFAULT_INSTDIR}"
    StrCpy $DetectedVersion "未知版本"
    StrCpy $DetectedScope "user"
  ${EndIf}
FunctionEnd

; 安装开始前关掉占用中的副本。放在这里而不是 .onInit：目录页可能改了 $INSTDIR，
; 只有到了安装页才拿得到最终路径；升级换目录时旧目录里的那份也要一并关闭。
; 此外还要全局清理：便携版 exe 可能在任意目录运行，它持有单实例互斥量却跑着旧字节，
; 不关掉会让新版启动即被挡（甚至 zlib 解压失败）。taskkill /IM 按镜像名精确匹配，
; 不影响其它程序；单实例设计本来就只允许一份，关闭旧副本符合预期。
Function InstFilesPagePre
  ; 1) 全局清理所有同名进程（安装目录外的便携版副本也算）
  nsExec::Exec 'taskkill /F /IM "${APP_EXE}"'
  Pop $0
  Sleep 1200
  ; 2) 目录占用兜底：个别情况下 taskkill 未被授权，再用独占打开确认目标目录副本已释放
  StrCpy $R0 "$INSTDIR"
  Call CloseRunningAt
  ${If} $IsUpgrade == "1"
  ${AndIf} $OrigDir != ""
  ${AndIf} $OrigDir != $INSTDIR
    StrCpy $R0 "$OrigDir"
    Call CloseRunningAt
  ${EndIf}
FunctionEnd

; 入参：$R0 = 要检查的目录。目录里没有主程序就直接返回。
Function CloseRunningAt
  ${IfNot} ${FileExists} "$R0\${APP_EXE}"
    Return
  ${EndIf}
  ClearErrors
  FileOpen $0 "$R0\${APP_EXE}" a
  ${If} ${Errors}
    ${IfNot} ${Silent}
      MessageBox MB_YESNO|MB_ICONEXCLAMATION "${APP_NAME} 正在运行（$R0），安装前需要先关闭它。$\r$\n$\r$\n是否立即关闭并继续安装？" IDYES +2
      Abort
    ${EndIf}
    nsExec::Exec 'taskkill /F /IM "${APP_EXE}"'
    Pop $0
    Sleep 1200
  ${Else}
    FileClose $0
  ${EndIf}
FunctionEnd

Function .onInit
  StrCpy $IsUpgrade "0"
  StrCpy $ExplicitDir "0"
  StrCpy $DetectedScope ""
  StrCpy $DetectedPath ""
  StrCpy $DetectedVersion ""
  StrCpy $WantDesktopIcon "0"
  StrCpy $OrigDir ""
  StrCpy $UserDir "$INSTDIR"

  ; 命令行显式指定了 /D=... 时按全新安装处理，不去覆盖用户的目录选择
  ${If} $UserDir != "${DEFAULT_INSTDIR}"
    StrCpy $ExplicitDir "1"
  ${EndIf}

  ; 静默安装默认创建桌面快捷方式，/NOICONS 可关闭
  ${If} ${Silent}
    StrCpy $WantDesktopIcon "1"
    ClearErrors
    ${GetParameters} $R0
    ${GetOptions} $R0 "/NOICONS" $R1
    ${IfNot} ${Errors}
      StrCpy $WantDesktopIcon "0"
    ${EndIf}
  ${EndIf}

  Call DetectPrevious

  !ifdef DEBUGDETECT
    FileOpen $9 "$TEMP\buddy-atlas-detect.log" a
    FileWrite $9 "explicit=[$ExplicitDir] scope=[$DetectedScope] path=[$DetectedPath] ver=[$DetectedVersion] installdir=[$INSTDIR]$\r$\n"
    FileClose $9
  !endif

  ${If} $ExplicitDir == "0"
    ${If} $DetectedScope == "user"
      StrCpy $IsUpgrade "1"
      StrCpy $INSTDIR $DetectedPath
      StrCpy $OrigDir $DetectedPath
      ${IfNot} ${Silent}
        ${VersionCompare} "$DetectedVersion" "${APP_VERSION}" $R0
        ${If} $R0 == "0"
          StrCpy $DialogText "检测到本机已安装 ${APP_NAME} $DetectedVersion。$\r$\n$\r$\n本次为同版本覆盖安装（修复），下一页预填的安装位置是：$\r$\n$DetectedPath$\r$\n$\r$\n想换地方可以在下一页改路径。用户配置与会话数据不受影响，是否继续？"
        ${ElseIf} $R0 == "1"
          StrCpy $DialogText "检测到本机已安装更高版本 ${APP_NAME} $DetectedVersion。$\r$\n$\r$\n继续将以 ${APP_VERSION} 覆盖该安装，下一页预填的安装位置是：$\r$\n$DetectedPath$\r$\n$\r$\n想换地方可以在下一页改路径。是否继续？"
        ${Else}
          StrCpy $DialogText "检测到本机已安装旧版本 ${APP_NAME} $DetectedVersion。$\r$\n$\r$\n本次将升级到 ${APP_VERSION}，下一页预填的安装位置是：$\r$\n$DetectedPath$\r$\n$\r$\n想换地方可以在下一页改路径，旧位置里的程序文件会被清掉。用户配置与会话数据将保留，是否继续？"
        ${EndIf}
        MessageBox MB_YESNO|MB_ICONQUESTION "$DialogText" IDYES +2
        Abort
      ${EndIf}
    ${ElseIf} $DetectedScope == "machine"
      ${IfNot} ${Silent}
        MessageBox MB_OK|MB_ICONINFORMATION "检测到系统级安装的 ${APP_NAME} $DetectedVersion：$\r$\n$DetectedPath$\r$\n$\r$\n本安装包为当前用户安装（免管理员），不会覆盖该副本。$\r$\n如需移除旧版本，请在「设置 → 应用」中卸载。"
      ${EndIf}
    ${Else}
      ; 注册表残留（键在、目录已不存在）：本次落到默认目录，并提示一句
      ReadRegStr $0 HKCU "${UNINST_KEY}" "InstallLocation"
      ${If} $0 != ""
      ${AndIfNot} ${FileExists} "$0\${APP_EXE}"
        ${IfNot} ${Silent}
          MessageBox MB_OK|MB_ICONINFORMATION "检测到上次安装的残留记录，但目录已不存在：$\r$\n$0$\r$\n$\r$\n本次将安装到默认位置：$\r$\n${DEFAULT_INSTDIR}"
        ${EndIf}
      ${EndIf}
    ${EndIf}
  ${EndIf}
  ; 占用检查放在 InstFilesPagePre —— 目录页之后才拿得到最终 $INSTDIR
FunctionEnd

Function CreateDesktopShortcut
  CreateShortCut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
FunctionEnd

; ============================================================
; 安装
; ============================================================
Section "Buddy-atlas 程序" SecMain
  SectionIn RO

  SetOutPath "$INSTDIR"
  SetOverwrite on
  File "${PAYLOAD_EXE}"
  WriteUninstaller "$INSTDIR\uninstall.exe"

  ; 升级时换了目录：把旧位置的主程序与旧卸载器删掉，避免两份并存。
  ; 旧卸载器的 $INSTDIR 是编译期默认目录，留着会被误点、删错地方；目录非空则保留不删。
  ${If} $IsUpgrade == "1"
  ${AndIf} $OrigDir != ""
  ${AndIf} $OrigDir != $INSTDIR
    DetailPrint "安装位置已更改，清理旧目录：$OrigDir"
    Delete "$OrigDir\${APP_EXE}"
    Delete "$OrigDir\uninstall.exe"
    RMDir "$OrigDir"
  ${EndIf}

  ; 开始菜单：只放主程序一个快捷方式。
  ; 卸载入口由「设置 → 应用」（注册表卸载项）提供，不再单独建「卸载」快捷方式；
  ; 下面那行 Delete 是给老版本升级用的 —— 早期版本建过的 lnk 得顺手清掉，
  ; 否则不创建不生效，用户升级后仍会在开始菜单里看到它。
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortCut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  Delete "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk"

  ; 桌面快捷方式：静默安装时在此创建，图形界面由完成页勾选框创建
  ${If} $WantDesktopIcon == "1"
    Call CreateDesktopShortcut
  ${EndIf}

  ; 卸载项（控制面板 / 设置→应用 可见）
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0

  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE}"
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "URLInfoAbout" "${APP_URL}"
  WriteRegStr ${REG_ROOT} "${UNINST_KEY}" "HelpLink" "${APP_URL}/issues"
  WriteRegDWORD ${REG_ROOT} "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD ${REG_ROOT} "${UNINST_KEY}" "NoRepair" 1
  WriteRegDWORD ${REG_ROOT} "${UNINST_KEY}" "EstimatedSize" "$0"
SectionEnd

; ============================================================
; 卸载
; ============================================================
Function un.onInit
  ; 卸载器内嵌的 $INSTDIR 是编译期默认目录；装到别处时必须以注册表登记的位置为准，
  ; 否则会去删默认目录、删不掉自己。
  ReadRegStr $0 ${REG_ROOT} "${UNINST_KEY}" "InstallLocation"
  ${If} $0 != ""
    StrCpy $INSTDIR $0
  ${EndIf}

  ${IfNot} ${Silent}
    MessageBox MB_YESNO|MB_ICONQUESTION "确定卸载 ${APP_NAME}？$\r$\n$\r$\n安装位置：$INSTDIR$\r$\n$\r$\n仅删除程序文件、快捷方式与注册表项；$\r$\n用户配置与会话数据（%USERPROFILE%\.workbuddy）不会删除。" IDYES +2
    Abort
  ${EndIf}
FunctionEnd

Section "Uninstall"
  ${If} ${FileExists} "$INSTDIR\${APP_EXE}"
    ClearErrors
    FileOpen $0 "$INSTDIR\${APP_EXE}" a
    ${If} ${Errors}
      nsExec::Exec 'taskkill /F /IM "${APP_EXE}"'
      Pop $0
      Sleep 1200
    ${Else}
      FileClose $0
    ${EndIf}
  ${EndIf}

  Delete "$INSTDIR\${APP_EXE}"
  Delete "$INSTDIR\uninstall.exe"

  Delete "$DESKTOP\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  ; 新版本已不再创建「卸载」快捷方式，这行只用于清掉老安装留下的那个 lnk
  Delete "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"
  RMDir "$INSTDIR"

  DeleteRegKey ${REG_ROOT} "${UNINST_KEY}"
  DeleteRegKey HKCU "${UNINST_KEY}"
SectionEnd
