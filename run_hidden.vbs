' ===========================================================================
'  Arbitra - silent launcher
'  Double click this file: the server starts with NO console window and the
'  dashboard opens in your browser. Close the browser tab whenever you like,
'  the server keeps running. To shut it down, double click stop.bat.
'  Its output is written to data\server.log
' ===========================================================================
Option Explicit
Dim shell, fso, here, pyw, cmd
Set shell = CreateObject("WScript.Shell")
Set fso   = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)

' find pythonw.exe (console-less python) next to python.exe on PATH
pyw = ""
Dim paths, p, candidate
paths = Split(shell.ExpandEnvironmentStrings("%PATH%"), ";")
For Each p In paths
    If Len(Trim(p)) > 0 Then
        candidate = fso.BuildPath(Trim(p), "pythonw.exe")
        If pyw = "" And fso.FileExists(candidate) Then pyw = candidate
    End If
Next

If pyw = "" Then
    MsgBox "pythonw.exe was not found on your PATH." & vbCrLf & vbCrLf & _
           "Use run.bat instead, or reinstall Python with " & _
           """Add Python to PATH"" ticked.", 16, "Arbitra"
    WScript.Quit 1
End If

' 0 = hidden window, False = don't wait for it to finish
cmd = """" & pyw & """ """ & fso.BuildPath(here, "server.py") & """"
shell.CurrentDirectory = here
shell.Run cmd, 0, False
