# H0 engineering demo

The [live demo](https://hae.so/project-h0/workflow-demo/) compares two Linux x64 builds of `h0-md`. Both receive the same selected fixture on stdin. The [source change and regression tests](https://github.com/h0lang/h0-md/pull/3/files) show how the Markdown CLI handles a leading UTF-8 signature.

The native runner accepts four fixture names. It only executes the two pinned builds, verifies their hashes, and applies a one-second timeout to each run. The output frames are sandboxed. The deployed page requires PHP and uses Linux x64 binaries stored outside the web root.

To reproduce locally, build `src/h0-md.h0` from [the original revision](https://github.com/h0lang/h0-md/tree/5a027c39b36b7835149747e8ed8a4a980371fe37) and [the fixed revision](https://github.com/h0lang/h0-md/tree/23003b8363f7e1481e87a0d6afe7c9a32289e211) with [this H0 compiler revision](https://github.com/h0lang/h0/tree/40773e91093de4433e61536b7ca5fa45a6f19289). From each respective checkout, use the native Linux `h0` wrapper and choose the corresponding output name.

```sh
/path/to/h0/h0 build src/h0-md.h0 -o /path/to/builds/before-linux
# From the fixed checkout
/path/to/h0/h0 build src/h0-md.h0 -o /path/to/builds/after-linux
```

Compare output with the same fixture using a POSIX shell.

```sh
printf '\357\273\277# Release notes\n\nBuild **verified**.\n' | /path/to/builds/before-linux
printf '\357\273\277# Release notes\n\nBuild **verified**.\n' | /path/to/builds/after-linux
```
