# claude-code-orchestrator

여러 개의 Claude Code 에이전트를 한 번에 돌리는 작은 오케스트레이션 하네스입니다.
목표를 작업으로 나누고, 작업마다 별도 git 워크트리에서 헤드리스 `claude -p`를 실행하고,
읽기 전용 리뷰어가 결과를 검토하게 한 뒤, 원하면 작업마다 GitHub 이슈와 PR을 만듭니다.

파이썬 표준 라이브러리만 씁니다. 실제 코딩과 리뷰는 여러분의 `claude` CLI가 합니다.

## 흐름

```
ccorch plan "목표"      → plan.json  (읽기 전용 플래너가 작업을 나눔, 사람이 검토)
ccorch run plan.json    → 의존성 순서대로 작업 실행 (최대 max_parallel개 동시)
  작업마다:
    1. 워크트리 .ccorch/worktrees/<id>, 브랜치 ccorch/<id> 생성 (선행 작업 브랜치를 병합,
       이전 시도가 푸시한 브랜치가 로컬에 없으면 원격에서 복원)
    2. [github] 이슈 생성 (이미 있으면 재사용)
    3. 작업 에이전트 실행: claude -p (편집 권한)
    4. 변경 사항 커밋
    5. [verify] 검증 명령 실행 (예: pytest). 실패하면 출력 끝부분을 작업 에이전트에게 보내
       같은 세션에서 고치게 함(기본값, agent.resume_sessions) → 다시 검증 (verify.max_fix_rounds까지, 그래도 실패하면 needs_human)
    6. [github] 푸시와 PR 생성 ("Closes #이슈"), 검증 결과를 PR 코멘트로 남김.
       선행 작업이 하나이고 그 PR이 열려 있으면 선행 브랜치를 base로 쌓아서 이 작업의 변경만 보이게 함
    7. 리뷰어 실행: claude -p (plan 모드, 읽기 도구만) → JSON 판정
       변경 요청이면 작업 에이전트가 같은 세션을 이어서 수정(기본값) → 다시 검증 → 다시 리뷰
       (review.max_fix_rounds까지, 그래도 승인되지 않으면 needs_human)
ccorch status           → 작업별 상태, 비용, 캐시 적중률, PR, 실행 기록 위치
```

상태는 `.ccorch/state.json`에 저장됩니다. 끝난 작업의 워크트리는 `ccorch clean`으로 지울 수 있습니다(아래 "워크트리 정리"). 중단된 실행은 다시 `ccorch run`을 하면 이어서 진행합니다.
이미 커밋까지 끝난 작업은 에이전트를 다시 부르지 않습니다.

## 실행 기록

claude를 실행할 때마다 `.ccorch/logs/<작업 id>/<번호>-<종류>.json`에 기록이 남습니다.
종류는 `worker`(작업 실행과 재시도), `verify`(검증 명령), `verify-fix`(검증 수정), `fix`(리뷰 수정), `review`, `plan`(계획 세우기, `_plan` 폴더)입니다.
`verify` 기록에는 프롬프트 대신 명령, 종료 코드, 출력 끝부분이 들어 있습니다.
파일에는 보낸 프롬프트, 마지막 응답, 오류, 종료 코드, 비용, 토큰 사용량(`usage`), 세션 id, 시작 시각, 걸린 시간, 실행 위치, claude 인자,
claude가 돌려준 JSON 나머지(`raw`)와 stderr 끝부분이 들어 있습니다.
작업이 `failed`나 `needs_human`으로 끝나면 여기서 에이전트가 무엇을 받고 무엇을 답했는지 볼 수 있습니다.

```
ls .ccorch/logs/add-tests/
# 001-worker.json  002-review.json  003-fix.json  004-review.json
```

번호는 여러 번의 `ccorch run`과 `ccorch reset`을 거쳐도 이어지고, 기존 파일을 덮어쓰지 않습니다.
기록은 저절로 지워지지 않습니다. 리뷰 기록에는 매번 diff 전체가 들어가니, 필요 없어지면 `.ccorch/logs`를 직접 지우세요.

기록 쓰기에 실패해도(디스크 부족, 권한) 경고만 한 번 출력하고 작업은 계속됩니다.
프롬프트와 응답이 그대로 남으니, 이 폴더를 공유할 때는 내용을 먼저 확인하세요.
`ccorch plan`만 먼저 실행해도 기록 폴더에 `.gitignore`가 생겨 커밋에 섞이지 않습니다.

