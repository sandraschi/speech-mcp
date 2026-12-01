; Fleet Tauri: kill UI + backend before install/uninstall (backend locks resources/*.exe).
; AI-client registration via the vendored mcp-clients.nsh include below
; (canonical: mcp-central-docs/scripts/nsis/mcp-clients.nsh, vendored by native/build.ps1).
!define MCP_REG_NAME "speech-mcp"
!define MCP_REG_EXE "speech-mcp-backend.exe"
!include "${__FILEDIR__}\mcp-clients.nsh"
!macro KillFleetSidecars
  DetailPrint "Stopping fleet processes..."
  ExecWait 'taskkill /F /IM speech-mcp-backend.exe /T' $0
  ExecWait 'taskkill /F /IM speech-mcp-native.exe /T' $0
  !if "${INSTALLMODE}" == "currentUser"
    nsis_tauri_utils::KillProcessCurrentUser "speech-mcp-backend.exe"
    Pop $0
    nsis_tauri_utils::KillProcessCurrentUser "speech-mcp-native.exe"
    Pop $0
  !else
    nsis_tauri_utils::KillProcess "speech-mcp-backend.exe"
    Pop $0
    nsis_tauri_utils::KillProcess "speech-mcp-native.exe"
    Pop $0
  !endif
  Sleep 2000
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro KillFleetSidecars
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro KillFleetSidecars
  !insertmacro McpClientsUnregister
!macroend

!macro NSIS_HOOK_POSTINSTALL
  !insertmacro McpClientsRegister
!macroend
