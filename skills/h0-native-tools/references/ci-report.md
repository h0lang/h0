# Local CI JSON and log report

Use this workflow when the task calls for a CI summary rendered as HTML with the standalone H0 utilities. It requires three executables: h0-jq, h0-grep and h0-md. No H0 compiler, Python, Node or server is needed to run them.

Read any task-provided tool-location and usage file first. Use those executable paths, the supplied input filenames and the requested output location. If verified executables are already staged, no download is necessary. Otherwise follow the project's release and checksum instructions only when installation is within the task. Do not replace an existing selected tool just to use this example.

## PowerShell

Set these paths to the actual staged executables. The relative paths below describe an extracted H0 tools bundle, not a required workspace layout.

```powershell
$jq = '.\h0-tools\bin\h0-jq.exe'
$grep = '.\h0-tools\bin\h0-grep.exe'
$md = '.\h0-tools\bin\h0-md.exe'
$failedJob = Get-Content -Raw .\ci.json | & $jq -r '.jobs[] | select(.exit_code != 0) | .name'
if ($LASTEXITCODE -ne 0) { throw 'JSON selection failed' }
$errorLine = & $grep -Fn ERROR .\ci.log
if ($LASTEXITCODE -ne 0) { throw 'Expected ERROR log line absent or search failed' }
@('# CI report', '', ('Failed job: `{0}`' -f ($failedJob -join ', ')), '', ('Log: `{0}`' -f ($errorLine -join '; '))) |
    Set-Content -Encoding utf8 .\ci-report.md
& $md .\ci-report.md | Set-Content -Encoding utf8 .\ci-report.html
if ($LASTEXITCODE -ne 0) { throw 'Markdown rendering failed' }
Get-Content -Raw .\ci-report.html
```

## POSIX shell

```sh
jq=./h0-tools/bin/h0-jq
grep=./h0-tools/bin/h0-grep
md=./h0-tools/bin/h0-md
failed_job=$("$jq" -r '.jobs[] | select(.exit_code != 0) | .name' < ci.json) || exit 1
error_line=$("$grep" -Fn ERROR ci.log) || exit 1
printf '# CI report\n\nFailed job: `%s`\n\nLog: `%s`\n' "$failed_job" "$error_line" > ci-report.md || exit 1
"$md" ci-report.md > ci-report.html || exit 1
cat ci-report.html
```

## Verify the actual result

These recipes expect a JSON object with a jobs array containing name and numeric exit_code fields, and at least one literal ERROR log line. They never create or replace the supplied inputs. Adapt the report to the requested schema and format; do not substitute example names for observed values. A zero-failure report needs different wording, and a search with no matches must be distinguished from an execution error using the release's documented exit statuses.

Check the generated HTML for a CI report heading, the actual nonzero-exit job name and the matching ERROR text with its line number. Inspect the saved file rather than assuming successful tool exit proves the report is correct. Return the requested output path and disclose any unresolved mismatch.

The utilities implement documented subsets, not complete jq or CommonMark compatibility. The h0-jq v0.2.3 package has a legacy v0.2.2 banner; identify the release using its published checksum. This workflow does not establish that a model chose H0 without guidance or that it performs better than another tool.
