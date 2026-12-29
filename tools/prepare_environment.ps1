[CmdletBinding()]
param(
    [switch]$Rebuild,
    [string]$IndexUrl,
    [string]$CacheDir,
    [switch]$Offline,
    [string]$Wheelhouse
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

$root = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$venvPath = Join-Path $root '.venv'
$envPath = Join-Path $root '.env'
$lockPath = Join-Path $root 'requirements.lock.txt'
$pythonPath = Join-Path $venvPath 'Scripts\python.exe'
$uvCommand = Get-Command uv -ErrorAction SilentlyContinue

if (-not $uvCommand) {
    throw 'uv was not found on PATH. Install uv before preparing the project environment.'
}
if (-not (Test-Path -LiteralPath $lockPath -PathType Leaf)) {
    throw "Dependency lock file not found: $lockPath"
}
if ($IndexUrl -and $Wheelhouse) {
    throw '-IndexUrl and -Wheelhouse cannot be used together.'
}
if ($CacheDir -and -not (Test-Path -LiteralPath $CacheDir -PathType Container)) {
    throw "Cache directory must already exist: $CacheDir"
}
if ($Wheelhouse -and -not (Test-Path -LiteralPath $Wheelhouse -PathType Container)) {
    throw "Wheelhouse directory not found: $Wheelhouse"
}

$offlineMode = $Offline.IsPresent -or [bool]$Wheelhouse
$mutexName = 'AutoTestEnvironment-' + [Convert]::ToBase64String(
    [System.Security.Cryptography.SHA256]::Create().ComputeHash(
        [System.Text.Encoding]::UTF8.GetBytes($root.ToUpperInvariant())
    )
).TrimEnd('=').Replace('+', '_').Replace('/', '-')
$mutex = New-Object System.Threading.Mutex($false, $mutexName)
$ownsMutex = $false
$originalEnvBytes = $null
$envExisted = $false
$writtenEnvBytes = $null
$envWasCommitted = $false
$envBackupPaths = New-Object 'System.Collections.Generic.List[string]'
$backupPath = $null
$createdVenv = $false
$environmentReady = $false

function Quote-ProcessArgument([string]$Value) {
    if ($Value.Contains('"')) {
        throw 'A process argument unexpectedly contains a quote character.'
    }
    $trailingSlash = [regex]::Match($Value, '\\+$')
    if ($trailingSlash.Success) {
        $prefix = $Value.Substring(0, $Value.Length - $trailingSlash.Length)
        $escapedSlashes = [string]::new([char]92, $trailingSlash.Length * 2)
        return '"' + $prefix + $escapedSlashes + '"'
    }
    return '"' + $Value + '"'
}

function Protect-ChildOutput([string]$Text) {
    if ($IndexUrl) { $Text = $Text.Replace($IndexUrl, '[redacted index URL]') }
    return [regex]::Replace($Text, '(?i)(https?://)[^/@\s]+:[^/@\s]+@', '$1[redacted]@')
}

function Invoke-ChildProcess(
    [string]$Executable,
    [string]$Arguments,
    [string]$WorkingDirectory,
    [hashtable]$EnvironmentOverrides = @{},
    [string[]]$RemoveEnvironment = @()
) {
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $Executable
    $start.Arguments = $Arguments
    $start.WorkingDirectory = $WorkingDirectory
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($name in $RemoveEnvironment) {
        [void]$start.EnvironmentVariables.Remove($name)
    }
    foreach ($name in $EnvironmentOverrides.Keys) {
        $start.EnvironmentVariables[[string]$name] = [string]$EnvironmentOverrides[$name]
    }
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $start
    if (-not $process.Start()) {
        throw "Could not start process: $Executable"
    }
    $stdoutTask = $process.StandardOutput.ReadToEndAsync()
    $stderrTask = $process.StandardError.ReadToEndAsync()
    $process.WaitForExit()
    $stdout = $stdoutTask.Result
    $stderr = $stderrTask.Result
    if ($stdout) { Write-Host (Protect-ChildOutput $stdout.TrimEnd()) }
    if ($stderr) { [Console]::Error.WriteLine((Protect-ChildOutput $stderr.TrimEnd())) }
    $exitCode = $process.ExitCode
    $process.Dispose()
    return $exitCode
}

function Assert-DirectoryIsOwned([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    if ($item -isnot [System.IO.DirectoryInfo] -or
        ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing to use a non-directory or linked environment target: $Path"
    }
    $resolved = [System.IO.Path]::GetFullPath($item.FullName).TrimEnd('\')
    if (-not [string]::Equals($resolved, $Path.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Environment target does not resolve to its repository path: $Path"
    }
}

function Assert-EnvironmentInterpreterPath([string]$EnvironmentPath) {
    Assert-DirectoryIsOwned $EnvironmentPath
    $scriptsPath = Join-Path $EnvironmentPath 'Scripts'
    if (-not (Test-Path -LiteralPath $scriptsPath -PathType Container)) {
        throw "Virtual environment Scripts directory is missing: $scriptsPath"
    }
    $scriptsItem = Get-Item -LiteralPath $scriptsPath -Force
    if ($scriptsItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to follow a linked virtual environment Scripts directory: $scriptsPath"
    }
    $interpreter = Join-Path $scriptsPath 'python.exe'
    if (-not (Test-Path -LiteralPath $interpreter -PathType Leaf)) {
        throw "Virtual environment interpreter is missing: $interpreter"
    }
    $interpreterItem = Get-Item -LiteralPath $interpreter -Force
    if ($interpreterItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to follow a linked virtual environment interpreter: $interpreter"
    }
    $resolved = [System.IO.Path]::GetFullPath($interpreterItem.FullName)
    if (-not [string]::Equals($resolved, [System.IO.Path]::GetFullPath($interpreter), [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Virtual environment interpreter resolves outside its Scripts directory: $interpreter"
    }
    return $interpreter
}

function Assert-EnvironmentSnapshot([bool]$ExpectedExists, [byte[]]$ExpectedBytes, [string]$Phase) {
    $currentExists = Test-Path -LiteralPath $envPath -PathType Leaf
    if (Test-Path -LiteralPath $envPath -PathType Container) {
        throw ".env changed into a directory during $Phase; data is preserved at $envPath"
    }
    if ($currentExists -ne $ExpectedExists) {
        throw ".env existence changed during $Phase; current data is preserved at $envPath"
    }
    if ($currentExists) {
        $item = Get-Item -LiteralPath $envPath -Force
        if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw ".env became a link during $Phase; data is preserved at $envPath"
        }
        $currentBytes = [System.IO.File]::ReadAllBytes($envPath)
        if (-not (Test-BytesEqual $currentBytes $ExpectedBytes)) {
            throw ".env contents changed during $Phase; current data is preserved at $envPath"
        }
    }
}

function Get-EnvironmentBackupDirectory {
    $backupDirectory = Join-Path $root 'artifacts\env-config-optimization\environment-backups'
    $relative = 'artifacts\env-config-optimization\environment-backups'
    $current = $root
    foreach ($segment in $relative.Split('\')) {
        $current = Join-Path $current $segment
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if ($item -isnot [System.IO.DirectoryInfo] -or
                ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
                throw "Refusing to store environment backups in a non-directory or linked path: $current"
            }
        } else {
            [void](New-Item -ItemType Directory -Path $current)
        }
    }
    return $backupDirectory
}

function Read-EnvBytes {
    if (Test-Path -LiteralPath $envPath -PathType Leaf) {
        return ,([System.IO.File]::ReadAllBytes($envPath))
    }
    return ,([byte[]]@())
}

function New-EnvOriginalBackup([byte[]]$Bytes) {
    $path = Join-Path $root ('.env.prepare-' + [Guid]::NewGuid().ToString('N') + '.original')
    [System.IO.File]::WriteAllBytes($path, $Bytes)
    [void]$envBackupPaths.Add($path)
    return $path
}

function Release-EnvOriginalBackups {
    foreach ($path in @($envBackupPaths)) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            [System.IO.File]::Delete($path)
        }
    }
    $envBackupPaths.Clear()
}

function Get-EnvBackupReport {
    $paths = @($envBackupPaths | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf })
    if ($paths.Count -eq 0) { return 'No durable .env original-byte backup remains.' }
    return 'Original .env bytes are preserved at: ' + ($paths -join '; ')
}

function Get-FirstConfiguredPython([string]$Text) {
    foreach ($line in ($Text -split "`r`n|`n|`r")) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith('#') -or -not $trimmed.Contains('=')) { continue }
        $separator = $trimmed.IndexOf('=')
        if ($trimmed.Substring(0, $separator).Trim() -ceq 'AUTO_TEST_PYTHON') {
            return $trimmed.Substring($separator + 1).Trim().Trim('"').Trim("'")
        }
    }
    return $null
}

