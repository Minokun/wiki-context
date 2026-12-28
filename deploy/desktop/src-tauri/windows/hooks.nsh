; WikiContext Windows NSIS upgrade-gate and lock-release lifecycle hooks.
; Pure ASCII only; zero top-level Functions (safe in both Install and Uninstall sections).

!macro _WCTX_ARM_UPGRADE_GATE PHASE
  Push $0
  Push $1
  CreateDirectory "$LOCALAPPDATA\Programs\WikiContext\bin"
  System::Call 'kernel32::GetCurrentProcessId() i .r0'
  ClearErrors
  FileOpen $1 "$LOCALAPPDATA\Programs\WikiContext\bin\.upgrading" w
  ${IfNot} ${Errors}
    FileWrite $1 "PHASE=${PHASE}$\r$\n"
    FileWrite $1 "PID=$0$\r$\n"
    FileClose $1
  ${EndIf}
  Pop $1
  Pop $0
!macroend

!macro _WCTX_CLEAR_UPGRADE_GATE
  Delete "$LOCALAPPDATA\Programs\WikiContext\bin\.upgrading"
!macroend

!macro _WCTX_ENSURE_GATE_SHIM
  Push $0
  Push $1
  Push $2
  StrCpy $1 ""
  StrCpy $2 ""
  ${If} ${FileExists} "$LOCALAPPDATA\Programs\WikiContext\bin\wctx.cmd"
    ClearErrors
    FileOpen $0 "$LOCALAPPDATA\Programs\WikiContext\bin\wctx.cmd" r
    ${IfNot} ${Errors}
      FileRead $0 $1
      FileRead $0 $1
      FileRead $0 $2
      FileRead $0 $2
      FileClose $0
    ${EndIf}
  ${EndIf}
  ${If} $1 != "rem wctx-shim-v2$\r$\n"
  ${OrIf} $2 != "$\"$INSTDIR\resources\engine\wctx.exe$\" %*$\r$\n"
    CreateDirectory "$LOCALAPPDATA\Programs\WikiContext\bin"
    ClearErrors
    FileOpen $0 "$LOCALAPPDATA\Programs\WikiContext\bin\wctx.cmd" w
    ${IfNot} ${Errors}
      ; Keep exact line-for-line parity with sidecar.rs::render_windows_shim.
      FileWrite $0 `@echo off$\r$\n`
      FileWrite $0 `rem wctx-shim-v2$\r$\n`
      FileWrite $0 `if exist "%~dp0.upgrading" call :wctx_wait_upgrade$\r$\n`
      FileWrite $0 `"$INSTDIR\resources\engine\wctx.exe" %*$\r$\n`
      FileWrite $0 `exit /b %ERRORLEVEL%$\r$\n`
      FileWrite $0 `$\r$\n`
      FileWrite $0 `:wctx_wait_upgrade$\r$\n`
      FileWrite $0 `setlocal EnableExtensions EnableDelayedExpansion$\r$\n`
      FileWrite $0 `set "WCTX_GATE=%~dp0.upgrading"$\r$\n`
      FileWrite $0 `set /a WCTX_WAIT=0$\r$\n`
      FileWrite $0 `set /a WCTX_STALE=0$\r$\n`
      FileWrite $0 `:wctx_wait_loop$\r$\n`
      FileWrite $0 `if not exist "!WCTX_GATE!" goto :wctx_wait_done$\r$\n`
      FileWrite $0 `set /a WCTX_WAIT+=1$\r$\n`
      FileWrite $0 `if !WCTX_WAIT! GTR 90 goto :wctx_wait_done$\r$\n`
      FileWrite $0 `set "WCTX_PHASE="$\r$\n`
      FileWrite $0 `set "WCTX_PID="$\r$\n`
      FileWrite $0 `($\r$\n`
      FileWrite $0 `  for /f "usebackq tokens=1,* delims==" %%A in ("!WCTX_GATE!") do ($\r$\n`
      FileWrite $0 `    if /i "%%A"=="PHASE" set "WCTX_PHASE=%%B"$\r$\n`
      FileWrite $0 `    if /i "%%A"=="PID" set "WCTX_PID=%%B"$\r$\n`
      FileWrite $0 `  )$\r$\n`
      FileWrite $0 `) 2>nul$\r$\n`
      FileWrite $0 `if not exist "!WCTX_GATE!" goto :wctx_wait_done$\r$\n`
      FileWrite $0 `if /i "!WCTX_PHASE!"=="launching" ($\r$\n`
      FileWrite $0 `  if !WCTX_WAIT! GEQ 20 ($\r$\n`
      FileWrite $0 `    del /f /q "!WCTX_GATE!" <nul >nul 2>&1$\r$\n`
      FileWrite $0 `    goto :wctx_wait_done$\r$\n`
      FileWrite $0 `  )$\r$\n`
      FileWrite $0 `) else if defined WCTX_PID ($\r$\n`
      FileWrite $0 `  if exist "%SystemRoot%\System32\tasklist.exe" ($\r$\n`
      FileWrite $0 `    set /a WCTX_MOD=WCTX_WAIT %% 3$\r$\n`
      FileWrite $0 `    if !WCTX_STALE! GEQ 1 set /a WCTX_MOD=1$\r$\n`
      FileWrite $0 `    if !WCTX_MOD! EQU 1 ($\r$\n`
      FileWrite $0 `      set "WCTX_ALIVE="$\r$\n`
      FileWrite $0 `      for /f "tokens=2 delims=," %%P in ('"%SystemRoot%\System32\tasklist.exe" /FI "PID eq !WCTX_PID!" /NH /FO CSV ^<nul 2^>nul') do ($\r$\n`
      FileWrite $0 `        if "%%~P"=="!WCTX_PID!" set "WCTX_ALIVE=1"$\r$\n`
      FileWrite $0 `      )$\r$\n`
      FileWrite $0 `      if not defined WCTX_ALIVE ($\r$\n`
      FileWrite $0 `        set /a WCTX_STALE+=1$\r$\n`
      FileWrite $0 `        if !WCTX_STALE! GEQ 2 ($\r$\n`
      FileWrite $0 `          del /f /q "!WCTX_GATE!" <nul >nul 2>&1$\r$\n`
      FileWrite $0 `          goto :wctx_wait_done$\r$\n`
      FileWrite $0 `        )$\r$\n`
      FileWrite $0 `      ) else ($\r$\n`
      FileWrite $0 `        set /a WCTX_STALE=0$\r$\n`
      FileWrite $0 `      )$\r$\n`
      FileWrite $0 `    )$\r$\n`
      FileWrite $0 `  )$\r$\n`
      FileWrite $0 `)$\r$\n`
      FileWrite $0 `"%SystemRoot%\System32\PING.EXE" -n 2 127.0.0.1 <nul >nul 2>&1$\r$\n`
      FileWrite $0 `goto :wctx_wait_loop$\r$\n`
      FileWrite $0 `:wctx_wait_done$\r$\n`
      FileWrite $0 `endlocal$\r$\n`
      FileWrite $0 `exit /b 0$\r$\n`
      FileClose $0
    ${EndIf}
  ${EndIf}
  Pop $2
  Pop $1
  Pop $0
