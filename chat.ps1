param(
    # 1 = 'admin' (SUPER_ADMIN). Role is read from the database, so -Role is only
    # needed to deliberately impersonate a lower role for testing.
    [int]$UserId = 1,
    [string]$Role = "",
    [int]$CompanyId = 0
)

$Root = Split-Path $PSScriptRoot -Parent
Set-Location $Root

# The virtualenv lives in tms_agent/.venv; older copies of this script looked in
# the repo root and silently fell back to a system python without the deps.
$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $Py = Join-Path $Root ".venv\Scripts\python.exe"
}
if (-not (Test-Path $Py)) {
    $Py = "python"
}

$ScriptArgs = @("tms_agent/src/chat_cli.py", "--user-id=$UserId")
if ($Role) { $ScriptArgs += "--role=$Role" }
if ($CompanyId -gt 0) { $ScriptArgs += "--company-id=$CompanyId" }

Clear-Host
& $Py $ScriptArgs