function Test-ConfiguredInterpreterMatches([string]$Configured, [string]$Expected) {
    if (-not $Configured -or -not [System.IO.Path]::IsPathRooted($Configured)) { return $false }
    try {
        $configuredPath = [System.IO.Path]::GetFullPath($Configured)
        $expectedPath = [System.IO.Path]::GetFullPath($Expected)
        return [string]::Equals($configuredPath, $expectedPath, [System.StringComparison]::OrdinalIgnoreCase)
    } catch [System.ArgumentException] {
        return $false
    } catch [System.NotSupportedException] {
        return $false
    } catch [System.IO.PathTooLongException] {
        return $false
    }
}

function Read-PinnedRequirements([string]$Path) {
    $pins = @{}
    $pattern = '^(?<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*==\s*(?<version>[A-Za-z0-9][A-Za-z0-9._+!-]*)$'
    $lines = [System.IO.File]::ReadAllLines($Path, (New-Object System.Text.UTF8Encoding($false, $true)))
    for ($index = 0; $index -lt $lines.Length; $index++) {
        $line = $lines[$index].Trim()
        if (-not $line -or $line.StartsWith('#')) { continue }
        if ($line -cnotmatch $pattern) {
            throw "Invalid exact pin in $([System.IO.Path]::GetFileName($Path)) line $($index + 1): $line"
        }
        $key = $Matches.name.ToLowerInvariant().Replace('-', '_').Replace('.', '_')
        if ($pins.ContainsKey($key)) {
            throw "Duplicate package in $([System.IO.Path]::GetFileName($Path)) line $($index + 1): $($Matches.name)"
        }
        $pins[$key] = [pscustomobject]@{ Name = $Matches.name; Version = $Matches.version }
    }
    if ($pins.Count -eq 0) {
        throw "$([System.IO.Path]::GetFileName($Path)) has no pinned packages."
    }
    return $pins
}