## 준비물

- Python 3.11 이상, git
- [Claude Code](https://docs.claude.com/en/docs/claude-code) CLI `claude`, 로그인된 상태
- GitHub 연동을 켤 때만: 로그인된 [`gh`](https://cli.github.com/) CLI와 푸시할 수 있는 원격 저장소

**API 키에 대해**: 이 저장소에는 API 키나 비밀 값이 없고, 하네스도 키를 읽지 않습니다.
인증과 과금은 모두 여러분의 `claude` CLI가 처리합니다(`claude` 로그인 또는 `ANTHROPIC_API_KEY` 환경 변수 등,
Claude Code가 지원하는 방식). GitHub 작업은 `gh auth login`으로 로그인한 계정으로 이루어집니다.

## 설치

```bash
git clone https://github.com/kevstevie/claude-code-orchestrator.git
cd claude-code-orchestrator
python3 -m pip install -e .
ccorch --help
```

## 빠른 시작

작업할 저장소(깨끗한 작업 트리)에서 실행합니다.

```bash
ccorch init                         # orchestrator.toml 예시 작성
ccorch plan "인사말 라이브러리와 CLI 추가"   # plan.json 작성, 내용을 꼭 검토하세요
ccorch show plan.json               # 검증하고 실행 순서 출력
ccorch run plan.json --dry-run      # 무엇을 실행할지만 확인
ccorch run plan.json                # 실행
ccorch status                       # 작업별 상태와 비용
ccorch eval check bench/            # 평가용 벤치마크 케이스가 공정한지 확인 (claude 없이)
ccorch eval run bench/ --trial-budget-usd 3   # 기준선과 하네스 조건을 돌려 결과를 JSONL로 (실제 claude, 비용 발생)
ccorch eval report eval-results.jsonl   # 조건별 통과율·비용·시간·캐시 적중률과 기준선 대비 차이(95% 구간)
```

계획은 직접 써도 됩니다. [`examples/plan.toml`](examples/plan.toml)을 참고하세요.

```toml
goal = "Add a tiny greeting library with a CLI"

[[tasks]]
id = "greet-lib"                 # 소문자, 숫자, 하이픈 (최대 48자)
title = "Add greet() function"
prompt = "Create greet.py ... Add tests in test_greet.py."
acceptance = ["tests pass with pytest"]   # 선택: 리뷰어가 확인할 기준

[[tasks]]
id = "greet-cli"
title = "Add a command-line wrapper"
prompt = "Add cli.py ..."
depends_on = ["greet-lib"]       # 선택: 이 작업의 브랜치 위에서 시작
```

각 작업의 `prompt`는 혼자서 이해할 수 있어야 합니다. 작업마다 다른 에이전트가 다른 워크트리에서 실행되기 때문입니다.

## 명령

| 명령 | 설명 |
|---|---|
| `ccorch init [--force]` | `orchestrator.toml` 예시 작성 |
| `ccorch check-config` | 설정 검증 후 출력 |
| `ccorch show PLAN` | 계획 검증, 실행 순서 출력 |
| `ccorch plan GOAL [-o plan.json] [--max-tasks N] [--force]` | 플래너로 계획 작성. 응답을 쓸 수 없으면 `.ccorch/planner-output.txt`에 원문 저장 |
| `ccorch run PLAN [--only ID ...] [--dry-run]` | 작업 실행. 실패하거나 건너뛴 작업은 다음 실행 때 다시 시도. `needs_human` 작업은 `--only`로 이름을 지정할 때만 다시 시도 |
| `ccorch status` | 마지막 실행 상태와 실행 기록 위치 |
| `ccorch reset ID ...` | 작업을 pending으로 되돌리고 커밋 기록을 지움. 다음 실행은 원격 브랜치를 복원하지 않으므로, 완전히 새로 시작하려면 로컬과 원격의 `ccorch/<id>` 브랜치도 지웁니다 |
| `ccorch clean [ID ...] [--all] [--force] [--dry-run]` | 작업 워크트리 삭제(브랜치와 커밋은 남김). 아래 "워크트리 정리" 참고 |

### 워크트리 정리

`ccorch clean`은 `.ccorch/worktrees/<id>`를 지우고 `ccorch/<id>` 브랜치와 커밋은 그대로 둡니다.

- 기본은 성공한 작업만 지웁니다. `--all`이면 실패, 사람 확인, 건너뜀, 대기 작업도 포함합니다.
- 커밋되지 않은 변경이 있으면 `--force` 없이는 남깁니다.
- `.gitignore`에 걸린 파일(`.env`, 캐시 등)은 워크트리와 함께 지워집니다. 지우기 전과 `--dry-run`에서 목록을 보여 줍니다.
- HEAD가 작업 브랜치에 있지 않은 워크트리(detached HEAD, 다른 브랜치, 진행 중인 rebase), `git worktree lock`된 워크트리, ccorch가 만들지 않은 폴더는 `--force`가 있어도 남깁니다. 브랜치에 없는 커밋을 잃을 수 있기 때문입니다.
- `ccorch run`이 실행 중이면 거절합니다. 한 작업에서 git 오류가 나도 나머지는 계속 정리하고, 마지막에 종료 코드 1을 돌려줍니다.
- 손으로 지운 워크트리는 git 기록과 상태에서도 정리합니다.

정리한 작업을 다시 실행하면(`--only`, 또는 성공한 작업은 `ccorch reset` 후) 브랜치에서 워크트리를 새로 만듭니다.
그 사이에 `ccorch/<id>` 브랜치를 다른 곳에서 체크아웃해 두면 워크트리를 만들 수 없어 작업이 실패합니다.

종료 코드: 모든 작업 성공 0, 실패·사람 확인 필요·비용 한도로 끝나지 않은 작업이 있으면 1, 설정이나 계획 오류 2.

## 설정 (`orchestrator.toml`)

`ccorch init`이 쓰는 파일과 같습니다. 모르는 키나 잘못된 값은 오류로 알려 줍니다.

```toml
max_parallel = 2          # 동시에 실행할 에이전트 수
state_dir = ".ccorch"
# max_total_cost_usd = 20.0  # 한 번의 ccorch run이 이만큼 쓰면 새 유료 실행을 시작하지 않음

[agent]                   # 작업 에이전트
command = ["claude"]
# model = "sonnet"
permission_mode = "acceptEdits"
allowed_tools = ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]
# max_budget_usd = 5.0    # 실행 한 번당 한도 (claude --max-budget-usd)
timeout_seconds = 1800
resume_sessions = true    # 수정 라운드에서 작업 세션을 이어 감. false면 매번 새 세션
isolated = false          # true면 사용자 수준 설정·훅·MCP 서버를 읽지 않음 (리뷰어 포함, ccorch eval은 항상 true)
# extra_args = []         # claude에 그대로 넘길 인자 (작업 에이전트에만 적용)

[git]
base_branch = "main"
branch_prefix = "ccorch/"
worktree_dir = ".ccorch/worktrees"
remote = "origin"

[github]
enabled = false           # true면 작업마다 이슈와 PR 생성
# repo = "owner/name"     # 기본값: gh가 현재 폴더에서 추론
labels = ["ccorch"]
draft = true
ready_when_approved = false   # true면 리뷰 승인 후 draft PR을 준비 완료로 표시 (review.enabled 필요, 병합은 사람이)

[review]
enabled = true
max_fix_rounds = 2        # 0이면 리뷰만 하고 수정은 사람에게
allowed_tools = ["Read", "Glob", "Grep"]

[planner]
max_tasks = 8
allowed_tools = ["Read", "Glob", "Grep"]

[verify]                  # 리뷰 전에 작업 워크트리에서 통과해야 하는 명령
command = []              # 예: ["python3", "-m", "pytest", "-q"]. 비워 두면 검증하지 않음
max_fix_rounds = 2        # 검증 실패를 작업 에이전트가 고칠 수 있는 횟수
timeout_seconds = 900
```

### 검증 명령

`verify.command`는 셸 없이 인자 목록 그대로 실행됩니다. 파이프나 `&&`가 필요하면 저장소에 스크립트를 두고
`["./scripts/check.sh"]`처럼 지정하세요. 상대 경로는 작업 워크트리 기준입니다.
`/`가 없는 명령(`pytest`, `npm` 등)은 실행 전에 PATH에서 찾아 보고, 없으면 에이전트를 부르기 전에 설정 오류로 멈춥니다.

작업 워크트리는 새로 체크아웃한 폴더라 `.gitignore`에 있는 `.venv`나 `node_modules`가 없습니다.
그래서 `[".venv/bin/pytest"]`는 실행되지 않고, `["npm", "test"]`는 의존성이 없어 실패할 수 있습니다.
가상환경의 절대 경로를 쓰거나(`["/path/to/repo/.venv/bin/python", "-m", "pytest", "-q"]`), 의존성을 설치한 뒤 테스트하는 스크립트를 지정하세요.

- 종료 코드 0이면 통과입니다. 실패하면 stdout과 stderr의 끝부분이 작업 에이전트에게 가고, 에이전트는 테스트를 지우거나 약하게 만들지 말라는 지시와 함께 같은 세션에서 고칩니다(`agent.resume_sessions = false`면 새 세션에 작업 설명을 다시 보냄).
- 명령을 찾을 수 없거나 실행할 수 없으면 에이전트에게 맡기지 않고 바로 `needs_human`이 됩니다.
- 명령이 만든 파일(리포트, 캐시 등)은 검증 직후 버리고, 에이전트가 직접 테스트를 돌려 같은 파일을 남겨도 다음 커밋 전에 지웁니다. `.gitignore`에 있는 파일은 그대로 둡니다.
- 명령이 추적 중인 파일을 바꾸면(포매터의 `--fix`, 스냅샷 갱신 등) 그 변경도 되돌리고 경고를 출력합니다. 이 경우 커밋된 코드는 통과한 상태와 다를 수 있으니, 검증 명령은 파일을 바꾸지 않게 설정하세요.
- 검증이 끝내 실패하거나 수정 중 에이전트 실행이 실패해도 브랜치는 푸시되고 PR이 열려서, 사람이 PR에서 결과와 출력을 볼 수 있습니다. 리뷰는 건너뜁니다. `github.draft = false`면 이 PR도 바로 리뷰 준비 상태로 열리니 주의하세요.
- `needs_human`이 된 작업을 직접 고칠 때는 워크트리에서 **커밋**한 뒤 `ccorch run plan.json --only <id>`로 다시 실행하세요. 커밋하지 않은 변경은 다시 실행할 때 버려집니다.
- `ccorch status`에 `verify ok`/`verify failed`와 검증 수정 횟수가 나옵니다.
- 리뷰어 프롬프트에는 검증을 통과했다는 사실이 들어갑니다. 리뷰어는 여전히 명령을 실행하지 못합니다.
- 검증 실행도 실행 기록에 `verify`, 검증 수정은 `verify-fix`로 남습니다.

## 안전 장치

- 작업 에이전트는 각자 워크트리 안에서만 실행됩니다. 기본 브랜치에는 직접 커밋하지 않고, 병합은 사람이 PR에서 합니다.
- `verify.command`는 설정 파일에 적힌 그대로, 셸 없이 워크트리에서 실행됩니다. 에이전트가 만든 코드(테스트 등)를 실행하는 것이니, 믿을 수 있는 저장소에서만 켜세요.
- 리뷰어와 플래너는 `plan` 권한 모드로 실행되고, `Edit, Write, NotebookEdit, Bash`는 `--disallowedTools`로 막으며, `agent.extra_args`도 넘기지 않습니다.
  리뷰어가 그래도 파일을 바꾸면 변경을 버리고 판정을 신뢰하지 않습니다(`needs_human`).
- 리뷰 판정은 응답의 마지막 JSON 블록만 인정합니다. 판정을 읽을 수 없거나 리뷰 실행이 실패하면 승인으로 보지 않고 바로 `needs_human`이 됩니다.
- 같은 상태 폴더로 두 실행이 겹치지 않도록 `.ccorch/run.lock`을 잡습니다.
- 각 claude 실행에는 시간 제한이 있고, 시간이 지나면 프로세스 그룹 전체를 종료합니다. 비용 한도는 `agent.max_budget_usd`로 걸 수 있습니다.
- `.ccorch/`(상태, 워크트리, 실행 기록)는 `.git/info/exclude`에 추가되어 커밋되지 않습니다.

## 비용

모든 단계가 실제 Claude Code 실행이라 비용이 듭니다. 작업 하나당 최소 작업 실행 1회와 리뷰 1회이고,
리뷰 수정 라운드마다 수정 1회와 리뷰 1회, 검증 수정 라운드마다 수정 1회가 더해집니다(검증 명령 자체는 claude를 부르지 않습니다). `ccorch status`와 실행 요약에 누적 비용(`total_cost_usd`)이 나옵니다.
처음에는 `max_parallel = 1`, 작은 계획, `max_budget_usd`로 시작하길 권합니다.

### 토큰과 프롬프트 캐시

claude 실행마다 결과의 `usage`(캐시 없이 읽은 입력, 출력, 캐시 쓰기, 캐시 읽기 토큰)를 작업별로 더해 둡니다.
`ccorch status`는 작업마다 캐시 적중률(캐시에서 읽은 입력 / 전체 입력)을, 맨 아래에 합계를 보여 줍니다.

```
add-tests   succeeded  $  0.42  verify ok  cache 71%
...
total: $1.30, input 512,300 tokens (cache read 68%, cache write 61,200), output 9,800
```

캐시를 어디에 둘지는 Claude Code가 정합니다. 하네스가 하는 일은 캐시를 다시 쓰기 좋게 프롬프트를 고정하는 것입니다.

- 작업·리뷰·계획 실행의 시스템 프롬프트(`--append-system-prompt`)는 고정 문자열이라 실행마다 바뀌지 않습니다.
- 리뷰 수정과 검증 수정은 작업 세션을 `--resume`으로 이어 가므로, 앞선 대화를 캐시에서 읽을 수 있습니다.
  캐시는 보통 몇 분 지나면 만료되어, 검증이나 리뷰가 오래 걸리면 이어 가도 대화 전체를 다시 쓰게 될 수 있습니다.
  실행 기록의 `started_at`과 `usage`로 실제로 그런지 확인할 수 있습니다.
- 리뷰는 독립적인 판단을 위해 라운드마다 새 세션으로 시작합니다.
- `agent.resume_sessions = false`로 하면 수정 라운드도 새 세션으로 시작합니다(작업 설명을 다시 보냄). 세션을 이어 가는 것이 비용을 얼마나 줄이는지 비교할 때 씁니다.

### 실행 전체 한도 (`max_total_cost_usd`)

`agent.max_budget_usd`는 claude 실행 한 번의 한도이고, `max_total_cost_usd`는 `ccorch run` 한 번이 쓸 수 있는 총액입니다.
이번 실행에서 쓴 비용(모든 작업 합계)이 한도에 닿으면:

- 새 작업을 시작하지 않습니다. 시작하지 않은 작업은 `pending`으로 남습니다.
- 진행 중인 작업은 다음 유료 단계(리뷰, 리뷰 수정, 검증 수정) 직전에 멈추고 `pending`으로 돌아갑니다. 이미 커밋한 작업은 그대로 남습니다.
- 실행 요약에 `budget reached`와 끝나지 않은 작업이 나오고, 끝나지 않은 작업이 있으면 종료 코드는 1입니다. 그 작업에 의존하는 작업도 건너뛰지 않고 `pending`으로 남습니다.
- PR 연동이 켜져 있으면 검증 수정 직전에 멈춘 작업도 브랜치를 푸시하고 PR을 엽니다(비용이 들지 않는 단계).

다시 `ccorch run`을 하면 새 한도로 이어서 진행하고, 커밋까지 끝난 작업은 에이전트를 다시 부르지 않습니다.
한도는 실행이 끝난 뒤의 비용으로 확인하므로, 이미 시작된 claude 실행은 멈추지 않습니다. `max_parallel`개 작업이 동시에 돌고 있으면
그만큼 한도를 넘을 수 있으니, 실행 한 번의 상한이 필요하면 `agent.max_budget_usd`와 함께 쓰세요.

한도에 닿기 전까지는 진행 중인 작업을 마무리하는 것보다 새 작업을 시작하는 쪽이 먼저입니다. 리뷰를 켜고 `max_parallel`이 크며 한도가 빠듯하면,
모든 작업이 리뷰 직전에서 멈출 수 있습니다. 이럴 때는 `max_parallel = 1`이나 `--only`로 나눠 실행하세요.
다시 실행한 작업의 리뷰·검증 수정 횟수는 0부터 다시 셉니다.

## 평가

하네스가 `claude -p` 한 세션보다 나은지 재는 도구가 있습니다(`ccorch eval`). 같은 케이스를 기준선과 하네스 조건(검증, 리뷰, 세션 이어 가기 유무)으로 풀게 하고, 에이전트가 끝난 뒤에야 넣는 숨은 테스트로 채점해 통과율, 비용, 시간, claude 실행 수, 프롬프트 캐시 적중률을 비교합니다.

```bash
ccorch eval check bench/                                  # 케이스 확인 (claude 없이)
ccorch eval run bench/ --trial-budget-usd 3 --trials 5    # 실제 claude 실행, 비용 발생
ccorch eval report eval-results.jsonl --run-id <id>       # 기준선 대비 차이와 95% 구간
```

**아직 실제 수치는 없습니다.** CI는 가짜 `claude`로 도구만 확인합니다. 실제로 재려면 로그인된 Claude Code가 필요하고 시도마다 비용이 듭니다. 예시 케이스 3개(`bench/`)는 도구 확인용이라 결론을 내기에는 부족합니다. 방법, 공정성 장치, 몇 번 돌려야 하는지, 한계(Bash가 있는 에이전트는 디스크의 숨은 테스트를 찾을 수 있음 등)는 [docs/evaluation.md](docs/evaluation.md)에 있습니다.

## 알려진 한계

- 쌓인 PR은 선행 PR이 병합된 뒤 기본 브랜치로 옮겨지고 나서 병합해야 "Closes #이슈"가 동작합니다. 선행 PR을 squash 병합하면 쌓인 PR에 선행 커밋이 다시 보이거나 충돌할 수 있어, 기본 브랜치를 한 번 병합해 줘야 할 수 있습니다.
- 선행 작업이 둘 이상인 작업의 PR은 기본 브랜치를 대상으로 열리므로, 선행 PR이 병합되기 전까지 그 변경도 diff에 함께 보입니다.
- 기본값에서는 리뷰에서 승인된 PR도 draft로 남습니다. `github.ready_when_approved = true`면 준비 완료로 표시하되, 선행 PR이 아직 열려 있으면 건너뜁니다. 병합은 항상 사람이 합니다.
- 플래너는 저장소 루트에서 실행됩니다. 도구 차단에 의존하며, 혹시 파일이 바뀌어도 하네스가 되돌리지는 않습니다.
- CI의 테스트는 가짜 `claude`와 가짜 `gh`를 씁니다. 실제 `claude`로 하는 통합 테스트는 직접 켜야만 돌아갑니다(아래 개발 참고).

## 구조

```
src/ccorch/
  cli.py           명령줄 진입점
  config.py        orchestrator.toml 로딩과 검증
  tasks.py         계획(Plan/Task), 의존성 검증, 위상 정렬
  planner.py       목표 → 계획 (읽기 전용 claude 실행)
  orchestrator.py  DAG 스케줄링, 재시도, 이어서 실행
  worktree.py      작업별 git 워크트리와 브랜치
  agent.py         claude -p 호출과 JSON 결과 해석
  review.py        읽기 전용 리뷰와 판정
  verify.py        검증 명령 실행과 수정 프롬프트
  github.py        gh CLI로 라벨, 이슈, PR, 코멘트
  state.py         .ccorch/state.json, 실행 잠금
  jsonextract.py   모델 응답에서 마지막 JSON 객체 추출
  proc.py          서브프로세스 실행 (시간 제한, 프로세스 그룹 종료)
  runlog.py        claude 실행 기록 (.ccorch/logs)
  bench.py         평가 벤치마크 케이스 로딩과 검사 (eval check)
  evaluate.py      조건별 시도 실행과 숨은 테스트 채점 (eval run)
  evalreport.py    결과 집계와 기준선 비교 (eval report)
bench/             예시 벤치마크 케이스
docs/evaluation.md 평가 방법
```

## 개발

```bash
python3 -m pip install -e ".[dev]"
python3 -m pytest
```

실제 `claude` CLI로 작업 하나와 리뷰 한 번을 돌리는 통합 테스트도 있습니다. 로그인된 Claude Code 계정을 쓰고 비용이 들기 때문에(실행마다 `CCORCH_E2E_BUDGET_USD`, 기본 0.5달러 한도) 직접 켤 때만 실행됩니다. GitHub에는 접근하지 않습니다.

```bash
CCORCH_E2E=1 python3 -m pytest -m e2e -v -s
```

이 저장소 자체도 이슈, 브랜치, PR, 리뷰를 거쳐 만들어졌습니다. 진행 기록은 로드맵 이슈 #1에 있습니다.
