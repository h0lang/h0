# H0 에이전트 편집 실행본

이 폴더는 [소스 스냅숏](https://github.com/h0lang/h0/tree/5e05628630ab04f26907b0308373c3ea70ed8071)에서 만든 Windows 및 Linux x64 미리보기다. 네이티브 컴파일러는 Python 없이 실행된다. 터미널에서 압축을 푼 `h0` 폴더로 이동한다. Linux는 실행 권한을 보존하는 tar.gz를 사용한다.

## Windows PowerShell

```powershell
.\h0.cmd focus examples\agent-budget.h0 capacity
.\h0.cmd build examples\agent-traffic.h0 -o traffic.exe
.\traffic.exe 9118 376 390
```

## Linux x64

```sh
./h0 focus examples/agent-budget.h0 capacity
./h0 build examples/agent-traffic.h0 -o traffic
./traffic 9118 376 390
```

두 환경에서 마지막 명령은 `9884,766,8352,4,22,1,25` 한 행을 출력한다. [함수 편집 안내](AGENT-EDITS.md)에는 새 본문을 검사하고 별도 파일로 저장하는 예가 있다.

## MCP로 함께 수정하기

Python 3.11 이상과 MCP SDK 2.3.0을 쓰는 호스트에서 사용하는 선택 기능이다. MCP 클라이언트에서 작업 폴더를 여기로 지정하고 운영체제에 맞는 서버를 등록한다.

```powershell
python -B mcp-compiler.py --compiler build/h0-windows-x64.exe --toolchain-root . --document examples/agent-budget.h0 --document-target windows --worker --batch-edits
```

```sh
python3 -B mcp-compiler.py --compiler build/h0-linux-x64 --toolchain-root . --document examples/agent-budget.h0 --document-target linux --worker --batch-edits
```

[묶음 편집 예제](MCP-COMPILER.md#edit-a-group-atomically)를 따라 `h0_focus_many`로 `admit`과 `capacity`를 읽고, `h0_propose_many`에 두 함수 전체를 보낸다. 검사에 성공하면 메모리의 초안만 갱신된다. 호스트에서 패치를 적용한 별도 파일의 동작을 확인한다.

## 측정 재현

[한국어 분석](AGENT-LOOP.md)과 [실측 파일](bench/results/)을 함께 제공한다. `capture/`에는 [원본 스냅숏](https://github.com/h0lang/h0/blob/23aef370c72cce3b3015cd1382906cf7eb45ff07/EVIDENCE.md)의 모델 응답, 통신량과 재생 결과가 있다. MCP 환경에 tiktoken 0.12.0을 준비하면 모델 없이도 기존 편집을 비교할 수 있다. 처음 사용할 때 토크나이저 데이터 다운로드가 필요할 수 있다. 출력 폴더는 새 경로를 지정한다.

```sh
python -B bench/agent_batch.py --native-root . --decoded capture/decode.json --replay capture/replay.json --rounds 7 --output batch-inputs
```

[재현 절차](bench/README.md)와 [컴파일러 언어 참조](CORE.md)도 참고한다. `SHA256SUMS`에 이 파일을 포함한 배포 파일의 해시가 있다. 해시 목록 자체는 제외했다. `VERSION.json`에서 소스와 측정 기록의 Git 커밋을 확인할 수 있다.