function Assert-DependencyInputs {
    $directPath = Join-Path $root 'requirements.txt'
    if (-not (Test-Path -LiteralPath $directPath -PathType Leaf)) {
        throw "Direct dependency file not found: $directPath"
    }
    $locked = Read-PinnedRequirements $lockPath
    $direct = Read-PinnedRequirements $directPath
    foreach ($key in $direct.Keys) {
        if (-not $locked.ContainsKey($key)) {
            throw "requirements.txt package is missing from requirements.lock.txt: $($direct[$key].Name)"
        }
        if ($locked[$key].Version -cne $direct[$key].Version) {
            throw "Direct dependency version mismatch for $($direct[$key].Name): requirements.txt has $($direct[$key].Version), lock has $($locked[$key].Version)."
        }
    }
}

function Get-UpdatedEnvText([string]$Text, [string]$Interpreter) {
    $defaultNewline = if ($Text.Contains("`r`n")) { "`r`n" } elseif ($Text.Contains("`n")) { "`n" } elseif ($Text.Contains("`r")) { "`r" } else { "`r`n" }
    $builder = New-Object System.Text.StringBuilder
    $seenTarget = $false
    $offset = 0
    while ($offset -lt $Text.Length) {
        $lineEnd = $offset
        while ($lineEnd -lt $Text.Length -and $Text[$lineEnd] -ne "`r" -and $Text[$lineEnd] -ne "`n") {
            $lineEnd++
        }
        $line = $Text.Substring($offset, $lineEnd - $offset)
        $separator = ''
        if ($lineEnd -lt $Text.Length) {
            if ($Text[$lineEnd] -eq "`r" -and $lineEnd + 1 -lt $Text.Length -and $Text[$lineEnd + 1] -eq "`n") {
                $separator = "`r`n"
            } else {
                $separator = [string]$Text[$lineEnd]
            }
        }
        $trimmed = $line.Trim()
        $keySeparator = $trimmed.IndexOf('=')
        $isTarget = $keySeparator -ge 0 -and $trimmed.Substring(0, $keySeparator).Trim() -ceq 'AUTO_TEST_PYTHON'
        if ($isTarget) {
            if (-not $seenTarget) {
                [void]$builder.Append("AUTO_TEST_PYTHON=$Interpreter")
                [void]$builder.Append($separator)
                $seenTarget = $true
            }
        } else {
            [void]$builder.Append($line)
            [void]$builder.Append($separator)
        }
        $offset = $lineEnd + $separator.Length
    }
    if (-not $seenTarget) {
        $hadTrailingSeparator = $Text.Length -gt 0 -and ($Text[$Text.Length - 1] -eq "`r" -or $Text[$Text.Length - 1] -eq "`n")
        if ($Text.Length -gt 0 -and -not $hadTrailingSeparator) {
            [void]$builder.Append($defaultNewline)
        }
        [void]$builder.Append("AUTO_TEST_PYTHON=$Interpreter")
        if ($hadTrailingSeparator) { [void]$builder.Append($defaultNewline) }
    }
    return $builder.ToString()
}

