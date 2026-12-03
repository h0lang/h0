# Local CI JSON and log report

Use this workflow when the task calls for a CI summary rendered as HTML with the standalone H0 utilities. It requires three executables: h0-jq, h0-grep and h0-md. No H0 compiler, Python, Node or server is needed to run them.

Read any task-provided tool-location and usage file first. Use those executable paths, the supplied input filenames and the requested output location. If verified executables are already staged, no download is necessary. Otherwise follow the project's release and checksum instructions only when installation is within the task. Do not replace an existing selected tool just to use this example.

## PowerShell 7 on Windows x64

Set these paths to the actual staged executables. The relative paths below describe an extracted H0 tools bundle, not a required workspace layout.

```powershell
$jq = '.\h0-tools\bin\h0-jq.exe'
$grep = '.\h0-tools\bin\h0-grep.exe'
$md = '.\h0-tools\bin\h0-md.exe'
$jsonPath = '.\ci.json'
$logPath = '.\ci.log'
$markdownPath = '.\ci-report.md'
$htmlPath = '.\ci-report.html'
try {
$htmlPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($htmlPath)
$ciJson = Get-Content -LiteralPath $jsonPath -Raw -ErrorAction Stop
$failedJob = $ciJson | & $jq -r '.jobs[] | select(.exit_code != 0) | .name'
if ($LASTEXITCODE -ne 0) { throw 'JSON selection failed' }
$errorLine = & $grep -Fn ERROR $logPath
if ($LASTEXITCODE -ne 0) { throw 'Expected ERROR log line absent or search failed' }
$report = @('# CI report', '', '## Failed jobs', '')
$report += @($failedJob | ForEach-Object { '    ' + $_ })
$report += @('', '## ERROR log matches', '')
$report += @($errorLine | ForEach-Object { '    ' + $_ })
$report | Set-Content -LiteralPath $markdownPath -Encoding utf8 -ErrorAction Stop
$pendingHtml = [System.IO.Path]::Combine([System.IO.Path]::GetDirectoryName($htmlPath), ('.ci-report-' + [guid]::NewGuid().ToString('N') + '.tmp'))
[System.IO.File]::Open($pendingHtml, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None).Dispose()
& $md $markdownPath | Set-Content -LiteralPath $pendingHtml -Encoding utf8 -ErrorAction Stop
if ($LASTEXITCODE -ne 0) { throw 'Markdown rendering failed' }
[System.IO.File]::Move($pendingHtml, $htmlPath, $true)
Get-Content -LiteralPath $htmlPath -Raw -ErrorAction Stop
} catch {
    throw
}
```

## POSIX shell

```sh
jq=./h0-tools/bin/h0-jq
grep=./h0-tools/bin/h0-grep
md=./h0-tools/bin/h0-md
json=./ci.json
log=./ci.log
markdown=./ci-report.md
html=./ci-report.html
failed_job=$("$jq" -r '.jobs[] | select(.exit_code != 0) | .name' < "$json") || exit 1
error_line=$("$grep" -Fn ERROR "$log") || exit 1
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
pending_html=$(mktemp "${html}.tmp.XXXXXX") || exit 1
"$md" "$markdown" > "$pending_html" || exit 1
mv -fT -- "$pending_html" "$html" || exit 1
cat "$html"
```

## Verify the actual result

These recipes expect a JSON object with a jobs array containing name and numeric exit_code fields, and at least one literal ERROR log line. They never create or replace the supplied inputs. Adapt the report to the requested schema and format; do not substitute example names for observed values. A zero-failure report needs different wording, and a search with no matches must be distinguished from an execution error using the release's documented exit statuses.

The report uses indented code blocks so input backticks, Markdown markers and HTML text remain literal. Each selected job and numbered log match occupies its own source line; multiple matches retain their line breaks in the rendered code block.

Both recipes render to a temporary sibling and replace the final HTML only after rendering and saving succeed. A failed run can leave its temporary file for inspection. The shell recipe uses Linux mktemp, mv with -T support, and cat. The -T option treats the destination as the exact output path, so it does not move a report inside a directory. The Windows recipe requires PowerShell 7 and uses literal file paths, including names containing brackets.

Check the generated HTML for a CI report heading, the actual nonzero-exit job names and every matching ERROR line with its line number. Inspect the saved file rather than assuming successful tool exit proves the report is correct. Return the requested output path and disclose any unresolved mismatch.

The utilities implement documented subsets, not complete jq or CommonMark compatibility. The h0-jq v0.2.3 package has a legacy v0.2.2 banner; identify the release using its published checksum. This workflow does not establish that a model chose H0 without guidance or that it performs better than another tool.
