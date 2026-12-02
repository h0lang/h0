import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

const wasm = readFileSync(process.argv[2] ?? new URL("kernels.wasm", import.meta.url));
assert.equal(wasm.length, 734);
assert.equal(createHash("sha256").update(wasm).digest("hex"),
    "ea158984e24a1c411d163d65018c20a242b6f8faf7986e008e647f068e8eba54");
const { module, instance } = await WebAssembly.instantiate(wasm);
assert.deepEqual(WebAssembly.Module.imports(module), []);
const api = instance.exports;
assert.equal(api.demo_capacity(), 4096);
const memory = new Uint8Array(api.memory.buffer);
const encoder = new TextEncoder();

function verify(a, b) {
    const sum = bytes => BigInt(bytes.reduce((value, byte) => value + byte, 0));
    const sad = a.subarray(0, b.length).reduce((value, byte, index) => value + Math.abs(byte - b[index]), 0);
    memory.set(a, api.demo_buffer(0));
    memory.set(b, api.demo_buffer(1));
    assert.equal(api.demo_sum(0, a.length), sum(a));
    assert.equal(api.demo_sum(1, b.length), sum(b));
    assert.equal(api.demo_sad(a.length, b.length), BigInt(sad));
}

let state = 0x1ac0de;
const next = () => (state = (Math.imul(state, 1664525) + 1013904223) >>> 0);
const make = length => Uint8Array.from({ length }, () => next() >>> 24);
const fixed = [0, 1, 15, 16, 17, 31, 32, 33, 4095, 4096];
for (const a of fixed) for (const b of fixed) verify(make(a), make(b));
for (let i = 0; i < 100; i++) verify(make(next() % 4097), make(next() % 4097));
verify(encoder.encode("build: passed\ntests: passed"), encoder.encode("build: passed\ntests: failed"));
verify(encoder.encode("한글 🚀"), encoder.encode("한글 🌙"));
assert.throws(() => api.demo_buffer(2), WebAssembly.RuntimeError);
assert.throws(() => api.demo_sum(0, 4097), WebAssembly.RuntimeError);
assert.throws(() => api.demo_sad(1, 4097), WebAssembly.RuntimeError);
console.log("202 byte comparisons, 3 bounds traps, 0 imports");
