<?php
declare(strict_types=1);

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
header('X-Content-Type-Options: nosniff');

const TOOLS = [
    'h0-jq' => '51e38bd9a796640f172a2514cb83a567f929cc76cdd4d62b143a4adb71705618',
    'h0-grep' => '66162998f1dfb9954ab8243b8c5f02040db68f2eaad859c13bb595333a04e485',
    'h0-md' => '5f5f167cbb2858dc61f98ea21cd7c4b02e5011ec443b51935eb764835f0ad390',
];
const FILTER = '.jobs[] | select(.exit_code != 0) | .name';

function fail(int $status): never
{
    http_response_code($status);
    echo '{"error":"Unable to run the selected fixture."}';
    exit;
}

function runTool(string $tool, array $args, string $input): string
{
    $directory = dirname(__DIR__) . '/bin';
    $binary = $directory . '/' . $tool;
    if (!is_executable($binary) || hash_file('sha256', $binary) !== TOOLS[$tool]) {
        throw new RuntimeException('Release binary unavailable');
    }
    $process = proc_open(
        ['/usr/bin/timeout', '-k', '1s', '1s', $binary, ...$args],
        [0 => ['pipe', 'r'], 1 => ['pipe', 'w'], 2 => ['file', '/dev/null', 'a']],
        $pipes,
        $directory,
        ['LANG' => 'C']
    );
    if (!is_resource($process)) {
        throw new RuntimeException('Runner unavailable');
    }
    $written = fwrite($pipes[0], $input);
    fclose($pipes[0]);
    $output = stream_get_contents($pipes[1], 16385);
    fclose($pipes[1]);
    if (proc_close($process) !== 0 || $written !== strlen($input) || $output === false || strlen($output) > 16384) {
        throw new RuntimeException('Release binary failed');
    }
    return $output;
}

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'GET') {
    header('Allow: GET');
    fail(405);
}

$cases = [
    'tests' => ['tests', 1, 'ERROR [tests] expected 200, received 503', 'ERROR [tests] checkout_api returns 503'],
    'build' => ['build', 2, 'ERROR [build] package metadata is missing', 'ERROR [build] could not link release artifact'],
    'deploy' => ['deploy', 1, 'ERROR [deploy] health check timed out', 'ERROR [deploy] previous release restored'],
];
if (!preg_match('/\Acase=([a-z]+)\z/', $_SERVER['QUERY_STRING'] ?? '', $match) || !isset($cases[$match[1]])) {
    fail(400);
}

try {
    $id = $match[1];
    [$failed, $exitCode, $firstError, $secondError] = $cases[$id];
    $jobs = array_map(
        static fn ($name) => ['name' => $name, 'exit_code' => $name === $failed ? $exitCode : 0],
        ['build', 'tests', 'deploy']
    );
    $json = json_encode(['jobs' => $jobs], JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR);
    $log = "INFO [runner] checkout complete\nINFO [runner] dependencies restored\n"
        . "$firstError\nWARN [runner] collecting artifacts\n$secondError\n";
    $selected = trim(runTool('h0-jq', ['-r', FILTER], $json . "\n"));
    if ($selected !== $failed) {
        throw new RuntimeException('Unexpected job selection');
    }
    $lines = rtrim(runTool('h0-grep', ['-Fn', "ERROR [$selected]"], $log), "\r\n");
    if ($lines !== "3:$firstError\n5:$secondError") {
        throw new RuntimeException('Unexpected log matches');
    }
    $markdown = "# CI incident report\n\nFailed job: `$selected` (exit $exitCode)\n\n"
        . "## Error lines\n\n```text\n$lines\n```\n";
    // The signed input exercises the released h0-md regression fix on each run.
    $html = runTool('h0-md', [], "\xEF\xBB\xBF" . $markdown);
    if (!str_starts_with($html, "<h1>CI incident report</h1>\n")) {
        throw new RuntimeException('Report heading was not rendered');
    }
    echo json_encode(compact('id', 'json', 'log', 'selected', 'lines', 'markdown', 'html'), JSON_THROW_ON_ERROR);
} catch (Throwable $error) {
    error_log('H0 CI demo: ' . $error->getMessage());
    fail(503);
}
