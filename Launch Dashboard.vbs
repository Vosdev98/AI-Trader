' Double-click to launch the AI-Trader dashboard in your browser.
' Runs the server with NO visible console window, then opens the dashboard.
' To stop it later: use the "Stop Server" button in the dashboard.

Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

folder = fso.GetParentFolderName(WScript.ScriptFullName)
q      = Chr(34)
py     = q & folder & "\.venv\Scripts\python.exe" & q
setpp  = "set " & q & "PYTHONPATH=" & folder & "\src" & q

' 0 = hidden window (no console); False = don't wait. --no-browser: the VBS opens it below.
sh.Run "cmd /c " & setpp & " && " & py & " -m aitrader serve --no-browser", 0, False

' Give uvicorn a moment to bind, then open the dashboard in the default browser.
WScript.Sleep 3000
sh.Run "http://127.0.0.1:8000"
