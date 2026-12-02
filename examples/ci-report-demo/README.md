# Reproduce the live CI incident demo

The [hosted demo](https://hae.so/project-h0/ci-demo/) feeds three sample CI failures through the same Linux x64 release binaries: `h0-jq` v0.2.0, `h0-grep` v0.1.1, and `h0-md` v0.1.2. The binaries total 515,728 bytes. PHP and the web assets are separate.

On Linux x64, install PHP CLI 8.1 or later, curl, and the usual shell tools, including `sha256sum` and `/usr/bin/timeout` with `-k` support. From the root of the H0 repository, run:

```sh
cd examples/ci-report-demo
sh ./prepare-tools.sh
php -S 127.0.0.1:8080 -t web
```

If your distribution uses a versioned PHP command, substitute it for `php`.

Open [the local demo](http://127.0.0.1:8080/) and choose a test, build, or deployment failure. The default input shows an API test returning 503. The report names `tests` as the failed job and shows log lines 3 and 5. The report renderer receives the generated Markdown with a leading UTF-8 signature so every run exercises the [actual h0-md regression fix](https://github.com/h0lang/h0-md/pull/3).

```sh
curl --fail 'http://127.0.0.1:8080/run.php?case=tests'
```

The response includes the original JSON and log, the output of the job and log filters, and the rendered HTML. This runner executes three fixed fixtures, verifies each release binary against its SHA-256 digest before execution, and limits each process to one second before sending the timeout signal. `bin/` sits outside the document root, `web/`. The PHP development server is intended for local use.
