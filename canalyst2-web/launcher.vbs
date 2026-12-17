' CANalyst-II web console launcher
' Starts server.py in background (hidden), waits until it responds, then opens the browser.
Option Explicit

Dim fso, shell, base, url, pyw, i, up
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
url = "http://127.0.0.1:8000/"

If Not ServerUp(url) Then
  pyw = PythonExe()
  If Not fso.FileExists(pyw) Then
    MsgBox "python.exe not found. Run start.bat once to check the Python installation.", 16, "CAN Console"
    WScript.Quit 1
  End If
  shell.CurrentDirectory = base
  shell.Run """" & pyw & """ """ & fso.BuildPath(base, "server.py") & """", 0, False

  up = False
  For i = 1 To 40
    WScript.Sleep 500
    If ServerUp(url) Then
      up = True
      Exit For
    End If
  Next

  If Not up Then
    MsgBox "Service failed to start. Run start.bat in the canalyst2-web folder to see the error.", 16, "CAN Console"
    WScript.Quit 1
  End If
End If

shell.Run url, 1, False

Function ServerUp(u)
  Dim http
  On Error Resume Next
  ServerUp = False
  Set http = CreateObject("MSXML2.ServerXMLHTTP.6.0")
  http.setTimeouts 500, 500, 1000, 1000
  http.Open "GET", u & "api/status", False
  http.Send
  If Err.Number = 0 Then
    If http.Status = 200 Then ServerUp = True
  End If
  Err.Clear
  On Error GoTo 0
End Function

Function PythonExe()
  Dim p
  p = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python311\python.exe"
  If fso.FileExists(p) Then
    PythonExe = p
  Else
    PythonExe = "python.exe"
  End If
End Function
