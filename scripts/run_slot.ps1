param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('agy1', 'agy2', 'agy3', 'agy4')]
    [string]$Slot,

    [Parameter(Mandatory = $true)]
    [string]$WorkDir,

    [string]$PromptFile = '',
    [string]$StdoutFile = '',
    [string]$StderrFile = '',
    [string]$ExtraArgsJson = '',
    [string]$CancelFile = '',
    [switch]$Interactive,
    [switch]$AcpStdio,
    [switch]$SkipPermissions,
    [switch]$Quota,
    [switch]$ModelCatalog,
    [switch]$ConversationCatalog,
    [string]$SummaryDbDir = '',
    [string]$ConversationId = ''
)

$ErrorActionPreference = 'Stop'

function Format-CliArg([string]$Value) {
    if ($null -eq $Value -or $Value.Length -eq 0) { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

$extraArgs = @()
if ($ExtraArgsJson -and (Test-Path -LiteralPath $ExtraArgsJson -PathType Leaf)) {
    $parsed = Get-Content -LiteralPath $ExtraArgsJson -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($parsed -is [System.Array]) {
        $extraArgs = @($parsed | ForEach-Object { [string]$_ })
    }
}

# Do not auto-inject --dangerously-skip-permissions or strip --sandbox globally.
# Only explicit caller opt-in (-SkipPermissions) enables skip-permissions when not sandboxed.
if ($SkipPermissions -and (-not $Interactive) -and (-not $AcpStdio) -and (-not $Quota) -and (-not $ModelCatalog) -and (-not $ConversationCatalog)) {
    if (($extraArgs -notcontains '--sandbox') -and ($extraArgs -notcontains '--dangerously-skip-permissions')) {
        $extraArgs += '--dangerously-skip-permissions'
    }
}

if (-not (Test-Path -LiteralPath $WorkDir -PathType Container)) {
    throw "Working directory not found: $WorkDir"
}
$WorkDir = [IO.Path]::GetFullPath($WorkDir)
if ($WorkDir.Length -gt 3) {
    $WorkDir = $WorkDir.TrimEnd('\', '/')
}

# Resolve official agy.exe path & optional Windows credential per slot
$agyExe = ''
$credFile = ''
$winUser = ''
$computerName = if ($env:COMPUTERNAME) { $env:COMPUTERNAME } else { [Environment]::MachineName }
$publicRoot = if ($env:PUBLIC) { $env:PUBLIC } else { 'C:\Users\Public' }
$publicAgyRoot = if ($env:AGY_CIRCUIT_SHARED_DIR) { $env:AGY_CIRCUIT_SHARED_DIR } else { Join-Path $publicRoot 'agy' }
$sharedAgyExe = Join-Path (Join-Path $publicRoot 'agy') 'agy.exe'
$credBaseDir = Join-Path $env:LOCALAPPDATA 'agy'

# Prefer the shared Terminal installation or WindowsApps wt.exe.
$terminalExe = Join-Path $env:ProgramFiles 'AGY Windows Terminal\1.25.3131.0\WindowsTerminal.exe'
if (-not (Test-Path -LiteralPath $terminalExe -PathType Leaf)) {
    $wtLocal = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\wt.exe'
    if (Test-Path -LiteralPath $wtLocal -PathType Leaf) {
        $terminalExe = $wtLocal
    } else {
        $wtCmd = Get-Command wt.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
        $terminalExe = if ($wtCmd) { $wtCmd } else { '' }
    }
}

switch ($Slot) {
    'agy1' {
        $agyExe = Join-Path $env:LOCALAPPDATA 'agy\bin\agy.exe'
        if (-not (Test-Path -LiteralPath $agyExe -PathType Leaf)) {
            $agyExe = $sharedAgyExe
        }
        if (-not (Test-Path -LiteralPath $agyExe -PathType Leaf)) {
            $agyCmd = Get-Command agy -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
            if ($agyCmd) { $agyExe = $agyCmd }
        }
    }
    'agy2' {
        $agyExe = Join-Path $env:ProgramFiles 'Antigravity CLI (agy2)\agy.exe'
        if (-not (Test-Path -LiteralPath $agyExe -PathType Leaf)) {
            $agyExe = $sharedAgyExe
        }
        $credFile = Join-Path $credBaseDir 'agy2.credential'
        $winUser = "$computerName\agy2"
    }
    'agy3' {
        $agyExe = Join-Path $env:ProgramFiles 'Antigravity CLI (agy3)\agy.exe'
        if (-not (Test-Path -LiteralPath $agyExe -PathType Leaf)) {
            $agyExe = $sharedAgyExe
        }
        $credFile = Join-Path $credBaseDir 'agy3.credential'
        $winUser = "$computerName\agy3"
    }
    'agy4' {
        $agyExe = Join-Path $env:ProgramFiles 'Antigravity CLI (agy4)\agy.exe'
        if (-not (Test-Path -LiteralPath $agyExe -PathType Leaf)) {
            $agyExe = $sharedAgyExe
        }
        $credFile = Join-Path $credBaseDir 'agy4.credential'
        $winUser = "$computerName\agy4"
    }
}

if ($ConversationCatalog) {
    $historyExe = Join-Path $WorkDir 'agy-history.exe'
    if (Test-Path -LiteralPath $historyExe -PathType Leaf) { $agyExe = $historyExe }
}

if (-not $agyExe -or -not (Test-Path -LiteralPath $agyExe -PathType Leaf)) {
    throw "Official agy.exe not found for slot $Slot at $agyExe"
}

$telemetryDir = Join-Path $publicAgyRoot 'telemetry'
if (-not (Test-Path -LiteralPath $telemetryDir -PathType Container)) {
    New-Item -ItemType Directory -Force -Path $telemetryDir | Out-Null
}
$sharedCtxDir = Join-Path $publicAgyRoot 'project_context'
if (-not (Test-Path -LiteralPath $sharedCtxDir -PathType Container)) {
    New-Item -ItemType Directory -Force -Path $sharedCtxDir | Out-Null
}

$pluginRoot = Split-Path -Parent $PSScriptRoot
$hooksWsDir = Join-Path (Join-Path $publicRoot 'agy') 'hooks_ws'
$hookExtraDirs = New-Object System.Collections.Generic.List[string]
if ($Slot -ne 'agy1') {
    foreach ($hd in @(
        $hooksWsDir,
        $sharedCtxDir,
        $pluginRoot
    )) {
        if ($hd -and (Test-Path -LiteralPath $hd -PathType Container) -and ($hd -ne $WorkDir)) {
            $hookExtraDirs.Add($hd)
        }
    }
}

$credential = $null
$securePassword = $null
if (($Slot -ne 'agy1') -and ($env:USERNAME -ine $Slot)) {
    if (-not (Test-Path -LiteralPath $credFile -PathType Leaf)) {
        throw "Saved Windows credential not found for $Slot ($credFile). Please launch $Slot once first to save its credential."
    }
    Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1') -ErrorAction Stop
    $securePassword = ConvertTo-SecureString ([IO.File]::ReadAllText($credFile).Trim())
    $credential = [pscredential]::new($winUser, $securePassword)
}

try {
    if ($AcpStdio) {
        $info = [Diagnostics.ProcessStartInfo]::new()
        $info.FileName = $agyExe
        $info.WorkingDirectory = $WorkDir
        $info.Arguments = if ($SkipPermissions) { 'acp --stdio --dangerously-skip-permissions' } else { 'acp --stdio' }
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardInput = $true
        $info.RedirectStandardOutput = $true
        if ($credential) {
            $info.UserName = $Slot
            $info.Domain = $computerName
            $info.Password = $securePassword
            $info.LoadUserProfile = $true
        }
        $proc = [Diagnostics.Process]::Start($info)
        try {
            $inputCopy = [Console]::OpenStandardInput().CopyToAsync($proc.StandardInput.BaseStream)
            $outputCopy = $proc.StandardOutput.BaseStream.CopyToAsync([Console]::OpenStandardOutput())
            if ([Threading.Tasks.Task]::WaitAny([Threading.Tasks.Task[]]@($inputCopy, $outputCopy)) -eq 0) {
                $proc.StandardInput.Close()
            }
            $outputCopy.GetAwaiter().GetResult()
            $proc.WaitForExit()
            exit $proc.ExitCode
        } finally {
            if (-not $proc.HasExited) { $proc.Kill() }
            $proc.Dispose()
        }
    }
    if ($Interactive) {
        # Launch Windows Terminal + official agy interactive session (supporting --conversation resume) with normal tool approvals.
        $cliParts = New-Object System.Collections.Generic.List[string]
        $cliParts.Add((Format-CliArg $agyExe))
        if ($ConversationId) {
            $cliParts.Add('--conversation')
            $cliParts.Add((Format-CliArg $ConversationId))
        }
        foreach ($hd in $hookExtraDirs) {
            $cliParts.Add('--add-dir')
            $cliParts.Add((Format-CliArg $hd))
        }
        foreach ($a in @($extraArgs | Where-Object { $_ -ne '--dangerously-skip-permissions' })) {
            $cliParts.Add((Format-CliArg $a))
        }
        $wtArgs = ('-w new new-tab -d ' + (Format-CliArg $WorkDir) + ' --title ' + (Format-CliArg "Antigravity ($Slot)") + ' --suppressApplicationTitle ' + ($cliParts -join ' ')).Replace(';', '\;')
        if (Test-Path -LiteralPath $terminalExe -PathType Leaf) {
            $wtStartParams = @{
                FilePath         = $terminalExe
                ArgumentList     = $wtArgs
                WorkingDirectory = (Split-Path -Parent $terminalExe)
                PassThru         = $true
            }
            if ($credential) {
                $wtStartParams['Credential'] = $credential
                $wtStartParams['LoadUserProfile'] = $true
                $wtStartParams['UseNewEnvironment'] = $true
            }
            $proc = Start-Process @wtStartParams
        } else {
            $argLine = ($cliParts | Select-Object -Skip 1) -join ' '
            $agyStartParams = @{
                FilePath         = $agyExe
                WorkingDirectory = $WorkDir
                PassThru         = $true
            }
            if ($argLine) {
                $agyStartParams['ArgumentList'] = $argLine
            }
            if ($credential) {
                $agyStartParams['Credential'] = $credential
                $agyStartParams['LoadUserProfile'] = $true
                $agyStartParams['UseNewEnvironment'] = $true
            }
            $proc = Start-Process @agyStartParams
        }
        Write-Output (@{ launched = $true; pid = $proc.Id; slot = $Slot; conversation_id = $ConversationId; workdir = $WorkDir } | ConvertTo-Json -Compress)
        exit 0
    }

    if ($Quota) {
        $argList = @('--print', '/usage', '--output-format', 'json', '--print-timeout', '12s')
    } elseif ($ModelCatalog) {
        $argList = @('models')
    } elseif ($ConversationCatalog) {
        $argList = @('conversations', 'list', '--limit', '0', '--sort', 'age')
    } else {
        # Headless 官方流式调度模式：静默执行官方 agy.exe --input-format stream-json --output-format stream-json
        $argList = New-Object System.Collections.Generic.List[string]
        $argList.Add('--input-format')
        $argList.Add('stream-json')
        $argList.Add('--output-format')
        $argList.Add('stream-json')
        if ($ConversationId) {
            $argList.Add('--conversation')
            $argList.Add($ConversationId)
        }
        foreach ($hd in $hookExtraDirs) {
            $argList.Add('--add-dir')
            $argList.Add($hd)
        }
        # Headless tasks run until completion, including calls from an already
        # loaded runner that still supplies the previous finite timeout.
        for ($argIndex = 0; $argIndex -lt $extraArgs.Count; $argIndex++) {
            $a = $extraArgs[$argIndex]
            if ($a -eq '--print-timeout') {
                $argIndex++
                continue
            }
            if ($a.StartsWith('--print-timeout=')) { continue }
            $argList.Add($a)
        }
        $argList.Add('--print-timeout')
        $argList.Add('0')
    }
    $formattedArgs = ($argList | ForEach-Object { Format-CliArg $_ }) -join ' '

    $effectiveWorkDir = if ($Quota -or $ModelCatalog -or $ConversationCatalog) { $publicRoot } else { $WorkDir }
    $startParams = @{
        FilePath               = $agyExe
        ArgumentList           = $formattedArgs
        WorkingDirectory       = $effectiveWorkDir
        PassThru               = $true
        RedirectStandardInput  = $PromptFile
        RedirectStandardOutput = $StdoutFile
        RedirectStandardError  = $StderrFile
    }

    if ($credential) {
        $startParams['Credential'] = $credential
        $startParams['LoadUserProfile'] = $true
        $startParams['UseNewEnvironment'] = $true
        $startParams['WindowStyle'] = 'Hidden'
    } else {
        $startParams['NoNewWindow'] = $true
    }

    $nodeCancelFile = ''
    if ($CancelFile) {
        $parentDir = Split-Path -Parent $CancelFile
        $basePrefix = [IO.Path]::GetFileNameWithoutExtension($CancelFile)
        if ($basePrefix -match '^(.+)_a\d+_\d+$') {
            $nodeCancelFile = Join-Path $parentDir ($Matches[1] + '.cancel')
        }
    }

    $proc = Start-Process @startParams
    while (-not $proc.HasExited) {
        $shouldCancel = ($CancelFile -and (Test-Path -LiteralPath $CancelFile -PathType Leaf)) -or
                        ($nodeCancelFile -and (Test-Path -LiteralPath $nodeCancelFile -PathType Leaf))
        if ($shouldCancel) {
            try { $proc.Kill($true) } catch { try { $proc.Kill() } catch {} }
            if ($credential -and (-not $proc.HasExited)) {
                try {
                    Start-Process -FilePath 'taskkill.exe' -ArgumentList @('/PID', [string]$proc.Id, '/T', '/F') -Credential $credential -LoadUserProfile -UseNewEnvironment -WindowStyle Hidden -Wait -ErrorAction SilentlyContinue | Out-Null
                } catch {}
            }
            try { $proc.WaitForExit(1500) | Out-Null } catch {}
            exit 130
        }
        Start-Sleep -Milliseconds 200
        try { $proc.Refresh() } catch {}
    }
    try { $proc.WaitForExit() } catch {}
    $exitCode = $proc.ExitCode
    if ($Quota -and ($null -eq $exitCode -or $exitCode -eq 0) -and $credential) {
        try {
            $emailOut = Join-Path $telemetryDir ($Slot + '_email.txt')
            $pyExe = $env:AGY_CIRCUIT_PYTHON
            if (-not $pyExe -or -not (Test-Path -LiteralPath $pyExe -PathType Leaf)) {
                $pyExe = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
            }
            if (-not $pyExe -or -not (Test-Path -LiteralPath $pyExe -PathType Leaf)) {
                $pyExe = (Get-Command python3 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
            }
            if ($pyExe -and (Test-Path -LiteralPath $pyExe -PathType Leaf)) {
                $emailScript = Join-Path $telemetryDir ('.read_email_' + $Slot + '.py')
                $pyCode = @(
                    'import pathlib, re, sys',
                    'rx = re.compile(r"(?:authenticated successfully as |applyAuthResult:\s*email=)([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")',
                    'd = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "log"',
                    'if d.is_dir():',
                    '    for lp in sorted(d.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]:',
                    '        ms = rx.findall(lp.read_text(encoding="utf-8", errors="replace"))',
                    '        if ms:',
                    '            pathlib.Path(sys.argv[1]).write_text(ms[-1].strip()[:120], encoding="utf-8")',
                    '            break'
                ) -join "`n"
                [IO.File]::WriteAllText($emailScript, $pyCode, [Text.UTF8Encoding]::new($false))
                Start-Process -FilePath $pyExe -ArgumentList ((Format-CliArg $emailScript) + ' ' + (Format-CliArg $emailOut)) `
                    -WorkingDirectory $publicRoot -Credential $credential -LoadUserProfile -UseNewEnvironment `
                    -WindowStyle Hidden -Wait -ErrorAction SilentlyContinue | Out-Null
                Remove-Item -LiteralPath $emailScript -Force -ErrorAction SilentlyContinue
            }
        } catch {}
    }
    if ($ConversationCatalog -and $SummaryDbDir -and ($null -eq $exitCode -or $exitCode -eq 0) -and $credential) {
        try {
            $cmdExe = Join-Path $env:SystemRoot 'System32\cmd.exe'
            $batchFile = Join-Path $SummaryDbDir 'copy_summaries.cmd'
            $batchLines = @(
                '@echo off',
                "if exist `"%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db`" copy /Y /B `"%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db`" `"$SummaryDbDir\antigravity-cli.db`" >nul 2>&1",
                "if exist `"%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db-wal`" copy /Y /B `"%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db-wal`" `"$SummaryDbDir\antigravity-cli.db-wal`" >nul 2>&1",
                "if exist `"%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db-shm`" copy /Y /B `"%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db-shm`" `"$SummaryDbDir\antigravity-cli.db-shm`" >nul 2>&1",
                "if exist `"%USERPROFILE%\.gemini\antigravity\conversation_summaries.db`" copy /Y /B `"%USERPROFILE%\.gemini\antigravity\conversation_summaries.db`" `"$SummaryDbDir\antigravity.db`" >nul 2>&1",
                "if exist `"%USERPROFILE%\.gemini\antigravity\conversation_summaries.db-wal`" copy /Y /B `"%USERPROFILE%\.gemini\antigravity\conversation_summaries.db-wal`" `"$SummaryDbDir\antigravity.db-wal`" >nul 2>&1",
                "if exist `"%USERPROFILE%\.gemini\antigravity\conversation_summaries.db-shm`" copy /Y /B `"%USERPROFILE%\.gemini\antigravity\conversation_summaries.db-shm`" `"$SummaryDbDir\antigravity.db-shm`" >nul 2>&1"
            )
            [IO.File]::WriteAllLines($batchFile, $batchLines, [Text.Encoding]::ASCII)
            Start-Process -FilePath $cmdExe -ArgumentList ('/d /c ' + (Format-CliArg $batchFile)) `
                -WorkingDirectory $publicRoot -Credential $credential -LoadUserProfile -UseNewEnvironment `
                -WindowStyle Hidden -Wait -ErrorAction SilentlyContinue | Out-Null
            Remove-Item -LiteralPath $batchFile -Force -ErrorAction SilentlyContinue
        } catch {}
    }
    exit $exitCode
} finally {
    if ($securePassword) {
        $securePassword.Dispose()
    }
}
