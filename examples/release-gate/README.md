# H0 Release Gate

[Open the live demo](https://hae.so/project-h0/release-gate/). Flip one byte in the sample release manifest and compare the result with its original checksum. The local-file mode processes up to 128 MiB and accepts a separately recorded eight-digit CRC-32.

`integrity.h0` calls the CRC-32/ISO-HDLC routine in the standard H0 byte module. The browser builds the exact reachable C definitions emitted by H0, plus a small C adapter for a 64 KiB transfer buffer. JavaScript reads the file and renders the result. CRC-32 detects accidental changes. Authenticity requires a separately verified signature.

## Rebuild

From this directory, build with Clang and Wasm LLD and Python 3. The published build used Clang and LLD 22.1.3. Use Node.js 22.15 or newer to run the independent zlib check.

```sh
sh build.sh ./build
node verify.mjs ./build/integrity.wasm
```

Open `build/index.html`. The page embeds the Wasm module and the sample bytes and runs from a local file. `build/release-gate-source.zip` includes the rebuilt page, module, and source. The public 363-byte Wasm module has SHA-256 `4c8f0a4c83baafc5b82430b9958ba59825f772d58c087f27ea50e9d024c27397`.

The Wasm build starts from the included `generated-crc.c`. Regenerating that file requires the legacy H0 0.0.148 Python compiler and its bundled standard modules.

```sh
python3 /path/to/legacy/h0.py emit-c integrity.h0 --library -o emitted.c
python3 extract.py emitted.c generated-crc.c
```
