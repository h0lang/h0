# H0 Byte Lab

This benchmark example runs the H0 byte sum and absolute-difference kernels in WebAssembly. The rebuilt page compares UTF-8 inputs of up to 4,096 bytes each. For a live example of file verification, see the [H0 release file checker](../release-gate/).

## Rebuild the page

From this directory on Linux x64, run the following with Clang, LLD, and Python 3 available.

```sh
sh build.sh ./build
```

Open `build/index.html` locally. The WebAssembly module is embedded in the page, so it runs from a local file. The page's download link opens `build/source.zip`, which includes the module, source files, and license. To rebuild from the archive, extract it and run the same command from the extracted `h0-byte-lab` directory. The [original Byte Lab source archive](https://hae.so/project-h0/byte-lab/source.zip) is also available.

The published build used Clang and LLD 22.1.3. It produced a 734-byte module with SHA-256 `ea158984e24a1c411d163d65018c20a242b6f8faf7986e008e647f068e8eba54`. The rendered HTML SHA-256 was `16bae5bc44befc78e5fd3114c7b9bb6fc9be4033ef19eb4bd89a63a79b26765a`. Run the included verification with Node.js to check the module digest, results, and input bounds.

```sh
node verify-kernels.mjs ./build/kernels.wasm
```

`kernels.h0` contains the two functions in the [published benchmark](https://github.com/h0lang/h0#published-benchmark-examples). `generated-kernels.c` preserves their emitted C bodies and reachable scalar helpers from H0 0.0.148. `browser-abi.c` supplies the WebAssembly entry points and two bounded buffers. The public native compiler builds the project's native examples. This browser build starts from the checked-in C emitted by the legacy compiler.
