"""Prepared, not yet executed: deterministic H0 tools through Dagger's core API."""
from pathlib import Path
import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
import re
import sys
import tempfile

HERE = Path(__file__).resolve().parent
SDK_VERSION = '0.21.12'


def require(value, message):
    if not value:
        raise RuntimeError(message)


def image_reference(value):
    require(re.fullmatch(r'ghcr\.io/h0lang/[a-z0-9._/-]+@sha256:[0-9a-f]{64}', value) is not None,
            'Supply a verified public H0 image digest, not a mutable tag')
    return value


async def exercise(image, destination, report):
    import dagger

    require(importlib.metadata.version('dagger-io') == SDK_VERSION, 'Unexpected SDK version')
    require(os.environ.get('DO_NOT_TRACK') == '1', 'Set DO_NOT_TRACK=1 before startup')
    require(os.environ.get('OTEL_SDK_DISABLED') == 'true', 'Set OTEL_SDK_DISABLED=true before startup')
    require(Path(os.environ.get('_EXPERIMENTAL_DAGGER_CLI_BIN', '')).is_file(), 'Supply the verified pinned CLI path')
    for key in ('DAGGER_CLOUD_TOKEN', 'DAGGER_SESSION_TOKEN', 'DAGGER_SESSION_PORT',
                'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OTEL_EXPORTER_OTLP_ENDPOINT',
                'OTEL_EXPORTER_OTLP_TRACES_ENDPOINT'):
        require(not os.environ.get(key), 'Do not inherit credentials or remote session/exporter settings: ' + key)
    fixture = (HERE / 'fixtures/ci.json').read_bytes()
    source = json.loads(fixture)
    expected_names = ''.join(job['name'] + '\n' for job in source['jobs'] if job['exit_code'] != 0)
    require(expected_names == 'tests\n', 'Unexpected public fixture')
    # A new empty workdir avoids loading a host project or .git configuration.
    with tempfile.TemporaryDirectory(prefix='empty-dagger-work-', dir=destination) as work:
        config = dagger.Config(workdir=work, load_workspace_modules=False, log_output=sys.stderr,
                               timeout=dagger.Timeout(120, connect=30),
                               retry=dagger.Retry(connect=False, execute=False))
        async with dagger.Connection(config) as client:
            report['engine_version'] = await client.version()
            require(report['engine_version'].lstrip('v') == SDK_VERSION, 'Unexpected engine version')
            base = client.container(platform=dagger.Platform('linux/amd64')).from_(image)
            report['requested_platform'] = str(await base.platform())
            require(report['requested_platform'] == 'linux/amd64', 'Wrong selected platform')
            jq_args = ['h0-jq', '-r', '.jobs[] | select(.exit_code != 0) | .name', '/fixture/ci.json']
            selected = base.with_new_file('/fixture/ci.json', fixture.decode('utf-8')).with_exec(jq_args, use_entrypoint=False)
            names = await selected.stdout()
            jq_stderr = await selected.stderr()
            require(names == expected_names and jq_stderr == '', 'jq output differs from Python reference')
            (destination / 'failed-jobs.txt').write_bytes(names.encode('utf-8'))
            markdown = '# CI report\n\nFailed jobs: ' + names.rstrip('\n') + '\n'
            require(markdown == (HERE / 'fixtures/expected.md').read_text('utf-8'), 'Markdown handoff differs')
            md_args = ['h0-md', '/fixture/report.md']
            rendered = base.with_new_file('/fixture/report.md', markdown).with_exec(md_args, use_entrypoint=False)
            html = await rendered.stdout()
            md_stderr = await rendered.stderr()
            expected_html = (HERE / 'fixtures/expected.html').read_bytes()
            require(html.encode('utf-8') == expected_html and md_stderr == '', 'HTML differs from exact golden fixture')
            (destination / 'report.md').write_bytes(markdown.encode('utf-8'))
            (destination / 'report.html').write_bytes(html.encode('utf-8'))
            report['positive_commands'] = [jq_args, md_args]
            report['jq_stdout'] = names
            report['html_sha256'] = hashlib.sha256(expected_html).hexdigest()
            report['exact_positive_checks'] = 4  # jq stdout/stderr, md stdout/stderr
            # Default SUCCESS expectation must propagate an actual tool failure.
            negative_args = ['h0-jq', '.[', '/fixture/ci.json']
            try:
                await base.with_new_file('/fixture/ci.json', fixture.decode('utf-8')).with_exec(
                    negative_args, use_entrypoint=False).stdout()
            except dagger.ExecError as error:
                require(type(error.exit_code) is int and error.exit_code != 0, 'Missing nonzero exit')
                require(error.command == negative_args, 'Unexpected command failed')
                report['expected_invalid_filter'] = dict(command=error.command, exit=error.exit_code,
                                                        stdout=error.stdout, stderr=error.stderr,
                                                        propagated_as='dagger.ExecError')
            else:
                raise RuntimeError('Invalid jq filter unexpectedly succeeded')
    # Connection and owned temporary directory have now exited successfully.
    report['connection_context_exited'] = True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--image', default=os.environ.get('H0_TOOLS_IMAGE', ''), type=image_reference)
    parser.add_argument('--output', type=Path, required=True, help='New nonexistent output directory')
    args = parser.parse_args()
    image = image_reference(args.image)
    output = args.output.resolve()
    require(not output.exists(), 'Refuse stale results: use a new output directory')
    output.mkdir(parents=True)
    report = dict(passed=False, sdk_version=SDK_VERSION, image=image, model_calls=0,
                  scope='Static public JSON -> jq -> Markdown -> HTML; not a benchmark or adoption claim',
                  source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  fixture_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in sorted((HERE / 'fixtures').iterdir()) if p.is_file()})
    try:
        asyncio.run(asyncio.wait_for(exercise(image, output, report), timeout=600))
        report['passed'] = True
    except BaseException as error:
        report['failure'] = dict(type=type(error).__name__, message=str(error))
        # Preserve unexpected command failures as well as the expected negative.
        if all(hasattr(error, key) for key in ('command', 'exit_code', 'stdout', 'stderr')):
            report['failure']['command_error'] = dict(command=error.command,
                exit=error.exit_code, stdout=error.stdout, stderr=error.stderr)
        raise
    finally:
        (output / 'result.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
