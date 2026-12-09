# Set up H0 in GitHub Actions

This composite action installs a released H0 compiler on Linux x64 and Windows x64 runners and adds its directory to PATH for subsequent steps. It checks the archive against a SHA-256 digest stored in the action revision. The supported toolchain release is `v0.1.1`. This action revision pins the 2026-12-09 native r4 archives for both platforms. R4 makes native `check` reject invalid options and missing operands consistently, using exact option and target spellings. It is a packaging revision of the same toolchain release. The [verification record](https://github.com/h0lang/h0/releases/download/v0.1.1/h0-native-r4-verification-2026-12-09.json) binds both archives to merged source and native/package CI. Windows and Linux archives retain the `h0/` installation layout.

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
