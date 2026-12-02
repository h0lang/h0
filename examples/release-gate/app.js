"use strict";
const byId = id => document.getElementById(id);
const decode = value => Uint8Array.from(atob(value), char => char.charCodeAt(0));
const sample = decode("__SAMPLE__");
const sampleExpected = "__EXPECTED__";
const sampleText = new TextDecoder().decode(sample);
const editOffset = sampleText.indexOf('"stable"') + 1;
const fileLimit = 128 * 1024 * 1024;
const chunkSize = 65536;
const copy = {
  en: {
    ready: ["Ready to verify", "Choose a file and enter its recorded checksum."],
    pass: ["PASS — Checksum matches", "The file matches the recorded CRC-32."],
    block: ["BLOCK — Checksum mismatch", "The file's CRC-32 differs from the recorded value."],
    busy: ["Checking file", "H0 is processing the file on this device."],
    big: ["File exceeds the limit", "Choose a file up to 128 MiB."],
    fail: ["Verification unavailable", "The browser could not run the checker or read this file."],
    flip: "Flip one byte",
    restore: "Restore original byte",
  },
  ko: {
    ready: ["검사 대기", "파일을 선택하고 기준 체크섬을 입력하세요."],
    pass: ["통과 — 체크섬 일치", "파일의 CRC-32가 기준값과 같습니다."],
    block: ["차단 — 체크섬 불일치", "파일의 CRC-32가 기준값과 다릅니다."],
    busy: ["파일 검사 중", "H0가 이 기기에서 파일을 검사하고 있습니다."],
    big: ["파일 크기 초과", "최대 128 MiB까지 검사할 수 있습니다."],
    fail: ["검사 실패", "브라우저에서 검사기를 실행하거나 파일을 읽을 수 없습니다."],
    flip: "한 바이트 바꾸기",
    restore: "원래 바이트 복원",
  },
};
const labels = [...document.querySelectorAll("[data-ko]")].map(node => [node, node.textContent]);
let lang = navigator.language.toLowerCase().startsWith("ko") ? "ko" : "en";
let crc;
let mode = "sample";
let edited = false;
let generation = 0;
let output;

function showOutput() {
  if (!output) return;
  const { key, expected, actual } = output;
  const [verdict, reason] = copy[lang][key];
  const state = { big: "error", fail: "error" }[key] || key;
  byId("result").dataset.state = state;
  byId("verdict").textContent = verdict;
  byId("reason").textContent = reason;
  byId("expected").textContent = expected;
  byId("actual").textContent = actual;
}

function result(key, expected = "—", actual = "—") {
  output = { key, expected, actual };
  showOutput();
}

function updateLanguage() {
  document.documentElement.lang = lang;
  for (const [node, english] of labels) node.textContent = lang === "ko" ? node.dataset.ko : english;
  byId("language").textContent = lang === "ko" ? "English" : "한국어";
  byId("language").lang = lang === "ko" ? "en" : "ko";
  byId("toggle").textContent = edited ? copy[lang].restore : copy[lang].flip;
  showOutput();
}

function hex(value) {
  return value.toString(16).toUpperCase().padStart(8, "0");
}

function compare(expected, value) {
  const actual = hex(value);
  result(actual === expected ? "pass" : "block", expected, actual);
}

function revealVerdict() {
  const verdict = byId("verdict");
  if (verdict.getBoundingClientRect().bottom > window.innerHeight) {
    verdict.scrollIntoView({ block: "nearest" });
  }
}

function showSample() {
  const preview = byId("preview");
  if (edited) {
    const mark = document.createElement("mark");
    mark.textContent = "S";
    preview.replaceChildren(sampleText.slice(0, editOffset), mark, sampleText.slice(editOffset + 1));
  } else {
    preview.textContent = sampleText;
  }
  byId("toggle").textContent = edited ? copy[lang].restore : copy[lang].flip;
  if (crc) {
    const bytes = sample.slice();
    if (edited) bytes[editOffset] = 0x53;
    compare(sampleExpected, crc(bytes, 0));
  }
}

function switchMode(next) {
  if (mode === next) return;
  ++generation;
  mode = next;
  const useSample = mode === "sample";
  byId("sample-mode").setAttribute("aria-pressed", String(useSample));
  byId("file-mode").setAttribute("aria-pressed", String(!useSample));
  byId("sample-panel").hidden = !useSample;
  byId("file-panel").hidden = useSample;
  byId("verify").disabled = !crc;
  if (!crc) return;
  if (useSample) showSample();
  else result("ready");
}

async function verifyFile(event) {
  event.preventDefault();
  const file = byId("file").files[0];
  if (!file || !crc) return;
  if (file.size > fileLimit) {
    result("big");
    revealVerdict();
    return;
  }
  const expected = byId("checksum").value.toUpperCase();
  const current = ++generation;
  byId("verify").disabled = true;
  result("busy", expected);
  let value = 0;
  try {
    for (let offset = 0; offset < file.size; offset += chunkSize) {
      const bytes = new Uint8Array(await file.slice(offset, offset + chunkSize).arrayBuffer());
      if (current !== generation) return;
      value = crc(bytes, value);
    }
    compare(expected, value);
    revealVerdict();
  } catch {
    if (current === generation) {
      result("fail", expected);
      revealVerdict();
    }
  } finally {
    if (current === generation) byId("verify").disabled = false;
  }
}

byId("sample-mode").addEventListener("click", () => switchMode("sample"));
byId("file-mode").addEventListener("click", () => switchMode("file"));
byId("language").addEventListener("click", () => {
  lang = lang === "ko" ? "en" : "ko";
  updateLanguage();
});
byId("toggle").addEventListener("click", () => {
  edited = !edited;
  showSample();
  revealVerdict();
});
byId("file-panel").addEventListener("submit", verifyFile);
byId("file-panel").addEventListener("input", () => {
  ++generation;
  byId("verify").disabled = !crc;
  if (crc) result("ready");
});
updateLanguage();
showSample();
WebAssembly.instantiate(decode("__WASM__")).then(({ instance }) => {
  const { memory, input_buffer, crc32_chunk } = instance.exports;
  const buffer = new Uint8Array(memory.buffer, input_buffer(), chunkSize);
  crc = (bytes, prior) => {
    buffer.set(bytes);
    return crc32_chunk(bytes.length, prior) >>> 0;
  };
  byId("verify").disabled = false;
  byId("toggle").disabled = false;
  if (mode === "sample") showSample();
  else result("ready");
}).catch(() => result("fail"));
