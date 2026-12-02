(() => {
    "use strict";
    const wasmBase64 = "__WASM_BASE64__";
    const labels = {
        en: {
            intro: "Compare two text inputs with the byte-processing kernels from H0’s published benchmark. Your browser runs the WebAssembly module locally.",
            left: "Text A", right: "Text B", run: "Run H0", reset: "Reset example",
            sumLeft: "Byte sum A", sumRight: "Byte sum B", sad: "Sum of absolute differences",
            method: "Inputs use UTF-8 and can be up to 4,096 bytes each. The difference sum compares byte pairs up to the shorter input’s length.",
            source: "H0 source", download: "Download source and build files",
            build: "We built these two kernels into a 734-byte WebAssembly module using H0’s legacy C emitter and Clang. The benchmark on the main site uses native x64 binaries.",
            loading: "Loading H0…", edited: "Input changed. Run H0 to update the results.",
            failed: "The WebAssembly module could not run in this browser.",
            tooLong: "Each input must fit in 4,096 UTF-8 bytes.",
            compared: (a, b) => `A: ${a} bytes. B: ${b} bytes. ${Math.min(a, b)} pairs compared.`,
        },
        ko: {
            intro: "H0가 공개한 벤치마크의 바이트 처리 함수 두 개로 텍스트를 비교합니다. WebAssembly 모듈은 브라우저에서 직접 실행됩니다.",
            left: "텍스트 A", right: "텍스트 B", run: "H0 실행", reset: "예제 초기화",
            sumLeft: "A의 바이트 합", sumRight: "B의 바이트 합", sad: "바이트 차이의 절댓값 합",
            method: "입력은 UTF-8 기준 각각 최대 4,096바이트입니다. 두 입력의 바이트 차이는 짧은 쪽 길이까지만 계산합니다.",
            source: "H0 소스", download: "소스와 빌드 파일 다운로드",
            build: "H0의 기존 C 출력기와 Clang으로 두 함수를 734바이트 WebAssembly 모듈로 빌드했습니다. 공식 사이트의 벤치마크는 네이티브 x64 바이너리로 측정했습니다.",
            loading: "H0를 불러오는 중입니다.", edited: "입력이 변경됐습니다. H0를 실행해 결과를 갱신하세요.",
            failed: "이 브라우저에서 WebAssembly 모듈을 실행하지 못했습니다.",
            tooLong: "입력은 각각 UTF-8 기준 4,096바이트 이하여야 합니다.",
            compared: (a, b) => `A ${a}바이트, B ${b}바이트. ${Math.min(a, b)}쌍을 비교했습니다.`,
        },
    };
    const left = document.querySelector("#left");
    const right = document.querySelector("#right");
    const runButton = document.querySelector("#run");
    const resetButton = document.querySelector("#reset");
    const languageButton = document.querySelector("#language");
    const feedback = document.querySelector("#feedback");
    const outputs = ["#sum-left", "#sum-right", "#sad"].map(selector => document.querySelector(selector));
    const encoder = new TextEncoder();
    const requestedLanguage = new URLSearchParams(location.search).get("lang");
    let language = requestedLanguage === "en" || requestedLanguage === "ko"
        ? requestedLanguage : navigator.language.toLowerCase().startsWith("ko") ? "ko" : "en";
    let kernel;
    let status = "loading";
    let lengths = [0, 0];

    function showStatus() {
        const message = labels[language][status];
        feedback.textContent = typeof message === "function" ? message(...lengths) : message;
    }

    function applyLanguage() {
        document.documentElement.lang = language;
        document.querySelectorAll("[data-label]").forEach(element => {
            element.textContent = labels[language][element.dataset.label];
        });
        languageButton.lang = language === "en" ? "ko" : "en";
        languageButton.textContent = language === "en" ? "한국어" : "English";
        document.querySelector("#demo").setAttribute("aria-label", labels[language].run);
        showStatus();
    }

    function clearOutputs() {
        outputs.forEach(output => { output.value = "—"; });
    }

    function run() {
        const a = encoder.encode(left.value);
        const b = encoder.encode(right.value);
        const capacity = kernel.demo_capacity();
        if (a.length > capacity || b.length > capacity) {
            clearOutputs();
            status = "tooLong";
            showStatus();
            return;
        }
        const memory = new Uint8Array(kernel.memory.buffer);
        memory.set(a, kernel.demo_buffer(0));
        memory.set(b, kernel.demo_buffer(1));
        outputs[0].value = String(kernel.demo_sum(0, a.length));
        outputs[1].value = String(kernel.demo_sum(1, b.length));
        outputs[2].value = String(kernel.demo_sad(a.length, b.length));
        lengths = [a.length, b.length];
        status = "compared";
        showStatus();
    }

    function markEdited() {
        if (!kernel) return;
        clearOutputs();
        status = "edited";
        showStatus();
    }

    left.addEventListener("input", markEdited);
    right.addEventListener("input", markEdited);
    languageButton.addEventListener("click", () => {
        language = language === "en" ? "ko" : "en";
        applyLanguage();
    });
    runButton.addEventListener("click", run);
    resetButton.addEventListener("click", () => {
        left.value = left.defaultValue;
        right.value = right.defaultValue;
        run();
    });
    applyLanguage();

    (async () => {
        try {
            const wasm = Uint8Array.from(atob(wasmBase64), step => step.charCodeAt(0));
            const result = await WebAssembly.instantiate(wasm);
            kernel = result.instance.exports;
            run();
            runButton.disabled = false;
            resetButton.disabled = false;
        } catch {
            kernel = undefined;
            clearOutputs();
            status = "failed";
            showStatus();
        }
    })();
})();
