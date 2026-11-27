' Double-click launcher for the MCP Relay Manager.
'
' Windows opens this script with wscript.exe, which has no console window, so the
' GUI appears without a CMD flash. It does not depend on the .pyw file
' association, and it reports a visible error instead of failing silently.
'
' Kept ASCII-only on purpose: wscript reads a .vbs with the system ANSI code
' page, so non-ASCII text inside would break the string literals.
Option Explicit

Dim fso, shell, base, script, pywScript, cmd, launched

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
script = base & "\mcp_relay_gui.py"
pywScript = base & "\mcp_relay_gui.pyw"
shell.CurrentDirectory = base

If Not fso.FileExists(script) Then
    MsgBox "mcp_relay_gui.py was not found." & vbCrLf & vbCrLf & _
           "Keep this launcher in the same folder as the program.", 16, "MCP Relay Manager"
    WScript.Quit 1
End If

launched = False
cmd = "pythonw.exe " & Chr(34) & script & Chr(34)

' Preferred: pythonw.exe on PATH (a windowless interpreter).
On Error Resume Next
shell.Run cmd, 0, False
If Err.Number = 0 Then launched = True
Err.Clear
On Error GoTo 0

' Fallback: the Python launcher's windowless variant.
If Not launched Then
    On Error Resume Next
    shell.Run "pyw.exe " & Chr(34) & pywScript & Chr(34), 0, False
    If Err.Number = 0 Then launched = True
    Err.Clear
    On Error GoTo 0
End If

If Not launched Then
    MsgBox "Could not start the GUI: pythonw.exe was not found." & vbCrLf & vbCrLf & _
           "Install Python 3.9+ and tick 'Add python.exe to PATH'.", 16, "MCP Relay Manager"
    WScript.Quit 1
End If