!macroend

!macro _WCTX_QUARANTINE_LOCKED_GLOB DIR PATTERN
  ; Expects caller to maintain $R8 (counter) and $R9 (process id).
  Push $R0
  Push $R1
  Push $R2
  ClearErrors
  FindFirst $R0 $R1 "${DIR}\${PATTERN}"
  ${DoWhile} $R1 != ""
    ${If} $R1 != "."
    ${AndIf} $R1 != ".."
      ${IfNot} ${FileExists} "${DIR}\$R1\*.*"
        SetFileAttributes "${DIR}\$R1" NORMAL
        ClearErrors
        FileOpen $R2 "${DIR}\$R1" a
        ${If} ${Errors}
          IntOp $R8 $R8 + 1
          CreateDirectory "$INSTDIR\.upgrade-quarantine"
          ClearErrors
          Rename "${DIR}\$R1" "$INSTDIR\.upgrade-quarantine\$R1.$R9.$R8.old"
          Delete /REBOOTOK "$INSTDIR\.upgrade-quarantine\$R1.$R9.$R8.old"
        ${Else}
          FileClose $R2
        ${EndIf}
      ${EndIf}
    ${EndIf}
    ClearErrors
    FindNext $R0 $R1
  ${Loop}
  ${If} $R0 != ""
    FindClose $R0
  ${EndIf}
  Pop $R2
  Pop $R1
  Pop $R0
!macroend