function Test-BytesEqual([byte[]]$Left, [byte[]]$Right) {
    if ($Left.Length -ne $Right.Length) { return $false }
    for ($index = 0; $index -lt $Left.Length; $index++) {
        if ($Left[$index] -ne $Right[$index]) { return $false }
    }
    return $true
}

function Write-EnvAtomically([bool]$ExpectedExists, [byte[]]$ExpectedBytes, [byte[]]$NewBytes) {
    Assert-EnvironmentSnapshot $ExpectedExists $ExpectedBytes 'atomic write precheck'
    if ($ExpectedExists) {
        [void](New-EnvOriginalBackup $ExpectedBytes)
    }
    $temporary = Join-Path $root ('.env.prepare-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    $replaceBackup = Join-Path $root ('.env.prepare-' + [Guid]::NewGuid().ToString('N') + '.bak')
    $preserveReplaceBackup = $false
    try {
        [System.IO.File]::WriteAllBytes($temporary, $NewBytes)
        if (Test-Path -LiteralPath $envPath -PathType Leaf) {
            $currentItem = Get-Item -LiteralPath $envPath -Force
            if ($currentItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                throw 'The .env file became a link during preparation; refusing to replace it.'
            }
            [System.IO.File]::Replace($temporary, $envPath, $replaceBackup)
            $replacedBytes = [System.IO.File]::ReadAllBytes($replaceBackup)
            if (-not $ExpectedExists -or -not (Test-BytesEqual $replacedBytes $ExpectedBytes)) {
                if ((Test-Path -LiteralPath $envPath -PathType Leaf) -and (Test-BytesEqual (Read-EnvBytes) $NewBytes)) {
                    $rollbackBackup = Join-Path $root ('.env.prepare-' + [Guid]::NewGuid().ToString('N') + '.rollback')
                    $preserveRollbackBackup = $false
                    try {
                        [System.IO.File]::Replace($replaceBackup, $envPath, $rollbackBackup)
                        if (-not (Test-BytesEqual ([System.IO.File]::ReadAllBytes($rollbackBackup)) $NewBytes)) {
                            $preserveRollbackBackup = $true
                            throw ".env changed during conflict recovery; concurrent content is preserved at $rollbackBackup"
                        }
                    } finally {
                        if (Test-Path -LiteralPath $rollbackBackup) {
                            if ($preserveRollbackBackup) {
                                Write-Warning "Concurrent .env content is preserved at: $rollbackBackup"
                            } else {
                                [System.IO.File]::Delete($rollbackBackup)
                            }
                        }
                    }
                } else {
                    $preserveReplaceBackup = $true
                }
                throw ".env changed during atomic replacement; concurrent content is restored or preserved at $envPath"
            }
        } else {
            if ($ExpectedExists) {
                throw ".env disappeared before atomic replacement; original bytes remain available at $envPath"
            }
            [System.IO.File]::Move($temporary, $envPath)
        }
        Assert-EnvironmentSnapshot $true $NewBytes 'post-write verification'
    } catch {
        if (Test-Path -LiteralPath $replaceBackup) { $preserveReplaceBackup = $true }
        throw "$($_.Exception.Message) $(Get-EnvBackupReport)"
    } finally {
        try {
            if (Test-Path -LiteralPath $temporary) { [System.IO.File]::Delete($temporary) }
            if (Test-Path -LiteralPath $replaceBackup) {
                if ($preserveReplaceBackup) {
                    Write-Warning "Concurrent .env content is preserved at: $replaceBackup"
                } else {
                    [System.IO.File]::Delete($replaceBackup)
                }
            }
        } catch {
            Write-Warning "Could not remove an owned .env replacement temporary file: $($_.Exception.Message)"
        }
    }
}

function Remove-EnvIfMatches([byte[]]$ExpectedBytes) {
    Assert-EnvironmentSnapshot $true $ExpectedBytes 'rollback precheck'
    $preservedPath = Join-Path $root ('.env.rollback-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    [System.IO.File]::Move($envPath, $preservedPath)
    $movedBytes = [System.IO.File]::ReadAllBytes($preservedPath)
    if (-not (Test-BytesEqual $movedBytes $ExpectedBytes)) {
        if (Test-Path -LiteralPath $envPath) {
            throw ".env changed during rollback; concurrent data is preserved at $preservedPath and current data remains at $envPath"
        }
        [System.IO.File]::Move($preservedPath, $envPath)
        throw ".env changed during rollback; concurrent data was restored at $envPath"
    }
    [System.IO.File]::Delete($preservedPath)
}

function Get-ChildEnvironment {
    $values = @{}
    if ($IndexUrl) {
        $values['UV_DEFAULT_INDEX'] = $IndexUrl
        $values['UV_INDEX_URL'] = $IndexUrl
    }
    if ($CacheDir) {
        $values['UV_CACHE_DIR'] = [System.IO.Path]::GetFullPath($CacheDir)
    }
    if ($offlineMode) {
        $values['UV_OFFLINE'] = '1'
    }
    return $values
}

function Invoke-ProjectCheck([string]$Script, [string[]]$Arguments) {
    $argsText = (Quote-ProcessArgument $Script) + ' ' + (($Arguments | ForEach-Object { Quote-ProcessArgument $_ }) -join ' ')
    $code = Invoke-ChildProcess $pythonPath $argsText $root @{} @('AUTO_TEST_PYTHON')
    if ($code -ne 0) {
        throw "Project check failed with exit code ${code}: $Script $($Arguments -join ' ')"
    }
}

try {
    try {
        $ownsMutex = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $ownsMutex = $true
    }
    if (-not $ownsMutex) {
        throw 'Another environment preparation process owns this repository.'
    }

    $envExisted = Test-Path -LiteralPath $envPath -PathType Leaf
    Assert-DependencyInputs
    Assert-DirectoryIsOwned $venvPath
    if (Test-Path -LiteralPath $envPath -PathType Container) {
        throw "Refusing to use a directory as .env: $envPath"
    }
    if ($envExisted) {
        $envItem = Get-Item -LiteralPath $envPath -Force
        if ($envItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "Refusing to replace a linked .env file: $envPath"
        }
        $originalEnvBytes = [System.IO.File]::ReadAllBytes($envPath)
        if (-not (Test-Path -LiteralPath $envPath -PathType Leaf)) {
            throw '.env disappeared while its original bytes were being read; refusing to continue.'
        }
    }

    $uvPath = $uvCommand.Source
    $uvEnvironment = Get-ChildEnvironment
    $uvPrefix = ''
    if ($offlineMode) { $uvPrefix += '--offline ' }
    if ($CacheDir) { $uvPrefix += '--cache-dir ' + (Quote-ProcessArgument ([System.IO.Path]::GetFullPath($CacheDir))) + ' ' }

    if (Test-Path -LiteralPath $venvPath) {
        $venvConfigPath = Join-Path $venvPath 'pyvenv.cfg'
        if (Test-Path -LiteralPath $venvConfigPath -PathType Leaf) {
            $configItem = Get-Item -LiteralPath $venvConfigPath -Force
            if (($configItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -and -not $Rebuild) {
                throw "Refusing to read a linked virtual environment marker: $venvConfigPath"
            }
        }
        $uvManaged = (Test-Path -LiteralPath $venvConfigPath -PathType Leaf) -and
            [bool](Select-String -LiteralPath $venvConfigPath -Pattern '^uv\s*=' -Quiet)
        if (-not $uvManaged -or -not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
            if (-not $Rebuild) {
                throw "Existing .venv is not a recognizable Python virtual environment. Use -Rebuild after reviewing it: $venvPath"
            }
        } elseif (-not $Rebuild) {
            $pythonPath = Assert-EnvironmentInterpreterPath $venvPath
            $probe = 'import sys; from pathlib import Path; raise SystemExit(0 if sys.prefix != sys.base_prefix and sys.version_info[:2] == (3, 11) and Path(sys.executable).resolve() == Path(sys.prefix, ''Scripts'', ''python.exe'').resolve() else 1)'
            $probeArgs = '-c ' + (Quote-ProcessArgument $probe)
            $probeCode = Invoke-ChildProcess $pythonPath $probeArgs $root @{} @('AUTO_TEST_PYTHON')
            if ($probeCode -ne 0) {
                throw "Existing .venv is not a Python 3.11 virtual environment. Use -Rebuild after reviewing it: $venvPath"
            }
            if ($probeCode -eq 0) {
                $lockCheck = Invoke-ChildProcess $pythonPath ((Quote-ProcessArgument (Join-Path $root 'tools\export_dependency_lock.py')) + ' --check') $root @{} @('AUTO_TEST_PYTHON')
                if ($lockCheck -eq 0) {
                    $environmentReady = $true
                    $configured = $null
                    if ($envExisted) {
                        Assert-EnvironmentSnapshot $true $originalEnvBytes 'environment reuse'
                        $configured = Get-FirstConfiguredPython ([System.IO.File]::ReadAllText($envPath, (New-Object System.Text.UTF8Encoding($false, $true))))
                    }
                    if (Test-ConfiguredInterpreterMatches $configured $pythonPath) {
                        $existingText = (New-Object System.Text.UTF8Encoding($false, $true)).GetString($originalEnvBytes)
                        if ($existingText.Length -gt 0 -and $existingText[0] -eq [char]0xFEFF) {
                            $existingText = $existingText.Substring(1)
                        }
                        $canonicalText = Get-UpdatedEnvText $existingText $pythonPath
                        $canonicalBytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($canonicalText)
                        if (Test-BytesEqual $originalEnvBytes $canonicalBytes) {
                            Invoke-ProjectCheck (Join-Path $root 'launcher.py') @('--check')
                            Write-Host 'Existing .venv and .env already satisfy the project contract; no files were changed.'
                            exit 0
                        }
                    }
                } else {
                    throw "Existing environment does not match requirements.lock.txt (exit code $lockCheck). Review it, then retry with -Rebuild."
                }
            }
        }
    }

    if (-not $environmentReady -or $Rebuild) {
        $findArgs = 'python find 3.11 --system --managed-python --no-python-downloads --resolve-links'
        $findArgs += ' --no-project --no-config'
        $findStart = New-Object System.Diagnostics.ProcessStartInfo
        $findStart.FileName = $uvPath
        $findStart.Arguments = $uvPrefix + $findArgs
        $findStart.WorkingDirectory = $root
        $findStart.UseShellExecute = $false
        $findStart.CreateNoWindow = $true
        $findStart.RedirectStandardOutput = $true
        $findStart.RedirectStandardError = $true
        foreach ($name in $uvEnvironment.Keys) { $findStart.EnvironmentVariables[[string]$name] = [string]$uvEnvironment[$name] }
        $findProcess = New-Object System.Diagnostics.Process
        $findProcess.StartInfo = $findStart
        [void]$findProcess.Start()
        $findOutputTask = $findProcess.StandardOutput.ReadToEndAsync()
        $findErrorTask = $findProcess.StandardError.ReadToEndAsync()
        $findProcess.WaitForExit()
        $baseExit = $findProcess.ExitCode
        $pythonBase = $findOutputTask.Result.Trim()
        $findError = Protect-ChildOutput $findErrorTask.Result
        $findProcess.Dispose()
        if ($baseExit -ne 0 -or -not (Test-Path -LiteralPath $pythonBase -PathType Leaf)) {
            $downloadsForbidden = $offlineMode -or $env:UV_PYTHON_DOWNLOADS -ceq 'never'
            if ($downloadsForbidden) {
                throw "No uv-managed Python 3.11 is available and downloads are disabled. Prepare it before offline use. $findError"
            }
            $installArgs = $uvPrefix + 'python install 3.11 --no-bin --no-registry --no-config'
            $installCode = Invoke-ChildProcess $uvPath $installArgs $root $uvEnvironment @()
            if ($installCode -ne 0) {
                throw "uv Python 3.11 installation failed with exit code ${installCode}. $findError"
            }
            $findProcess = New-Object System.Diagnostics.Process
            $findProcess.StartInfo = $findStart
            [void]$findProcess.Start()
            $findOutputTask = $findProcess.StandardOutput.ReadToEndAsync()
            $findErrorTask = $findProcess.StandardError.ReadToEndAsync()
            $findProcess.WaitForExit()
            $baseExit = $findProcess.ExitCode
            $pythonBase = $findOutputTask.Result.Trim()
            $findError = Protect-ChildOutput $findErrorTask.Result
            $findProcess.Dispose()
            if ($baseExit -ne 0 -or -not (Test-Path -LiteralPath $pythonBase -PathType Leaf)) {
                throw "uv Python 3.11 installation completed but managed interpreter lookup failed. $findError"
            }
        }
        $managedDirStart = New-Object System.Diagnostics.ProcessStartInfo
        $managedDirStart.FileName = $uvPath
        $managedDirStart.Arguments = $uvPrefix + 'python dir --managed-python'
        $managedDirStart.WorkingDirectory = $root
        $managedDirStart.UseShellExecute = $false
        $managedDirStart.CreateNoWindow = $true
        $managedDirStart.RedirectStandardOutput = $true
        $managedDirStart.RedirectStandardError = $true
        foreach ($name in $uvEnvironment.Keys) { $managedDirStart.EnvironmentVariables[[string]$name] = [string]$uvEnvironment[$name] }
        $managedDirProcess = New-Object System.Diagnostics.Process
        $managedDirProcess.StartInfo = $managedDirStart
        [void]$managedDirProcess.Start()
        $managedDirOutputTask = $managedDirProcess.StandardOutput.ReadToEndAsync()
        $managedDirErrorTask = $managedDirProcess.StandardError.ReadToEndAsync()
        $managedDirProcess.WaitForExit()
        $managedDirExit = $managedDirProcess.ExitCode
        $managedPythonRoot = $managedDirOutputTask.Result.Trim()
        $managedDirError = Protect-ChildOutput $managedDirErrorTask.Result
        $managedDirProcess.Dispose()
        if ($managedDirExit -ne 0 -or -not $managedPythonRoot) {
            throw "Could not determine uv's managed Python directory. $managedDirError"
        }
        $managedPythonRoot = [System.IO.Path]::GetFullPath($managedPythonRoot).TrimEnd('\') + '\'
        $pythonBase = [System.IO.Path]::GetFullPath($pythonBase)
        if (-not $pythonBase.StartsWith($managedPythonRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "uv returned a Python interpreter outside its managed installation directory: $pythonBase"
        }
        $baseItem = Get-Item -LiteralPath $pythonBase -Force
        if ($baseItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint -or
            [System.IO.Path]::GetFileName($pythonBase) -ine 'python.exe' -or
            $pythonBase -match '(?i)[\\/]Scripts[\\/]') {
            throw "uv returned a linked or virtual-environment Python interpreter instead of a managed base interpreter: $pythonBase"
        }
        $baseProbe = 'import sys; raise SystemExit(0 if sys.prefix == sys.base_prefix and sys.version_info[:2] == (3, 11) else 1)'
        if ((Invoke-ChildProcess $pythonBase ('-c ' + (Quote-ProcessArgument $baseProbe)) $root @{} @('AUTO_TEST_PYTHON')) -ne 0) {
            throw "uv-selected interpreter is not a base Python 3.11 installation: $pythonBase"
        }
    }

    if ($Rebuild -and (Test-Path -LiteralPath $venvPath)) {
        $backupDirectory = Get-EnvironmentBackupDirectory
        $backupPath = Join-Path $backupDirectory ('.venv.backup-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N'))
        [System.IO.Directory]::Move($venvPath, $backupPath)
        Write-Host "Previous environment preserved at: $backupPath"
    }

    if (-not $environmentReady) {
        $venvArgs = 'venv --python ' + (Quote-ProcessArgument $pythonBase) + ' --no-project --no-config --no-python-downloads ' + (Quote-ProcessArgument $venvPath)
        $createdVenv = $true
        $venvCode = Invoke-ChildProcess $uvPath (($uvPrefix + $venvArgs).Trim()) $root $uvEnvironment @()
        if ($venvCode -ne 0) { throw "uv venv failed with exit code $venvCode." }
        Assert-DirectoryIsOwned $venvPath
        if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
            throw "uv did not create the expected interpreter: $pythonPath"
        }
        if (-not (Select-String -LiteralPath (Join-Path $venvPath 'pyvenv.cfg') -Pattern '^uv\s*=' -Quiet)) {
            throw 'uv did not mark the created environment as uv-managed.'
        }
        $probe = 'import sys; raise SystemExit(0 if sys.prefix != sys.base_prefix and sys.version_info[:2] == (3, 11) else 1)'
        if ((Invoke-ChildProcess $pythonPath ('-c ' + (Quote-ProcessArgument $probe)) $root @{} @('AUTO_TEST_PYTHON')) -ne 0) {
            throw 'The created environment is not an isolated Python 3.11 environment.'
        }

        $installArgs = 'pip install --python ' + (Quote-ProcessArgument $pythonPath) + ' -r ' + (Quote-ProcessArgument $lockPath)
        if ($Wheelhouse) {
            $installArgs += ' --no-index --find-links ' + (Quote-ProcessArgument ([System.IO.Path]::GetFullPath($Wheelhouse)))
        }
        if ($CacheDir) { $installArgs += ' --cache-dir ' + (Quote-ProcessArgument ([System.IO.Path]::GetFullPath($CacheDir))) }
        if ($offlineMode) { $installArgs += ' --offline' }
        $installCode = Invoke-ChildProcess $uvPath $installArgs $root $uvEnvironment @()
        if ($installCode -ne 0) { throw "Lock installation failed with exit code $installCode." }
    }

    Assert-EnvironmentSnapshot $envExisted $originalEnvBytes 'dependency installation'
    [byte[]]$envBytes = New-Object byte[] 0
    if ($envExisted) { $envBytes = $originalEnvBytes }
    $strictUtf8 = New-Object System.Text.UTF8Encoding($false, $true)
    $envText = $strictUtf8.GetString($envBytes)
    if ($envText.Length -gt 0 -and $envText[0] -eq [char]0xFEFF) { $envText = $envText.Substring(1) }
    $updatedText = Get-UpdatedEnvText $envText $pythonPath
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $writtenEnvBytes = $utf8.GetBytes($updatedText)
    Assert-EnvironmentSnapshot $envExisted $originalEnvBytes 'pre-write snapshot check'
    Write-EnvAtomically $envExisted $originalEnvBytes $writtenEnvBytes
    $envWasCommitted = $true

    Assert-EnvironmentSnapshot $true $writtenEnvBytes 'post-commit verification'
    $writtenText = $strictUtf8.GetString([System.IO.File]::ReadAllBytes($envPath))
    $configuredAfterWrite = Get-FirstConfiguredPython $writtenText
    if (-not (Test-ConfiguredInterpreterMatches $configuredAfterWrite $pythonPath)) {
        throw 'The interpreter read back from .env does not match the prepared environment.'
    }
    $pythonPath = [System.IO.Path]::GetFullPath($configuredAfterWrite)
    Invoke-ProjectCheck (Join-Path $root 'tools\export_dependency_lock.py') @('--check')
    Invoke-ProjectCheck (Join-Path $root 'launcher.py') @('--check')
    Assert-EnvironmentSnapshot $true $writtenEnvBytes 'post-project-check verification'
    Release-EnvOriginalBackups
    Write-Host "Environment prepared successfully: $pythonPath"
    if ($backupPath) { Write-Host "Previous environment backup retained at: $backupPath" }
} catch {
    $failure = $_.Exception.Message
    $recoveryProblems = [System.Collections.Generic.List[string]]::new()
    if ($envWasCommitted) {
        try {
            $current = Read-EnvBytes
            if (-not (Test-BytesEqual $current $writtenEnvBytes)) {
                throw ".env changed after this script wrote it; current data is preserved at $envPath and original bytes were not restored. $(Get-EnvBackupReport)"
            }
            if ($envExisted) {
                Write-EnvAtomically $true $writtenEnvBytes $originalEnvBytes
            } else {
                Remove-EnvIfMatches $writtenEnvBytes
            }
            if ($envExisted) {
                Assert-EnvironmentSnapshot $true $originalEnvBytes 'post-recovery verification'
            } else {
                Assert-EnvironmentSnapshot $false ([byte[]]@()) 'post-recovery verification'
            }
            Write-Host 'Original .env bytes restored.'
            Release-EnvOriginalBackups
        } catch {
            $recoveryProblems.Add($_.Exception.Message)
        }
    }
    if ($envBackupPaths.Count -gt 0) {
        $recoveryProblems.Add((Get-EnvBackupReport))
    }
    if ($createdVenv -and (Test-Path -LiteralPath $venvPath)) {
        try {
            Assert-DirectoryIsOwned $venvPath
            $backupDirectory = Get-EnvironmentBackupDirectory
            $failedPath = Join-Path $backupDirectory ('.venv.failed-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N'))
            [System.IO.Directory]::Move($venvPath, $failedPath)
            Write-Host "Incomplete environment preserved at: $failedPath"
        } catch {
            $recoveryProblems.Add($_.Exception.Message)
        }
    }
    if ($backupPath) {
        try {
            if (Test-Path -LiteralPath $venvPath) {
                throw "Replacement environment remains at $venvPath; original backup remains at $backupPath."
            }
            [System.IO.Directory]::Move($backupPath, $venvPath)
            Write-Host 'Previous environment restored to .venv.'
        } catch {
            $recoveryProblems.Add($_.Exception.Message)
        }
    }
    [Console]::Error.WriteLine("Environment preparation failed: $failure")
    foreach ($problem in $recoveryProblems) {
        [Console]::Error.WriteLine("Recovery incomplete: $problem")
    }
    exit 1
} finally {
    if ($ownsMutex) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
