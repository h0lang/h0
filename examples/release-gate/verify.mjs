import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { crc32 } from "node:zlib";

const modulePath = process.argv[2];
assert.ok(modulePath, "Usage: node verify.mjs PATH_TO_INTEGRITY_WASM");
const wasm = await WebAssembly.compile(readFileSync(modulePath));
assert.deepEqual(WebAssembly.Module.imports(wasm), []);
const { exports } = await WebAssembly.instantiate(wasm);
const chunkSize = 65536;
const buffer = new Uint8Array(exports.memory.buffer, exports.input_buffer(), chunkSize);
function run(input) {
  let checksum = 0;
  for (let i = 0; i < input.length; i += chunkSize) {
    const chunk = input.subarray(i, i + chunkSize);
    buffer.set(chunk);
    checksum = exports.crc32_chunk(chunk.length, checksum) >>> 0;
  }
  return checksum;
}
const sample = readFileSync(new URL("sample.json", import.meta.url));
const changed = Buffer.from(sample);
changed[changed.indexOf('"stable"') + 1] = 0x53;
const binary = Buffer.from(Array.from({ length: 200000 }, (_, i) => (i ^ (i >> 8) ^ (i >> 15)) & 255));
const cases = [
  Buffer.alloc(0), Buffer.from("123456789"), Buffer.from("한글"), sample, changed,
  binary.subarray(0, 65535), binary.subarray(0, 65536), binary.subarray(0, 65537), binary,
];
for (const bytes of cases) assert.equal(run(bytes), crc32(bytes));
assert.equal(exports.crc32_chunk(0, 123), 123);
assert.equal(run(Buffer.from("123456789")), 0xCBF43926);
assert.notEqual(run(sample), run(changed));
assert.throws(() => exports.crc32_chunk(65537, 0), WebAssembly.RuntimeError);
console.log("Verified 9 CRC inputs, streaming boundary, 0 Wasm imports and bounds trap.");
