# Local CI JSON and log report

Use this workflow when the task calls for a CI summary rendered as HTML with the standalone H0 utilities. It requires three executables: h0-jq, h0-grep and h0-md. No H0 compiler, Python, Node or server is needed to run them.

Read any task-provided tool-location and usage file first. Use those executable paths, the supplied input filenames and the requested output location. If verified executables are already staged, no download is necessary. Otherwise follow the project's release and checksum instructions only when installation is within the task. Do not replace an existing selected tool just to use this example.

## PowerShell 7 on Windows x64

Set these paths to the actual staged executables. The relative paths below describe an extracted H0 tools bundle, not a required workspace layout.

This Windows recipe requires ordinary JSON and log files. It rejects directory or file-link inputs before creating any report output. Use the actual files rather than input symlinks.

```powershell
$jq = '.\h0-tools\bin\h0-jq.exe'
$grep = '.\h0-tools\bin\h0-grep.exe'
$md = '.\h0-tools\bin\h0-md.exe'
$jsonPath = '.\ci.json'
$logPath = '.\ci.log'
$htmlPath = '.\ci-report.html'
$jsonHandle = $null
$logHandle = $null
$previousConsoleEncoding = [Console]::OutputEncoding
$previousPipelineEncoding = $OutputEncoding
try {
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
foreach ($name in @('jq', 'grep', 'md', 'jsonPath', 'logPath', 'htmlPath')) {
    Set-Variable -Name $name -Value ($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath((Get-Variable -Name $name -ValueOnly)))
}
foreach ($inputPath in @($jsonPath, $logPath)) {
    $inputItem = Get-Item -LiteralPath $inputPath -Force -ErrorAction Stop
    if ($inputItem.PSIsContainer -or ($inputItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        throw 'Windows inputs must be ordinary files, not directories or file links'
    }
}
$jsonHandle = [System.IO.File]::Open($jsonPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
$logHandle = [System.IO.File]::Open($logPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
$ciJson = Get-Content -LiteralPath $jsonPath -Raw -ErrorAction Stop
$failedJob = $ciJson | & $jq '.jobs[] | select(.exit_code != 0) | .name'
if ($LASTEXITCODE -ne 0) { throw 'JSON selection failed' }
$search = [System.Diagnostics.Process]::new()
try {
    $search.StartInfo.FileName = $grep
    foreach ($argument in @('-Fn', 'ERROR', $logPath)) { $search.StartInfo.ArgumentList.Add($argument) }
    $search.StartInfo.UseShellExecute = $false
    $search.StartInfo.CreateNoWindow = $true
    $search.StartInfo.RedirectStandardOutput = $true
    $search.StartInfo.RedirectStandardError = $true
    $search.StartInfo.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $search.StartInfo.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    if (-not $search.Start()) { throw 'Log search could not start' }
    $searchOutputTask = $search.StandardOutput.ReadToEndAsync()
    $searchErrorTask = $search.StandardError.ReadToEndAsync()
    $search.WaitForExit()
    $searchOutput = $searchOutputTask.GetAwaiter().GetResult()
    $searchError = $searchErrorTask.GetAwaiter().GetResult()
    if ($search.ExitCode -ne 0) { throw "Expected ERROR log line absent or search failed: $searchError" }
} finally {
    $search.Dispose()
}
$errorLine = @(
    foreach ($record in $searchOutput.Split([char]10)) {
        if ($record.Length -eq 0) { continue }
        if ($record.EndsWith("`r")) { $record = $record.Substring(0, $record.Length - 1) }
        ConvertTo-Json -InputObject $record -Compress
    }
)
$report = @('# CI report', '', '## Failed jobs', '')
$report += @($failedJob | ForEach-Object { '    ' + $_ })
$report += @('', '## ERROR log matches', '')
$report += @($errorLine | ForEach-Object { '    ' + $_ })
$markdownPath = [System.IO.Path]::Combine([System.IO.Path]::GetDirectoryName($htmlPath), ('.ci-report-' + [guid]::NewGuid().ToString('N') + '.md'))
$report | Out-File -LiteralPath $markdownPath -NoClobber -Encoding utf8 -ErrorAction Stop
Write-Output "Markdown: $markdownPath"
$pendingHtml = [System.IO.Path]::Combine([System.IO.Path]::GetDirectoryName($htmlPath), ('.ci-report-' + [guid]::NewGuid().ToString('N') + '.tmp'))
[System.IO.File]::Open($pendingHtml, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None).Dispose()
& $md $markdownPath | Set-Content -LiteralPath $pendingHtml -Encoding utf8 -ErrorAction Stop
if ($LASTEXITCODE -ne 0) { throw 'Markdown rendering failed' }
[System.IO.File]::Move($pendingHtml, $htmlPath, $true)
Get-Content -LiteralPath $htmlPath -Raw -ErrorAction Stop
} catch {
    throw
} finally {
    if ($null -ne $logHandle) { $logHandle.Dispose() }
    if ($null -ne $jsonHandle) { $jsonHandle.Dispose() }
    $OutputEncoding = $previousPipelineEncoding
    [Console]::OutputEncoding = $previousConsoleEncoding
}
```

## POSIX shell

```sh
jq=./h0-tools/bin/h0-jq
grep=./h0-tools/bin/h0-grep
md=./h0-tools/bin/h0-md
json=./ci.json
log=./ci.log
html=./ci-report.html
case "$jq" in /*) ;; *) jq="./$jq" ;; esac
case "$grep" in /*) ;; *) grep="./$grep" ;; esac
case "$md" in /*) ;; *) md="./$md" ;; esac
case "$json" in /*) ;; *) json="./$json" ;; esac
case "$log" in /*) ;; *) log="./$log" ;; esac
case "$html" in /*) ;; *) html="./$html" ;; esac
html_dir=${html%/*}
[ -n "$html_dir" ] || html_dir=/
if [ "$html" -ef "$json" ] || [ "$html" -ef "$log" ]; then
    printf '%s\n' 'HTML output aliases an input' >&2
    exit 1
fi
failed_job=$("$jq" '.jobs[] | select(.exit_code != 0) | .name' < "$json") || exit 1
error_line=$("$grep" -Fn ERROR "$log") || exit 1
error_line=$(printf '%s\n' "$error_line" | "$jq" -R .) || exit 1
markdown_dir=$(mktemp -d "$html_dir/.ci-report-md.XXXXXX") || exit 1
markdown="$markdown_dir/ci-report.md"
indent_lines() {
    while IFS= read -r line || [ -n "$line" ]; do
        printf '    %s\n' "$line" || return 1
    done
}
(
    printf '# CI report\n\n## Failed jobs\n\n' || exit 1
    printf '%s\n' "$failed_job" | indent_lines || exit 1
    printf '\n## ERROR log matches\n\n' || exit 1
    printf '%s\n' "$error_line" | indent_lines || exit 1
) > "$markdown" || exit 1
printf 'Markdown: %s\n' "$markdown" || exit 1
pending_html=$(mktemp "$html_dir/.ci-report-html.XXXXXX") || exit 1
"$md" "$markdown" > "$pending_html" || exit 1
mv -fT -- "$pending_html" "$html" || exit 1
cat "$html"
```

## Verify the actual result

These recipes expect UTF-8 text inputs: a JSON object with a jobs array containing string name and numeric exit_code fields, and a log with at least one literal ERROR line. Log records use LF or CRLF delimiters, which the report normalizes to line boundaries. Bare carriage returns inside a record remain data. NUL-containing binary logs are outside this text recipe. They never create or replace the supplied inputs. Adapt the report to the requested schema and format; do not substitute example names for observed values. A zero-failure report needs different wording, and a search with no matches must be distinguished from an execution error using the release's documented exit statuses.

The report uses indented code blocks so input backticks, Markdown markers and HTML text remain literal. Each selected job name and complete numbered log match is a JSON string literal on one line, preserving value boundaries and escaping embedded carriage returns, tabs, quotes and backslashes. Keep the default JSON output for job names rather than selecting raw strings. The Windows search reads native stdout as a complete UTF-8 string, splits only at LF, removes at most one terminal CR per record as its CRLF delimiter, and serializes each record directly with PowerShell's built-in ConvertTo-Json. The Linux recipe uses h0-jq -R, which removes one delimiter CR. Delimiters are normalized once; any preceding data CR is retained. Multiple matches remain distinct JSON string lines in the rendered code block.

Both recipes create a fresh Markdown intermediate beside the requested HTML, print its path and retain it as the Markdown output. They do not accept or overwrite a preexisting Markdown path. The shell uses a new private mktemp directory; PowerShell uses a GUID filename with exclusive creation. Both render to a temporary sibling and replace the final HTML only after rendering and saving succeed. The shell derives short temporary names from the parent directory, preserving the filesystem's filename-length allowance for the requested HTML. It prefixes relative tool, input and output paths with ./ so leading dashes remain filenames. A failed run can leave temporary files for inspection.

The shell rejects HTML destinations that identify either input, including existing hard links and symlinks. It uses Linux mktemp, mv with -T support, and cat. The -T option treats the destination as the exact output path, so it does not move a report inside a directory. The Windows recipe requires PowerShell 7 on Windows x64 and ordinary input files; it rejects directory or file-link inputs before processing. It temporarily uses UTF-8 for native stdout decoding and pipeline input, restoring both previous encodings in finally. It resolves paths against the PowerShell provider location and uses literal file paths, including names containing brackets. It holds read handles on both inputs without delete sharing until processing finishes, so final replacement cannot replace either open input. These recipes assume trusted local tools and no hostile concurrent input or temporary-file mutation; they do not provide execution isolation or a consistent snapshot against concurrent writers.

Check the generated HTML for a CI report heading, the actual nonzero-exit job names and every matching ERROR line with its line number. Inspect the saved file rather than assuming successful tool exit proves the report is correct. Return the requested output path and disclose any unresolved mismatch.

The utilities implement documented subsets, not complete jq or CommonMark compatibility. The h0-jq v0.2.3 package has a legacy v0.2.2 banner; identify the release using its published checksum. This workflow does not establish that a model chose H0 without guidance or that it performs better than another tool.
