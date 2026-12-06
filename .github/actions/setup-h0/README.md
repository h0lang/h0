# Set up H0 in GitHub Actions

This composite action installs a released H0 compiler on Linux x64 and Windows x64 runners and adds its directory to PATH for subsequent steps. It checks the archive against a SHA-256 digest stored in the action revision. The supported toolchain release is `v0.1.1`. This action revision pins the 2026-12-05 native r3 archives for both platforms. R3 preserves the native check diagnostic and exit status when `h0 build` or `h0 run` fails; it is a packaging revision of the same toolchain release. Windows and Linux archives retain the `h0/` installation layout.

```yaml
steps:
  - uses: actions/checkout@v4
  - name: Set up H0
    uses: h0lang/h0/.github/actions/setup-h0@main
    with:
      version: v0.1.1
  - name: Check H0 source
    run: h0 check src/main.h0
```

Replace `src/main.h0` with your source file. For reproducible workflows, pin the action ref to a full commit SHA. The toolchain version and the Git ref holding the action can be pinned independently.
