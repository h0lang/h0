# Local CI JSON and log report

Use this workflow when the task calls for a CI summary rendered as HTML with the standalone H0 utilities. It requires three executables: h0-jq, h0-grep and h0-md. No H0 compiler, Python, Node or server is needed to run them.

Read any task-provided tool-location and usage file first. Use those executable paths, the supplied input filenames and the requested output location. If verified executables are already staged, no download is necessary. Otherwise follow the project's release and checksum instructions only when installation is within the task. Do not replace an existing selected tool just to use this example.

## PowerShell

Set these paths to the actual staged executables. The relative paths below describe an extracted H0 tools bundle, not a required workspace layout.

```powershell
$jq = '.\h0-tools\bin\h0-jq.exe'
$grep = '.\h0-tools\bin\h0-grep.exe'
$md = '.\h0-tools\bin\h0-md.exe'
try {
$ciJson = Get-Content -Raw -ErrorAction Stop .\ci.json
$failedJob = $ciJson | & $jq -r '.jobs[] | select(.exit_code != 0) | .name'
if ($LASTEXITCODE -ne 0) { throw 'JSON selection failed' }
$errorLine = & $grep -Fn ERROR .\ci.log
if ($LASTEXITCODE -ne 0) { throw 'Expected ERROR log line absent or search failed' }
$report = @('# CI report', '', '## Failed jobs', '')
$report += @($failedJob | ForEach-Object { '    ' + $_ })
$report += @('', '## ERROR log matches', '')
$report += @($errorLine | ForEach-Object { '    ' + $_ })
$report | Set-Content -Encoding utf8 -ErrorAction Stop .\ci-report.md
& $md .\ci-report.md | Set-Content -Encoding utf8 -ErrorAction Stop .\ci-report.html
if ($LASTEXITCODE -ne 0) { throw 'Markdown rendering failed' }
Get-Content -Raw -ErrorAction Stop .\ci-report.html
} catch {
    throw
}
```

## POSIX shell

```sh
jq=./h0-tools/bin/h0-jq
grep=./h0-tools/bin/h0-grep
md=./h0-tools/bin/h0-md
failed_job=$("$jq" -r '.jobs[] | select(.exit_code != 0) | .name' < ci.json) || exit 1
error_line=$("$grep" -Fn ERROR ci.log) || exit 1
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
) > ci-report.md || exit 1
"$md" ci-report.md > ci-report.html || exit 1
cat ci-report.html
```

## Verify the actual result

These recipes expect a JSON object with a jobs array containing name and numeric exit_code fields, and at least one literal ERROR log line. They never create or replace the supplied inputs. Adapt the report to the requested schema and format; do not substitute example names for observed values. A zero-failure report needs different wording, and a search with no matches must be distinguished from an execution error using the release's documented exit statuses.

The report uses indented code blocks so input backticks, Markdown markers and HTML text remain literal. Each selected job and numbered log match occupies its own source line; multiple matches retain their line breaks in the rendered code block.

Check the generated HTML for a CI report heading, the actual nonzero-exit job names and every matching ERROR line with its line number. Inspect the saved file rather than assuming successful tool exit proves the report is correct. Return the requested output path and disclose any unresolved mismatch.

The utilities implement documented subsets, not complete jq or CommonMark compatibility. The h0-jq v0.2.3 package has a legacy v0.2.2 banner; identify the release using its published checksum. This workflow does not establish that a model chose H0 without guidance or that it performs better than another tool.