!macro _WCTX_STOP_AND_RELEASE_LOCKS
  Push $0
  Push $R3
  Push $R4
  Push $R5
  Push $R6
  Push $R7
  Push $R8
  Push $R9

  System::Call 'kernel32::GetCurrentProcessId() i .r0'
  StrCpy $R9 $0
  StrCpy $R8 0

  ; Stop desktop shell first so its sidecar watchdog cannot respawn wctx.exe.
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wiki-context-desktop.exe"'
  Pop $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wiki-context.exe"'
  Pop $0

  ; Pre-quarantine wctx.exe before killing so direct callers cannot respawn it mid-unpack.
  ${If} ${FileExists} "$INSTDIR\resources\engine\wctx.exe"
    CreateDirectory "$INSTDIR\.upgrade-quarantine"
    SetFileAttributes "$INSTDIR\resources\engine\wctx.exe" NORMAL
    ClearErrors
    Rename "$INSTDIR\resources\engine\wctx.exe" "$INSTDIR\.upgrade-quarantine\wctx.exe.$R9.old"
    Delete /REBOOTOK "$INSTDIR\.upgrade-quarantine\wctx.exe.$R9.old"
  ${EndIf}

  ; Verified retry loop until no wctx.exe runs and VCRUNTIME140.dll is writable.
  StrCpy $R3 0
  ${DoWhile} $R3 < 10
    IntOp $R3 $R3 + 1
    nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wctx.exe"'
    Pop $0
    Sleep 350
    nsExec::ExecToStack '"$SYSDIR\cmd.exe" /c ""$SYSDIR\tasklist.exe" /FI "IMAGENAME eq wctx.exe" /NH | "$SYSDIR\findstr.exe" /I "wctx.exe""'
    Pop $R4
    Pop $R5
    StrCpy $R6 0
    ${If} ${FileExists} "$INSTDIR\resources\engine\_internal\VCRUNTIME140.dll"
      SetFileAttributes "$INSTDIR\resources\engine\_internal\VCRUNTIME140.dll" NORMAL
      ClearErrors
      FileOpen $0 "$INSTDIR\resources\engine\_internal\VCRUNTIME140.dll" a
      ${If} ${Errors}
        StrCpy $R6 1
      ${Else}
        FileClose $0
      ${EndIf}
    ${EndIf}
    ${If} $R4 != "0"
    ${AndIf} $R6 = 0
      ${Break}
    ${EndIf}
    Sleep 350
  ${Loop}

  ; Quarantine sweep fallback for any stubborn locked executables or native modules.
  !insertmacro _WCTX_QUARANTINE_LOCKED_GLOB "$INSTDIR\resources\engine" "*.exe"
  !insertmacro _WCTX_QUARANTINE_LOCKED_GLOB "$INSTDIR\resources\engine\_internal" "*.dll"
  !insertmacro _WCTX_QUARANTINE_LOCKED_GLOB "$INSTDIR\resources\engine\_internal" "*.pyd"
  ClearErrors
  FindFirst $R6 $R7 "$INSTDIR\resources\engine\_internal\*"
  ${DoWhile} $R7 != ""
    ${If} $R7 != "."
    ${AndIf} $R7 != ".."
      ${If} ${FileExists} "$INSTDIR\resources\engine\_internal\$R7\*.*"
        !insertmacro _WCTX_QUARANTINE_LOCKED_GLOB "$INSTDIR\resources\engine\_internal\$R7" "*.dll"
        !insertmacro _WCTX_QUARANTINE_LOCKED_GLOB "$INSTDIR\resources\engine\_internal\$R7" "*.pyd"
      ${EndIf}
    ${EndIf}
    ClearErrors
    FindNext $R6 $R7
  ${Loop}
  ${If} $R6 != ""
    FindClose $R6
  ${EndIf}

  Pop $R9
  Pop $R8
  Pop $R7
  Pop $R6
  Pop $R5
  Pop $R4
  Pop $R3
  Pop $0
!macroend

!macro _WCTX_CLEANUP_QUARANTINE
  Push $R0
  Push $R1
  ${If} ${FileExists} "$INSTDIR\.upgrade-quarantine\*.*"
    ClearErrors
    FindFirst $R0 $R1 "$INSTDIR\.upgrade-quarantine\*"
    ${DoWhile} $R1 != ""
      ${If} $R1 != "."
      ${AndIf} $R1 != ".."
        Delete "$INSTDIR\.upgrade-quarantine\$R1"
      ${EndIf}
      ClearErrors
      FindNext $R0 $R1
    ${Loop}
    ${If} $R0 != ""
      FindClose $R0
    ${EndIf}
    RMDir "$INSTDIR\.upgrade-quarantine"
  ${EndIf}
  Pop $R1
  Pop $R0
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro _WCTX_ARM_UPGRADE_GATE "installing"
  !insertmacro _WCTX_ENSURE_GATE_SHIM
  !insertmacro _WCTX_STOP_AND_RELEASE_LOCKS
!macroend

!macro NSIS_HOOK_POSTINSTALL
  !insertmacro _WCTX_ENSURE_GATE_SHIM
  !insertmacro _WCTX_CLEANUP_QUARANTINE
  !insertmacro _WCTX_CLEAR_UPGRADE_GATE
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro _WCTX_ARM_UPGRADE_GATE "uninstalling"
  ${If} ${FileExists} "$LOCALAPPDATA\Programs\WikiContext\bin\wctx.cmd"
    !insertmacro _WCTX_ENSURE_GATE_SHIM
  ${EndIf}
  !insertmacro _WCTX_STOP_AND_RELEASE_LOCKS
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  !insertmacro _WCTX_CLEANUP_QUARANTINE
  ${If} $UpdateMode = 1
    !insertmacro _WCTX_ARM_UPGRADE_GATE "launching"
  ${Else}
    !insertmacro _WCTX_CLEAR_UPGRADE_GATE
  ${EndIf}
!macroend
