# A parent agent can redirect either stream without a UTF-8 console code
# page. Use private writers so the calling shell's settings are unchanged.
function New-H0TextWriter([IO.Stream]$Stream) {
    $writer = [IO.StreamWriter]::new($Stream, [Text.UTF8Encoding]::new($false))
    $writer.AutoFlush = $true
    return $writer
}

$h0Stderr = [Console]::Error
$h0Stdout = [Console]::Out
if ([Console]::IsErrorRedirected) {
    $h0Stderr = New-H0TextWriter ([Console]::OpenStandardError())
}
if ([Console]::IsOutputRedirected) {
    $h0Stdout = New-H0TextWriter ([Console]::OpenStandardOutput())
}

# The call operator treats brackets in command paths as wildcards on
# Windows PowerShell. PowerShell 7 takes the same paths literally.
function Get-H0CommandPath([string]$Path) {
    if ($PSVersionTable.PSVersion.Major -lt 6) {
        return [Management.Automation.WildcardPattern]::Escape($Path)
    }
    return $Path
}

# Process.Start constructs a text writer even for callers that only use
# StandardInput.BaseStream. On .NET Framework with console CP 65001 it
# flushes a UTF-8 BOM before our first byte. That breaks sources and the
# target/selector frames alike. Make the writer BOM-free at creation.
function Start-H0Child([Diagnostics.ProcessStartInfo]$Info) {
    if ($Info.RedirectStandardInput) {
        $utf8 = [Text.UTF8Encoding]::new($false)
        if ($Info.PSObject.Properties['StandardInputEncoding']) {
            $Info.StandardInputEncoding = $utf8
        } elseif ([Console]::InputEncoding.GetPreamble().Length) {
            # Windows PowerShell 5.1 lacks a per-process encoding setter.
            $previous = [Console]::InputEncoding
            try {
                [Console]::InputEncoding = $utf8
                return [Diagnostics.Process]::Start($Info)
            } finally {
                [Console]::InputEncoding = $previous
            }
        }
    }
    return [Diagnostics.Process]::Start($Info)
}

# Install a successful build beside the destination, then rename it. A
# diagnostic exit or a failed write must leave the last good build alone.
function Publish-H0File([IO.MemoryStream]$Bytes, [string]$Path, [string]$SourcePath) {
    $file = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
    if ($file -eq $SourcePath) { throw 'H0 output must be different from the source' }
    $dir = [IO.Path]::GetDirectoryName($file)
    $stage = [IO.Path]::Combine($dir, '.h0-out-' + [Guid]::NewGuid().ToString('N'))
    $dest = [IO.File]::Open($stage, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try {
        try { $Bytes.WriteTo($dest) } finally { $dest.Dispose() }
        if ([IO.File]::Exists($file)) {
            [IO.File]::Replace($stage, $file, [NullString]::Value)
        } else {
            [IO.File]::Move($stage, $file)
        }
    } finally {
        if ([IO.File]::Exists($stage)) { [IO.File]::Delete($stage) }
    }
}

# Run without a shell or wildcard resolution of executable and redirection
# paths. Arguments are a ready-to-use command line for ProcessStartInfo.
function Invoke-H0NativeFile {
    param(
        [string]$Executable, [string]$Arguments, [string]$WorkingDirectory,
        [string]$InputPath, [string]$OutputPath,
        [string]$PublishFor, [string]$ErrorPath, [hashtable]$ChildEnvironment
    )
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $Executable
    $start.WorkingDirectory = $WorkingDirectory
    $start.Arguments = $Arguments
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = [bool]$InputPath
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardErrorEncoding = [Text.Encoding]::UTF8
    if ($ChildEnvironment) {
        foreach ($key in $ChildEnvironment.Keys) {
            $start.EnvironmentVariables[$key] = $ChildEnvironment[$key]
        }
    }
    $source = if ($InputPath) { [IO.File]::OpenRead($InputPath) }
    $reply = [IO.MemoryStream]::new()
    $child = $null
    try {
        $child = Start-H0Child $start
        # Drain both pipes while writing. Keep stdout binary and wait for
        # EOF before using the last bytes, including on a diagnostic exit.
        $copy = $child.StandardOutput.BaseStream.CopyToAsync($reply)
        $errors = $child.StandardError.ReadToEndAsync()
        $writeError = $null
        if ($source) {
            $sink = $child.StandardInput.BaseStream
            try {
                $source.CopyTo($sink)
            } catch [IO.IOException] {
                # A rejected input can close stdin before the last write.
                $writeError = $_
            } finally {
                $sink.Close()
            }
        }
        $child.WaitForExit()
        $copy.GetAwaiter().GetResult() | Out-Null
        $message = $errors.GetAwaiter().GetResult()
        if ($ErrorPath) {
            [IO.File]::WriteAllText($ErrorPath, $message, [Text.UTF8Encoding]::new($false))
        } elseif ($message) {
            $h0Stderr.Write($message)
        }
        if ($writeError -and $child.ExitCode -eq 0) { throw $writeError }
        if ($PublishFor) {
            if ($child.ExitCode -eq 0) { Publish-H0File $reply $OutputPath $PublishFor }
        } elseif ($OutputPath) {
            $file = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
            $dest = [IO.File]::Create($file)
            try { $reply.WriteTo($dest) } finally { $dest.Dispose() }
        } elseif ([Console]::IsOutputRedirected) {
            $reply.WriteTo([Console]::OpenStandardOutput())
        } else {
            $h0Stdout.Write([Text.Encoding]::UTF8.GetString($reply.ToArray()))
        }
        return $child.ExitCode
    } finally {
        if ($child) { $child.Dispose() }
        if ($source) { $source.Dispose() }
        $reply.Dispose()
    }
}
