' What the desktop shortcut actually points at (via wscript.exe): runs start_scheduler.ps1
' with window style 0 (fully hidden), so the instructor never sees a console or PowerShell
' window -- only the browser that opens once the server is ready.
Dim shell, scriptDir, psPath, cmd
Set shell = CreateObject("WScript.Shell")
scriptDir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
psPath = scriptDir & "\start_scheduler.ps1"
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & psPath & """"
shell.Run cmd, 0, False
