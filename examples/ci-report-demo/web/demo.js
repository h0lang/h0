const korean = {
    brand: "실행 데모",
    local: "로컬에서 실행",
    title: "CI가 실패했다.\n장애 보고서를 만든다.",
    intro: "CI 장애를 고르면 공개된 H0 도구 세 개가 실패한 작업을 찾고, 관련 로그를 추려 보고서를 만듭니다.",
    bytes: "Linux x64 실행 파일 3개 합계",
    release: "공개 릴리스 빌드",
    where: "요청마다 서버에서 직접 실행",
    scenario: "예제 CI 장애",
    tests: "API 테스트에서 503 응답",
    build: "릴리스 빌드 링크 실패",
    deploy: "배포 상태 확인 시간 초과",
    run: "파이프라인 실행 ↗",
    loading: "릴리스 바이너리를 실행하는 중…",
    success: "H0 도구 3개 실행 완료",
    error: "지금은 실행할 수 없습니다. 다시 시도해 주세요.",
    jq: "실패한 작업 찾기",
    json: "입력 JSON 보기",
    grep: "해당 작업의 오류 로그 추출",
    log: "CI 로그 원본 보기",
    md: "장애 보고서 렌더링",
    markdown: "생성한 Markdown 보기",
    report: "생성된 보고서",
    evidence: "보고서 렌더러는 어떻게 개선됐나",
    fix: "매번 h0-md에 UTF-8 서명이 붙은 파일을 전달합니다. AI 에이전트가 이 서명 때문에 보고서 제목이 평문으로 출력되던 버그를 고쳤습니다. 별도 AI 리뷰어가 예외 사례를 발견했고, 수정본은 Windows와 Linux 검사를 통과한 뒤 자동 병합됐습니다.",
    replay: "수정 전후 바이너리 실행 ↗",
    patch: "변경 코드와 테스트 보기 ↗",
    merge: "자동 병합 기록 보기 ↗",
};

const english = {
    loading: "Running the release binaries…",
    success: "All three H0 tools completed",
    error: "The pipeline could not run. Try again.",
};
const localized = [...document.querySelectorAll("[data-i]")]
    .map(node => [node, node.textContent.trim()]);
const option = document.querySelector("#incident");
const run = document.querySelector("#run");
const status = document.querySelector("#status");
const report = document.querySelector("#report");
const language = document.querySelector("#language");
const locale = new URLSearchParams(location.search).get("lang");
let isKorean = locale ? locale === "ko" : navigator.language.startsWith("ko");

function showStatus(state) {
    status.dataset.state = state;
    status.textContent = (isKorean ? korean : english)[state];
}

function setLanguage() {
    document.documentElement.lang = isKorean ? "ko" : "en";
    document.title = isKorean ? "H0 실행 데모 | CI 장애 보고서" : "H0 Live Demo | CI incident report";
    language.textContent = isKorean ? "English" : "한국어";
    language.lang = isKorean ? "en" : "ko";
    for (const [node, text] of localized) {
        node.textContent = isKorean ? korean[node.dataset.i] : text;
    }
    report.title = isKorean ? korean.report : "Generated report";
    showStatus(status.dataset.state);
}

function showOutput(data) {
    for (const [element, field, fallback] of [
        ["job", "selected", "—"],
        ["matches", "lines", "—"],
        ["json-source", "json", ""],
        ["log-source", "log", ""],
        ["markdown-source", "markdown", ""],
    ]) {
        document.getElementById(element).textContent = data?.[field] ?? fallback;
    }
    report.hidden = !data;
    report.srcdoc = data ? `<!doctype html><html lang="en"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'">
<style>body{margin:17px;color:#22241f;font:15px/1.5 system-ui,sans-serif}h1{font-size:25px;line-height:1.12;margin:0 0 12px}h2{font-size:15px;margin:13px 0 6px}p{margin:0}pre{padding:8px;background:#e2e3da;border-radius:5px;font-size:12px;white-space:pre-wrap;overflow-wrap:anywhere;margin:0}code{font-family:ui-monospace,monospace}</style>${data.html}</html>` : "";
}

async function execute() {
    const id = option.value;
    run.disabled = true;
    option.disabled = true;
    showOutput(null);
    showStatus("loading");
    try {
        const response = await fetch(`run.php?case=${encodeURIComponent(id)}`, {
            cache: "no-store",
            signal: AbortSignal.timeout(8000),
        });
        if (!response.ok) throw new Error("Pipeline failed");
        const data = await response.json();
        if (data.id !== id || typeof data.html !== "string") throw new Error("Invalid reply");
        showOutput(data);
        showStatus("success");
    } catch {
        showStatus("error");
    } finally {
        run.disabled = false;
        option.disabled = false;
    }
}

language.addEventListener("click", () => {
    isKorean = !isKorean;
    setLanguage();
});
run.addEventListener("click", execute);
option.addEventListener("change", execute);
setLanguage();
execute();
