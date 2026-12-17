' Stop the CANalyst-II web console service (and its 32-bit bridge process)
Option Explicit

Dim svc, procs, p, n, cmdline
Set svc = GetObject("winmgmts:\\.\root\cimv2")
Set procs = svc.ExecQuery("SELECT ProcessId, Name, CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'")

n = 0
For Each p In procs
  cmdline = ""
  If Not IsNull(p.CommandLine) Then cmdline = LCase(p.CommandLine)
  If InStr(cmdline, "server.py") > 0 Or InStr(cmdline, "bridge32.py") > 0 Then
    p.Terminate
    n = n + 1
  End If
Next

MsgBox "CAN console stopped (" & n & " process(es)).", 64, "CAN Console"
