' Starts autopost in the background: no black window, only the icon next to the clock.
' start.bat uses it, and so does the launcher in the Startup folder (with /quiet: no window).
Option Explicit
Dim sh, fso, dir, env
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set env = sh.Environment("Process")
env("AUTOPOST_HIDDEN") = "1"
If WScript.Arguments.Count > 0 Then
  If LCase(WScript.Arguments(0)) = "/quiet" Then env("AUTOPOST_QUIET") = "1"
End If
sh.CurrentDirectory = dir
sh.Run "cmd /c """"" & dir & "\start.bat""""", 0, False
