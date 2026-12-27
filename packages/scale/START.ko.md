# H0 에이전트 도구 실행본

이 폴더에는 [소스 커밋](https://github.com/h0lang/h0/tree/1b6c73c789be37f606a5c377ae0741b1301a9915)과
일치하는 Windows 및 Linux x64 컴파일러, 표준 라이브러리, 실행 예제가
있다. 아래 첫 두 단계에는 Python이나 모델이 필요 없다. 압축을 풀고
터미널에서 `h0` 폴더로 이동한다. Linux는 실행 권한을 보존하는 tar.gz를
사용한다. 원본 확인에는 배포 폴더의 `SHA256SUMS`를 쓰고 압축 해제 후
파일별 확인에는 이 폴더의 `SHA256SUMS`를 쓴다.

Windows에서는 압축을 풀기 전에 `Get-FileHash -Algorithm SHA256 .\h0-agent-scale-x64.zip`의
결과를 다운로드 페이지의 값과 비교한다. Linux에서는 같은 디렉터리에
검증 목록과 tar.gz를 받고 `sha256sum --check --ignore-missing SHA256SUMS`를
실행해 tar.gz의 `OK`를 확인한다. 두 압축에는 같은 파일이 들어 있다.

Windows에서는 UTF-8 콘솔과 한국어 콘솔 모두 사용할 수 있다.
설치 폴더나 임시 경로에 한글, 공백, `[v2-beta]` 같은 대괄호가
포함되어 있어도 `h0.cmd`를 실행할 수 있다.
`build`는 컴파일을 마친 뒤 결과를 교체한다. 컴파일 오류가 나면 이전 실행
파일이 남으므로 종료 코드가 0인 경우에만 새 결과로 실행한다.

## 1. 로그에서 값 꺼내기

Windows PowerShell

```powershell
Get-Content -LiteralPath .\demo\query.jsonl | .\bin\windows\agent-query.exe
Get-Content -LiteralPath .\demo\events.jsonl | .\bin\windows\agent-events.exe
Get-Content -LiteralPath .\demo\events.jsonl | .\bin\windows\agent-usage.exe
```

Linux

```sh
./bin/linux/agent-query < demo/query.jsonl
./bin/linux/agent-events < demo/events.jsonl
./bin/linux/agent-usage < demo/events.jsonl
```

첫 프로그램은 아래 세 줄을 반환한다. 두 번째 줄에서 `[0,null]`은 값이
null인 필드이고 `[2,null]`은 없는 필드다. 원본 파일은 바뀌지 않는다.

```jsonl
[0,"hello"]
[0,[[0,7],[0,null],[2,null]]]
[0,{"a/b":42,"keep":true}]
```

이벤트 집계 결과는 `3,1`이다. 이벤트 세 건 중 한 건에 오류가 있다.
사용량 결과 `2,1,20,7`은 유효 두 건, 건너뛴 한 건, 입력 20토큰,
출력 7토큰을 뜻한다. 예제 파일은 ASCII로 제공한다. 한글이 있는 실제
입력은 UTF-8을 유지해 전달한다.

## 2. 실제 MCP 서버 사용하기

로컬 MCP 클라이언트에서 stdio 서버를 추가한다. 명령은
`bin/windows/data-tools.exe` 또는 `bin/linux/data-tools`의 절대 경로이고
인자는 없다. 이 서버는 시작 메시지를 출력하지 않고 초기화 요청을
기다린다. 클라이언트 없이도 같은 요청을 보낼 수 있다.

```powershell
Get-Content -LiteralPath .\demo\data-tools.jsonl | .\bin\windows\data-tools.exe
.\h0.cmd tools examples\tools\data.h0 --schema
.\h0.cmd tools examples\tools\data.h0 -o my-data-tools.exe
```

```sh
./bin/linux/data-tools < demo/data-tools.jsonl
./h0 tools examples/tools/data.h0 --schema
./h0 tools examples/tools/data.h0 -o my-data-tools
```

초기화와 목록 조회 후 다섯 도구를 호출한다. 마지막 요청은 `a/b`라는 키가
가리키는 배열의 두 번째 값을 바꾼다. 응답의 `structuredContent`는
`{"value":{"a/b":[1,{"done":true}]}}`다. 마지막 명령은 예제에서 서버를
다시 빌드한다. 기존 파일을 덮어쓰지 않으므로 출력 이름을 새로 지정한다.

독립된 작업을 여러 건 처리하려면 [`#tool[]` 예제](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/TOOL-BATCH.md)를 실행한다.

```powershell
Get-Content -LiteralPath .\demo\batch-tools.jsonl | .\bin\windows\batch-tools.exe
```

```sh
./bin/linux/batch-tools < demo/batch-tools.jsonl
```

첫 도구 `rounds`가 작업 세 건의 결과를 `{"value":[5,9,0]}` 한 번으로
돌려준다. 이어서 입력별로 문맥 예산, 바이트 값, JSON 필드, 이름표를
계산한다. 한 건씩만 처리할 때는 일반 `#tool`을 쓰면 된다.

| 실행 파일 이름 | 사용 방법 |
| --- | --- |
| `data-tools` | [JSON 필드 조회·교체와 문자열 도구 5개](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/examples/tools/data.h0) |
| `batch-tools` | [요청당 최대 1,024건을 처리하는 도구 5개](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/examples/tools/batch.h0) |
| `budget-tools` | [토큰, 작업 수, UTF-8 바이트 도구 5개](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/examples/tools/agent.h0) |
| `generated-tools` | [로컬 모델이 수식을 쓴 도구 14개](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/examples/tools/generated.h0). `batches`에 `{"tasks":17,"workers":4}`를 주면 `{"value":5}` |
| `agent-mcp`, `agent-echo` | [직접 구현한 MCP 서버](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/MCP-STDIO.md). 앞의 서버는 JSON과 예산 계산, 뒤의 서버는 문자열 반환 |
| `agent-query`, `agent-events`, `agent-usage` | [JSON Lines와 JSON Pointer](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/JSON-POINTER.md), 이벤트·토큰 사용량 집계 |
| `agent-lines`, `agent-frame` | [비어 있지 않은 줄 집계](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/TAIL.md)와 [길이 표시가 있는 바이너리 메시지](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/WIRE.md) |
| `agent-batches`, `agent-budget`, `agent-traffic` | 정수 인자를 받는 [작업량 계산](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/AGENT-EDITS.md). 처음 두 프로그램은 종료 코드로, 마지막 프로그램은 CSV로 결과를 전달 |

Windows에서는 파일 이름에 `.exe`를 붙인다. `catalog/`에 자동 생성한 네
서버의 도구 목록이, `generated/`에 해당 서버의 전체 H0 소스가 있다.
[도구 선언법](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/TOOL-EXPORT.md)과 [이름 있는 수식](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/NAMED-FORMULAS.md)을
참고한다. 신뢰할 수 있는 프로그램만 실행한다. 선언과 컴파일은 도구
코드를 격리하지 않는다.

여섯 서버 모두 같은 이름의 입력 파일을 제공한다. 각 파일은 초기화,
도구 목록 요청, 각 도구를 한 번씩 호출하는 요청을 담고 있다.
응답 ID 1은 초기화, 2는 목록, 3부터는 호출 결과다.

| 서버와 입력 예시 | 도구 수 | 하는 일 |
| --- | ---: | --- |
| [agent-echo](demo/agent-echo.jsonl) | 1 | 한글, 줄바꿈, 널 문자가 있는 문자열 돌려받기 |
| [agent-mcp](demo/agent-mcp.jsonl) | 4 | 문서 일부 조회와 수정, 컨텍스트 예산 계산 |
| [budget-tools](demo/budget-tools.jsonl) | 5 | 토큰 예산과 바이트 위치 계산 |
| [data-tools](demo/data-tools.jsonl) | 5 | JSON과 문자열을 받아 새 값 반환 |
| [batch-tools](demo/batch-tools.jsonl) | 5 | 입력 순서를 지켜 배열 처리 |
| [generated-tools](demo/generated-tools.jsonl) | 14 | 모델이 작성한 수식으로 할당량, 페이지 수, 필드 값 계산 |

Windows PowerShell에서 수식 14개를 모두 실행할 수 있다.

```powershell
Get-Content -LiteralPath .\demo\generated-tools.jsonl | .\bin\windows\generated-tools.exe
```

Linux에서는 다음과 같이 실행한다.

```sh
./bin/linux/generated-tools < demo/generated-tools.jsonl
```

## 3. 프로젝트를 빌드하고 오프라인에서 다시 확인하기

이 단계에는 Python 3.11 이상이 필요하다. Python 표준 라이브러리만
사용한다. Linux의 명령 이름이 `python3`이면 아래의 `python`을 바꾼다.

```sh
python -B h0_project.py --build --project examples/agent-plan/project.txt --project-target windows --project-target linux --out build/queue
python -B h0_project.py --verify build/queue
```

`build/queue`는 새 디렉터리여야 한다. Windows에서는
`.\build\queue\program.exe 1000 200 100 12`를, Linux에서는
`./build/queue/program 1000 200 100 12`를 실행하면 `8,4`가 출력된다.
[여러 파일을 수정하는 절차](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/PROJECT.md)와 [빌드 기록](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/PROJECT-BUILD.md)을
확인한다.

## 4. 에이전트가 여러 파일을 한 번에 수정하도록 연결하기

작업 대기열 예제 전체를 한 번에 실행하려면 아래 명령을 쓴다.
예제 소스를 확인한 뒤 실행한다. `--run`을 빼면 생성한 두 프로그램을
실행하지 않고 빌드와 검증까지만 진행한다.

```sh
python -S -B examples/agent-plan/demo.py --out build/queue-demo --run
```

로컬 MCP로 호출자를 찾고 함수 두 개를 읽은 뒤 한 번에 고친다.
`build/queue-demo`에 원본과 수정본, `change.json`을 남긴다. 실행
결과는 각각 `8,4`, `6,6`이다. 이 예제는 미리 작성한 수정 요청을
보내며 모델을 호출하지 않는다.

아래 명령 한 개를 로컬 MCP 클라이언트의 stdio 서버로 지정한다.
작업 폴더를 이 폴더로 두거나 경로를 절대 경로로 바꾼다. 프로젝트
파일 목록과 빌드 대상은 도구를 연결하는 사람이 선택한다.

```powershell
python -S -B mcp-compiler.py --compiler build/h0-windows-x64.exe --toolchain-root . --project examples/agent-plan/project.txt --project-root . --project-target windows --project-target linux --worker --no-sdk
```

```sh
python3 -S -B mcp-compiler.py --compiler build/h0-linux-x64 --toolchain-root . --project examples/agent-plan/project.txt --project-root . --project-target windows --project-target linux --worker --no-sdk
```

`h0_impact`에 `{"sections":["capacity"],"depth":3,"fields":["id","hops"]}`를
보내면 호출부 두 곳과 거리를 `[[1,1],[0,2]]`로 받는다.
`h0_open`으로 `capacity`와 `admit`의 원문을 확인한 다음,
`h0_edit`에서 서명과 호출부를 함께 바꾼다. [예제 요청](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/PROJECT.md#work-an-example)의
재시도 예산을 반영해 별도 디렉터리에 빌드하면 같은 인자에서 `6,6`이 나온다.
세션 안에서는 원본 파일을 덮어쓰거나 제출한 소스를 실행하지 않는다.
`--no-sdk`는 동기식 MCP 도구 호출, `--jsonl`은 별도의 간단한 줄 단위
전송 방식이다. 둘 다 서버는 Python 표준 라이브러리만 쓴다. 기본 SDK
서버를 쓸 때는 `-S`와 `--no-sdk`를 빼고 `requirements-mcp-compiler.txt`를
적용한다.

[한국어 분석과 측정 자료](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/AGENT-SCALE.md) · [에이전트의 첫 편집](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/AGENT-LOOP.md)
· [실험 재현](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/bench/README.md) · [빌드별 소스와 해시](VERSION.json)

이 버전의 서버와 컴파일러로 측정한 원자료는
[Windows](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/bench/results/project-preview-windows.json)와
[Linux](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/bench/results/project-preview-linux.json)로 나뉜다. 수치에는
모델 추론이 포함되지 않는다. 소스 기준은 `bootstrap/modules.txt`다.
이 목록에서 조립한 파일은 `build/stage1.h0`에 들어 있다.
패키지를 만들 때 두 컴파일러와 프로젝트 서버, `batch-tools` 원본,
생성한 코드와 실행 파일, [Windows 실행 스크립트](https://github.com/h0lang/h0/blob/1b6c73c789be37f606a5c377ae0741b1301a9915/bench/results/launcher-windows.json)가
각각의 측정에 사용한 파일과 같은지 확인한다.
