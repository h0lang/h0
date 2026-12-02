const korean = {
    pull: "풀 리퀘스트 보기",
    regression: "Markdown 회귀 수정",
    title: "릴리스 노트에서 제목이 사라졌다.",
    intro: "UTF-8 서명이 붙은 Markdown에서 h0-md가 제목을 문단으로 처리했습니다. AI 에이전트가 오류를 재현하고 H0 소스를 고친 뒤 회귀 테스트를 제출했습니다.",
    jump: "수정 결과 확인 ↓",
    verify: "실제 바이너리 비교",
    instructions: "테스트 입력을 고르면 같은 Markdown을 수정 전후 Linux x64 빌드에 전달합니다.",
    run: "두 빌드 실행",
    fixture: "테스트 입력",
    release: "UTF-8 서명이 있는 릴리스 노트",
    plain: "같은 릴리스 노트에서 서명 제거",
    signature: "UTF-8 서명만 있는 파일",
    interior: "문단 안에 U+FEFF가 있는 파일",
    waiting: "네이티브 빌드를 실행하고 있습니다…",
    before: "수정 전",
    after: "수정 후",
    "before-view": "수정 전 렌더링",
    "after-view": "수정 후 렌더링",
    html: "HTML 출력",
    input: "입력과 예상 HTML 보기",
    evidence: "GitHub에서 수정 과정 따라가기",
    solution: "입력 맨 앞에 UTF-8 서명 전체가 있을 때 한 번만 제거합니다. 문서 안의 문자는 그대로 렌더러에 전달합니다.",
    first: "첫 수정이 예외 사례를 놓쳤습니다.",
    "first-description": "UTF-8 서명만 들어 있는 파일은 여전히 문단으로 렌더링됐습니다.",
    fix: "후속 수정 보기",
    validated: "별도 AI 리뷰어가 수정본을 승인했습니다.",
    "validated-description": "실제로 병합한 커밋을 대상으로 Windows와 Linux 필수 검사를 통과했습니다.",
    verdict: "리뷰 판정 보기",
    tests: "CI 실행 보기",
    patch: "H0 소스와 테스트",
    "patch-description": "변경된 코드와 추가된 회귀 테스트를 확인할 수 있습니다.",
    review: "자동 병합 기록",
    "review-description": "검증을 거쳐 main에 반영된 커밋을 확인할 수 있습니다.",
};

const copy = new Map(
    [...document.querySelectorAll("[data-copy]")].map(node => [node, node.textContent])
);
const fixture = document.querySelector("#fixture");
const run = document.querySelector("#run");
const status = document.querySelector("#status");
const language = document.querySelector("#language");
const frames = {
    before: document.querySelector("#before-view"),
    after: document.querySelector("#after-view"),
};
let koreanMode = new URLSearchParams(location.search).get("lang") === "ko"
    || (!new URLSearchParams(location.search).has("lang") && navigator.language.startsWith("ko"));
let result = { kind: "waiting" };

function report() {
    const messages = koreanMode
        ? {
            waiting: "네이티브 빌드를 실행하고 있습니다…",
            fixed: "수정 전 빌드는 예상 HTML과 다르고, 수정 후 빌드는 정확히 일치합니다.",
            unchanged: "수정 전후 빌드가 모두 예상 HTML과 정확히 일치합니다.",
            mismatch: "실행했으나 수정 후 빌드가 예상 HTML과 일치하지 않습니다.",
            error: "지금은 네이티브 빌드를 실행할 수 없습니다. 다시 실행하거나 GitHub 기록을 확인하세요.",
        }
        : {
            waiting: "Running both native builds…",
            fixed: "The original output differed. The fixed build matches the expected HTML byte for byte.",
            unchanged: "Both builds match the expected HTML byte for byte.",
            mismatch: "The fixed build ran, but its output differs from the expected HTML.",
            error: "The native runner is unavailable. Try again or open the GitHub evidence below.",
        };
    status.textContent = messages[result.kind];
    status.dataset.result = result.kind === "fixed" || result.kind === "unchanged"
        ? "live" : result.kind === "mismatch" ? "error" : result.kind;
}

function setLanguage() {
    document.documentElement.lang = koreanMode ? "ko" : "en";
    language.textContent = koreanMode ? "English" : "한국어";
    language.lang = koreanMode ? "en" : "ko";
    for (const [node, english] of copy) {
        node.textContent = koreanMode ? (korean[node.dataset.copy] || english) : english;
    }
    frames.before.title = koreanMode ? korean["before-view"] : "Output before the fix";
    frames.after.title = koreanMode ? korean["after-view"] : "Output after the fix";
    report();
}

function render(stage, html) {
    document.querySelector(`#${stage}-source`).textContent = html || "(empty)";
    frames[stage].srcdoc = `<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>body{margin:15px 13px;color:#241c31;font:17px Georgia,serif} h1{font-size:30px;margin:0 0 12px} p{margin:0 0 10px}</style>${html}`;
}

async function replay() {
    const id = fixture.value;
    run.disabled = true;
    fixture.disabled = true;
    result = { kind: "waiting" };
    report();
    try {
        const response = await fetch(`replay.php?fixture=${encodeURIComponent(id)}`, {
            cache: "no-store",
            signal: AbortSignal.timeout(6000),
        });
        if (!response.ok) throw new Error("Runner unavailable");
        const data = await response.json();
        if (data.fixture !== id || !data.head || !data.base) throw new Error("Invalid result");
        document.querySelector("#base").textContent = data.base.slice(0, 8);
        document.querySelector("#head").textContent = data.head.slice(0, 8);
        document.querySelector("#input-source").textContent = data.markdown;
        document.querySelector("#expected-source").textContent = data.expected || "(empty)";
        for (const stage of ["before", "after"]) render(stage, data[stage]);
        result = { kind: data.afterMatches ? (data.beforeMatches ? "unchanged" : "fixed") : "mismatch" };
    } catch {
        for (const stage of ["before", "after"]) render(stage, "");
        for (const id of ["base", "head", "input-source", "expected-source"]) {
            document.getElementById(id).textContent = "";
        }
        result = { kind: "error" };
    } finally {
        fixture.disabled = false;
        run.disabled = false;
        report();
    }
}

language.addEventListener("click", () => {
    koreanMode = !koreanMode;
    setLanguage();
});
run.addEventListener("click", replay);
fixture.addEventListener("change", replay);
setLanguage();
replay();
