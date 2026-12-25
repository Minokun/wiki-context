!macro _WCTX_STOP_RUNNING_PROCESSES
  ; Stop desktop shell first so its sidecar watchdog cannot respawn wctx.exe.
  Push $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wiki-context-desktop.exe"'
  Pop $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wiki-context.exe"'
  Pop $0
  ; Stop any remaining bundled engine processes (daemon or MCP stdio workers) holding DLLs.
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wctx.exe"'
  Pop $0
  Sleep 800
  ; Second sweep after processes unwind so locked DLL handles are released before file ops.
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /T /IM "wctx.exe"'
  Pop $0
  Sleep 300
  Pop $0
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro _WCTX_STOP_RUNNING_PROCESSES
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro _WCTX_STOP_RUNNING_PROCESSES
!macroend
