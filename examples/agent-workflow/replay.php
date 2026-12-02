<?php
declare(strict_types=1);

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
header('X-Content-Type-Options: nosniff');

const BOM = "\xEF\xBB\xBF";
const BASE = '5a027c39b36b7835149747e8ed8a4a980371fe37';
const HEAD = '23003b8363f7e1481e87a0d6afe7c9a32289e211';
const BUILDS = [
    'before' => '6b858b79026602505b2355de87aad8162b292b376833a239fd858a947f2f53a4',
    'after' => '5f5f167cbb2858dc61f98ea21cd7c4b02e5011ec443b51935eb764835f0ad390',
];

function runFixture(string $binary, string $input, string $directory): string
{
    $process = proc_open(
        ['/usr/bin/timeout', '-k', '1s', '1s', $binary],
        [0 => ['pipe', 'r'], 1 => ['pipe', 'w'], 2 => ['file', '/dev/null', 'a']],
        $pipes,
        $directory,
        ['LANG' => 'C']
    );
    if (!is_resource($process)) {
        throw new RuntimeException('Unable to start the native build.');
    }
    fwrite($pipes[0], $input);
    fclose($pipes[0]);
    $output = stream_get_contents($pipes[1], 8193);
    fclose($pipes[1]);
    if (proc_close($process) !== 0 || $output === false || strlen($output) > 8192) {
        throw new RuntimeException('Native build failed to render the fixture.');
    }
    return $output;
}

$release = "# Release notes\n\nBuild **verified**.\n";
$heading = "<h1>Release notes</h1>\n<p>Build <strong>verified</strong>.</p>\n";
$cases = [
    'release' => [BOM . $release, $heading],
    'plain' => [$release, $heading],
    'signature' => [BOM, ''],
    'interior' => ["A" . BOM . "B\n", "<p>A" . BOM . "B</p>\n"],
];

if ($_SERVER['REQUEST_METHOD'] !== 'GET') {
    header('Allow: GET');
    http_response_code(405);
    echo '{"error":"Method not allowed."}';
    exit;
}
$query = $_SERVER['QUERY_STRING'] ?? '';
if (!preg_match('/\Afixture=([a-z]+)\z/', $query, $match) || !isset($cases[$match[1]])) {
    http_response_code(400);
    echo '{"error":"Unknown fixture."}';
    exit;
}
$id = $match[1];

try {
    $directory = '/home/bitnami/h0-workflow-23003b8';
    [$input, $expected] = $cases[$id];
    $outputs = [];
    foreach (BUILDS as $stage => $sha256) {
        $binary = $directory . '/' . $stage . '-linux';
        if (!is_executable($binary) || hash_file('sha256', $binary) !== $sha256) {
            throw new RuntimeException('Pinned build unavailable.');
        }
        $outputs[$stage] = runFixture($binary, $input, $directory);
    }
    echo json_encode([
        'fixture' => $id,
        'base' => BASE,
        'head' => HEAD,
        'markdown' => str_replace(BOM, '[EF BB BF]', $input),
        'expected' => $expected,
        'before' => $outputs['before'],
        'after' => $outputs['after'],
        'beforeMatches' => $outputs['before'] === $expected,
        'afterMatches' => $outputs['after'] === $expected,
    ], JSON_THROW_ON_ERROR);
} catch (Throwable $error) {
    http_response_code(503);
    echo '{"error":"Native replay unavailable."}';
}
