# AI 5종 한도 통합 위젯 (`ai-limit-board`)

별도 서버(오라클 서버 등)를 건드리지 않고 **Public(공개) GitHub 저장소 + GitHub Actions(24시간 5분 주기) + Secret Gist + 안드로이드 KWGT 위젯**으로 AI 5종의 남은 한도와 리셋 시각을 원형 링 5개로 확인하는 프로젝트입니다.

현재 GitHub 정책상 **공개 저장소의 표준 GitHub 호스티드 러너(`ubuntu-latest`)는 Actions 실행 시간이 무료**이므로, 24시간 5분 주기로 돌려도 비용이 발생하지 않습니다.

## 포함된 AI 5종

| # | 표시 이름 | JSON 키 (`items.*`) | 조회 및 갱신 방식 |
|---|---|---|---|
| 1 | **Codex** (ChatGPT/Codex) | `codex` | GitHub Actions → `chatgpt.com/backend-api/wham/usage` (5시간·주간) |
| 2 | **Claude Code** (Claude Pro/Max) | `claude_code` | GitHub Actions → `api.anthropic.com/api/oauth/usage` (5시간·주간) |
| 3 | **Antigravity Gemini** (`agy`) | `antigravity_gemini` | **PC 작업 스케줄러(5분 주기)가 `agy usage --json` → Gist의 `agy.json`만 `PATCH`** → Actions가 합침 *(또는 Cloud Code OAuth)* |
| 4 | **Antigravity Claude** (`agy`) | `antigravity_claude` | **PC 작업 스케줄러(5분 주기)가 `agy usage --json` → Gist의 `agy.json`만 `PATCH`** → Actions가 합침 *(또는 Cloud Code OAuth)* |
| 5 | **Muse** (뮤즈) | `muse` | **Muse VM 리눅스 `cron`(5분 주기)이 Secret Gist의 `muse.json`만 직접 `PATCH`** → Actions가 읽어 `usage.json`에 합침 |

## 전체 동작 구조

```mermaid
flowchart LR
    A["GitHub Actions<br/>(5분 주기 · 공개 저장소)"] -->|GET usage.json + muse.json + agy.json| G["Secret Gist<br/>(usage.json · muse.json · agy.json)"]
    A -->|Codex / Claude API 조회| API["Codex / Claude Code API"]
    A -->|PATCH usage.json만| G
    P["Windows PC<br/>(작업 스케줄러 5분 주기)"] -->|agy usage --json → PATCH agy.json만| G
    M["Muse VM<br/>(리눅스 cron 5분 주기)"] -->|PATCH muse.json만| G
    G -->|Raw URL 읽기| W["안드로이드 KWGT<br/>원형 링 5개 위젯"]
```

- Secret Gist 안에 **`usage.json`(KWGT가 읽는 5종 통합본)**, **`muse.json`(Muse 전용)**, **`agy.json`(Antigravity PC 푸시 전용, 첫 실행 시 자동 생성)** 파일을 분리해 둡니다.
- 각 작성자가 `PATCH` 요청 본문에 자기 파일 1개만 담기 때문에 서로를 덮어쓰지 않습니다. (Actions가 읽어 온 직후 PATCH하기 전에 `muse.json` 또는 `agy.json`이 갱신되면, 그 값은 다음 주기인 5분 이내에 자동으로 `usage.json`에 반영됩니다.)

## 프로젝트 파일 구성

```text
ai-limit-board/
├── .github/workflows/update-limits.yml  # 5분 주기 조회 + Secret Gist PATCH + 일 1회 keepalive
├── scripts/
│   ├── fetch_limits.py                  # Codex/Claude/AGY 조회 + muse.json·agy.json 병합 + 로그 숨김 (stdlib 전용)
│   ├── update_agy.py                    # PC 작업 스케줄러에서 `agy usage --json` → Gist의 agy.json만 갱신 (stdlib 전용)
│   └── update_muse.py                   # Muse VM cron에서 Secret Gist의 muse.json만 갱신 (stdlib 전용)
├── templates/
│   ├── usage.json                       # Secret Gist 초기 생성용 5종 통합 템플릿 (전부 null)
│   ├── muse.json                        # Secret Gist 초기 생성용 Muse 단독 템플릿 (전부 null)
│   └── agy.json                         # Secret Gist 참고용 Antigravity 단독 템플릿 (첫 푸시 시 자동 생성)
├── tests/
│   └── test_fetch_limits.py             # 파서·Gist 분리 PATCH·로그 숨김·토큰 갱신 단위 테스트
├── .gitignore                           # 로컬 usage.json/muse.json/agy.json·시크릿·임시 파일 커밋 차단
└── README.md                            # 설치·설정 가이드 (이 문서)
```

---

## 0단계: Public(공개) GitHub 저장소 만들고 올리기

1. [GitHub](https://github.com/new)에서 새 저장소를 만듭니다.
   - **Repository name**: `ai-limit-board`
   - **Visibility**: 반드시 **Public (공개)** 선택
   - README / `.gitignore` 추가 체크는 모두 해제하고 **Create repository** 클릭
2. Windows PowerShell을 열고 아래 명령을 그대로 실행합니다 (`<내아이디>`만 본인 GitHub 아이디로 변경):

```powershell
cd C:\Playground\ai-limit-board
git init -b main
git add .
git commit -m "chore: initialize ai-limit-board"
git remote add origin https://github.com/<내아이디>/ai-limit-board.git
git push -u origin main
```

### 공개 저장소인데 정말 안전한가요?

**네, 코드 뼈대만 공개되고 실제 한도 숫자와 토큰은 Secret Gist와 GitHub Secrets 금고에만 들어갑니다.**

- **GitHub 저장소(Public)**: Python 스크립트와 빈 템플릿(`templates/`)만 올라갑니다. 실시간 `usage.json`은 저장소에 커밋하지 않으며 `.gitignore`로 실수 커밋도 막혀 있습니다.
- **GitHub Secrets 금고**: 모든 API 토큰과 Gist ID/토큰은 암호화되어 저장됩니다.
- **공개 Actions 로그**: 공개 저장소에서는 Actions 실행 로그도 남이 볼 수 있으므로, 워크플로는 `--redact-log` 옵션을 켜서 남은 %·리셋 시각·오류 상세 메시지를 숨기고 **상태 코드(`status=ok`, `err=rate_limited` 등)만** 출력합니다. 로테이션된 토큰도 `::add-mask::`로 가립니다.
- **알아두실 한계 (솔직 안내)**:
  - **Secret Gist**는 검색에 노출되지 않는 주소일 뿐, 전체 URL을 아는 사람은 열람할 수 있습니다. JSON 안에는 남은 %와 리셋 시각만 있고 토큰·이메일·계정 ID는 없지만, **Gist URL과 KWGT 프리셋 내보내기 파일은 남에게 공유하지 마세요.** 또한 Gist의 수정 이력(Revisions)에는 과거 수치가 남습니다.
  - GitHub 예약 워크플로(`schedule`)는 **best-effort**라서 혼잡 시간대에는 5분보다 몇 분 늦거나 가끔 건너뛸 수 있습니다.
  - 공개 저장소는 커밋 등 활동이 **60일** 없으면 예약 실행이 자동 중지됩니다. 워크플로 안에 하루 1회(`7 3 * * *` UTC) 커밋 없는 keepalive 단계를 넣어 두었지만, 그래도 중지되면 저장소 **Actions** 탭에서 **Enable workflow** 버튼을 누르면 바로 복구됩니다.

---

## 1단계: Secret Gist 만들기 (파일 2개)

1. [gist.github.com](https://gist.github.com)에 접속합니다.
2. 첫 번째 파일에 아래 내용을 입력합니다.
   - 파일명: `usage.json`
   - 내용: 이 저장소의 [`templates/usage.json`](templates/usage.json) 전체 내용 복사·붙여넣기
3. 왼쪽 아래 **Add file** 버튼을 눌러 두 번째 파일을 추가합니다.
   - 파일명: `muse.json`
   - 내용: 이 저장소의 [`templates/muse.json`](templates/muse.json) 전체 내용 복사·붙여넣기
4. 오른쪽 아래 버튼 화살표를 눌러 **Create secret gist**를 클릭합니다.
5. 만들어진 주소 `https://gist.github.com/<내아이디>/<32자리ID>`에서 마지막 **`<32자리ID>`**를 복사해 둡니다. 이것이 **`GIST_ID`**입니다.
6. GitHub **Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate new token**에서 **`gist`** 권한만 체크해 토큰을 만듭니다.
   - **Actions용 토큰** 1개 → 다음 단계의 `GIST_TOKEN`에 등록
   - **Muse VM용 토큰** 1개를 따로 발급해 두기를 권장합니다 (한쪽이 유출돼도 다른 쪽에 영향 없이 폐기 가능).

---

## ① GitHub Secrets에 무슨 키를 어떻게 뽑아 넣는지

GitHub 저장소 상단 메뉴에서 **Settings → Secrets and variables → Actions → New repository secret** 버튼으로 아래 키들을 등록합니다.  
**제공자 토큰이 아직 전부 없어도 괜찮습니다.** 등록하지 않은 AI는 `unconfigured` (`--`)로 안전하게 표시되며, 등록한 AI부터 바로 작동합니다.

### 한눈에 보는 시크릿 목록

| AI / 용도 | Secret 이름 | 필수 여부 | 설명 |
|---|---|---|---|
| **Secret Gist** | `GIST_ID` | **필수** | 1단계에서 만든 Secret Gist의 32자리 16진수 ID |
| **Secret Gist** | `GIST_TOKEN` | **필수** | `gist` 권한만 체크한 GitHub PAT (Actions용) |
| **Codex** | `CODEX_ACCESS_TOKEN` | 둘 중 하나 | ChatGPT/Codex OAuth 액세스 토큰 |
| **Codex** | `CODEX_REFRESH_TOKEN` | 자동 갱신 시 | 만료 시 새 액세스 토큰 발급용 리프레시 토큰 |
| **Codex** | `CODEX_ACCOUNT_ID` | 선택 | 팀/워크스페이스 계정 ID (`ChatGPT-Account-Id` 헤더) |
| **Claude Code** | `CLAUDE_OAUTH_ACCESS_TOKEN` | 둘 중 하나 | Claude Code OAuth 액세스 토큰 |
| **Claude Code** | `CLAUDE_OAUTH_REFRESH_TOKEN` | 자동 갱신 시 | 만료 시 새 액세스 토큰 발급용 리프레시 토큰 |
| **Antigravity** | `AGY_ACCESS_TOKEN` | 둘 중 하나 | Google OAuth 액세스 토큰 (1시간 만료) |
| **Antigravity** | `AGY_REFRESH_TOKEN` | 자동 갱신 권장 | Google OAuth 리프레시 토큰 |
| **Antigravity** | `AGY_OAUTH_CLIENT_ID` | 리프레시 시 필수 | Antigravity Google OAuth Client ID |
| **Antigravity** | `AGY_OAUTH_CLIENT_SECRET` | 리프레시 시 필수 | Antigravity Google OAuth Client Secret (코드에 적지 말고 반드시 Secret에만 등록!) |
| **토큰 자동 저장** | `GH_SECRET_PAT` | 리프레시 시 권장 | 로테이션된 새 리프레시 토큰을 Secrets에 자동 덮어쓰기 위한 PAT |

> **참고**: `scripts/fetch_limits.py`에 들어 있는 OpenAI/Anthropic 기본 `client_id`는 공식 CLI에 내장된 공개 식별자이며 비밀 값이 아닙니다.  
> **공개 저장소 보안 주의**: 포크에서 온 Pull Request는 GitHub 정책상 Secrets에 접근할 수 없습니다. 워크플로에 `pull_request_target` 트리거를 절대 추가하지 마세요.

> **⚠️ 꼭 알아둘 점 (Codex · Claude Code 리프레시 토큰 1회용 로테이션)**
> OpenAI(`auth.openai.com`)와 Anthropic(`platform.claude.com/v1/oauth/token`)은 `refresh_token`을 **1회용**으로 회전(로테이션)시킵니다.
> - PC에서 쓰는 Codex/Claude Code와 똑같은 `refresh_token`을 GitHub Actions에 넣으면, 한쪽이 갱신하는 순간 다른 쪽이 로그아웃됩니다.
> - 처음에는 `ACCESS_TOKEN`만 넣어 정상 조회를 확인한 뒤, 장기 운용 시 별도 세션 토큰과 **`GH_SECRET_PAT`**를 함께 등록하세요.

### 1) Codex 토큰 뽑는 법

Codex CLI에 로그인해 두었다면 로컬 인증 파일에 들어 있습니다.

- **Windows 경로**: `%USERPROFILE%\.codex\auth.json`
- **macOS / Linux 경로**: `~/.codex/auth.json`

메모장으로 열어 아래 항목을 GitHub Secrets에 복사합니다:
- `tokens.access_token` → **`CODEX_ACCESS_TOKEN`**
- `tokens.refresh_token` → **`CODEX_REFRESH_TOKEN`** (자동 갱신 시)
- `tokens.account_id` → **`CODEX_ACCOUNT_ID`** (값이 있을 때만 선택 등록)

### 2) Claude Code 토큰 뽑는 법

Claude Code에 로그인해 두었다면 아래 위치에 저장됩니다.

- **Windows 경로**: `%USERPROFILE%\.claude\.credentials.json`
- **Linux 경로**: `~/.claude/.credentials.json`
- **macOS**: 키체인(`Claude Code-credentials`) — 터미널에서 `security find-generic-password -s "Claude Code-credentials" -w` 실행

JSON 안에서 `claudeAiOauth` 블록을 찾아 복사합니다:
- `claudeAiOauth.accessToken` → **`CLAUDE_OAUTH_ACCESS_TOKEN`**
- `claudeAiOauth.refreshToken` → **`CLAUDE_OAUTH_REFRESH_TOKEN`** (자동 갱신 시)

> `scripts/fetch_limits.py`는 usage 조회 시 `anthropic-beta: oauth-2025-04-20`·`User-Agent: claude-code/2.1.0`을, 리프레시(`platform.claude.com/v1/oauth/token`) 시 `User-Agent: axios/1.8.4`를 자동으로 붙여 Cloudflare 403 및 429 차단을 방지합니다.

### 3) Antigravity (`agy`) 연동 방법 (권장: 공식 `agy usage --json` + PC 5분 작업 스케줄러)

Windows의 Antigravity 데스크톱 앱/`agy` CLI는 인증을 OS 자격 증명 관리자(`gemini:antigravity`)에 암호화해 보관합니다. 따라서 OAuth 시크릿을 별도로 꺼내는 대신 **공식 `agy usage --json` 결과를 PC 작업 스케줄러가 5분마다 Secret Gist의 `agy.json`으로 올리는 방식**을 권장합니다.

1. PC 사용자 설정 파일(`%USERPROFILE%\.config\ai-limit-board\gist.conf`)에 아래 두 줄을 저장합니다 (토큰이 작업 스케줄러 명령줄에 노출되지 않도록 파일로 분리):
   ```text
   GIST_ID=<32자리 Gist ID>
   GIST_TOKEN=<gist 권한 PAT>
   ```
2. PowerShell에서 먼저 드라이런·1회 푸시를 테스트합니다 (`agy.json`은 Gist에 없어도 첫 `PATCH` 시 자동 생성됨):
   ```powershell
   cd C:\Playground\ai-limit-board
   python scripts/update_agy.py --dry-run
   python scripts/update_agy.py --gist --env-file "$env:USERPROFILE\.config\ai-limit-board\gist.conf"
   ```
3. Windows 작업 스케줄러에 **5분 주기 무창(`pythonw.exe`) 작업**을 등록합니다:
   ```powershell
   $pyw = (Get-Command pythonw.exe).Source
   $arg = 'C:\Playground\ai-limit-board\scripts\update_agy.py --gist --env-file "' + "$env:USERPROFILE\.config\ai-limit-board\gist.conf" + '" --log-file "' + "$env:LOCALAPPDATA\ai-limit-board\agy.log" + '"'
   $action = New-ScheduledTaskAction -Execute $pyw -Argument $arg -WorkingDirectory 'C:\Playground\ai-limit-board'
   $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
   $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
   Register-ScheduledTask -TaskName 'AI-Limit-Board-AGY' -Action $action -Trigger $trigger -Settings $settings -Force
   ```
4. 이후 GitHub Actions가 5분마다 `agy.json`을 읽어 `usage.json`의 `antigravity_gemini`·`antigravity_claude`에 자동 합산합니다. *(이 방식을 쓸 때는 GitHub Secrets의 `AGY_ACCESS_TOKEN` 등 AGY OAuth 시크릿을 비워 두셔도 됩니다.)*

### 4) `GH_SECRET_PAT` 발급 방법 (리프레시 토큰 자동 저장용, 선택)

1. GitHub 우측 상단 프로필 → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**
2. **Repository access**: `Only select repositories` → **`ai-limit-board`**만 선택
3. **Permissions → Repository permissions**: **`Secrets`** → **Read and write**
4. 발급된 토큰(`github_pat_...` 형식)을 GitHub Secrets의 **`GH_SECRET_PAT`**에 저장

### 5) 동작 테스트 (로컬 & GitHub Actions)

- **로컬 테스트 (토큰 없어도 실행 가능)**:
  ```powershell
  cd C:\Playground\ai-limit-board
  python -m unittest discover -s tests -v
  python scripts/fetch_limits.py --dry-run
  python scripts/update_agy.py --dry-run
  python scripts/update_muse.py --remaining-pct 74 --reset-at "2026-12-27T00:00:00Z" --dry-run
  ```
- **GitHub Actions 수동 실행**:
  저장소 상단 **Actions** 탭 → 좌측 **Update AI Limits** → 우측 **Run workflow** 클릭 → 초록색 체크가 뜨면 Secret Gist의 `usage.json`을 열어 값이 들어왔는지 확인합니다.

---

## ② 뮤즈(Muse)에게 줄 설정 프롬프트

Muse VM이 매번 AI 대화 토큰을 쓰며 보고할 필요 없이, **리눅스 `cron`(5분 주기)으로 조용히 `muse.json`만 갱신**하게 세팅하는 프롬프트입니다.  
아래 `<내아이디>`만 본인 GitHub 아이디로 바꾼 뒤 뮤즈에게 그대로 붙여 넣어 주세요. (`GIST_ID`와 Muse 전용 `GIST_TOKEN`은 프롬프트를 보낸 뒤 따로 안전하게 전달하면 됩니다.)

```text
Muse AI 토큰을 매번 쓰지 말고, VM 내부 리눅스 `cron`(5분 주기)으로 `subscription-status status`를 실행해 `update_muse.py`로 Gist의 `muse.json`만 조용히 업데이트하도록 세팅해 줘.

[세팅 순서]
1. 공개 저장소를 클론한다 (공개 저장소라 GitHub 인증 불필요, python3 3.9+ 확인):
   `git clone https://github.com/<내아이디>/ai-limit-board.git ~/ai-limit-board`
2. 비밀 설정 파일 `~/.config/ai-limit-board/env` (권한 `chmod 600`)에 아래 두 줄만 저장한다:
   `GIST_ID=<내가 따로 알려줄 값>`
   `GIST_TOKEN=<내가 따로 알려줄 Muse 전용 gist 토큰>`
   (토큰 값은 파일에만 저장하고 화면이나 로그에 절대 다시 출력하지 마.)
3. `subscription-status status`를 직접 1회 실행해 실제 출력 형식과 `command -v subscription-status` 절대경로를 확인한다.
4. `~/ai-limit-board-muse/muse_push.sh` 래퍼 스크립트를 작성한다:
   - `set -euo pipefail`
   - `~/.config/ai-limit-board/env`를 `set -a; source ...; set +a`로 읽어 환경변수로 내보냄
   - cron 환경은 PATH가 짧으므로 `subscription-status`는 절대경로로 실행
   - 출력에서 주간 남은 %(또는 사용 %)와 리셋 시각을 파싱해 아래처럼 호출:
     `python3 "$HOME/ai-limit-board/scripts/update_muse.py" --gist --remaining-pct <남은%> --reset-at <ISO-8601>`
     (출력에 사용 %만 있으면 `--used-pct <사용%>` 사용)
   - 파싱에 실패하거나 숫자가 비어 있으면 잘못된 값을 올리지 말고 즉시 `exit 1`로 중단
5. 래퍼 스크립트를 수동으로 1회 실행해 `[update_muse] OK`가 나오는지 확인한다.
6. `mkdir -p ~/.cache` 후 `crontab -e`에 기존 항목을 유지하면서 아래 줄을 추가한다:
   `*/5 * * * * flock -n /tmp/ai-limit-muse.lock /bin/bash $HOME/ai-limit-board-muse/muse_push.sh >> $HOME/.cache/ai-limit-muse.log 2>&1`
   (선택: 주 1회 스크립트 최신화)
   `17 4 * * 1 git -C $HOME/ai-limit-board pull --ff-only >> $HOME/.cache/ai-limit-muse.log 2>&1`

[규칙]
- `muse.json`만 갱신한다. `usage.json`은 절대 건드리지 마.
- 토큰 값은 대화·로그·파일 출력 어디에도 남기지 마.
- 완료 후에는 등록한 `crontab -l` 줄과 첫 실행 결과(남은 %, 리셋 KST 시각, 성공 여부)만 짧게 보고해 줘.
```

> **수동 테스트 예시 (Muse VM 터미널)**:
> ```bash
> GIST_ID=<32자리ID> GIST_TOKEN=<토큰> python3 scripts/update_muse.py --gist --remaining-pct 74 --reset-at "2026-12-27T00:00:00Z"
> ```

---

## ③ 안드로이드 KWGT에서 원형 링 5개 위젯으로 연결하기

### Raw URL 준비 (커밋 해시 제거 + 캐시 우회)

1단계에서 만든 Secret Gist의 `usage.json`을 읽을 주소는 아래와 같습니다. **중간에 긴 커밋 해시가 없어야 항상 최신 값을 읽습니다.**

```text
https://gist.githubusercontent.com/<내아이디>/<GIST_ID>/raw/usage.json?v=$df(mm)$
```

- 끝의 `?v=$df(mm)$`는 GitHub Gist의 5분 CDN 캐시를 우회해 매 분 최신 상태를 반영하기 위한 파라미터입니다.
- **참고**: KWGT JSON 경로는 `$`가 아니라 **점(`.`)으로 시작**합니다 (예: `.items.codex.ring_pct`).

### KWGT 원형 링 5개 만들기 (클릭 순서 그대로)

#### 1단계: 빈 위젯 배치 및 전역 변수(`url`) 1번만 등록
1. 홈 화면 빈 곳 길게 누르기 → **위젯 → KWGT** → 가로 긴 크기(**4×1** 또는 **4×2**) 배치
2. 위젯 탭 → **Create (빈 프리셋 만들기)**
3. **전역(Globals)** 탭 → 오른쪽 위 **`+`** 버튼
   - **이름(Title)**: `url`
   - **유형(Type)**: `텍스트(Text)`
   - 위 Raw URL을 그대로 붙여 넣고 저장! *(한 번만 등록하면 아래 5개 링 수식을 수정할 필요가 없습니다.)*

#### 2단계: 가로 정렬 컨테이너 만들기
1. **항목(Items)** 탭 → **`+` → 스택 그룹(Stack Group)** 추가
2. 스택 그룹 터치 → **레이어(Layer)** 탭 → **스택(Stacking)**을 **`가로 중앙(Horizontal Center)`**, **여백(Margin)**을 `16` 정도로 설정

#### 3단계: 첫 번째 원형 링(Codex) 만들기
스택 그룹 안으로 들어가 **`+` → 오버랩 그룹(Overlap Group)**을 추가한 뒤, 그 안에 4개를 순서대로 넣습니다.

1. **원형 링 (`+` → 진행 바 / Progress)**
   - **진행(Progress)** 탭:
     - 진행(Progress): **`사용자 정의(Custom)`**
     - 최소(Min): `0`, 최대(Max): `100`, 섹션(Sections): `100`
     - **레벨(Level)** 체크 → 우측 상단 **계산기 아이콘** 탭 → 입력:
       ```text
       $wg(gv(url), json, .items.codex.ring_pct)$
       ```
   - **스타일(Style)** 탭: **`원형(Circular)`**, 두께 `10~14`, 크기 `110~125`
   - **색상(Color)** 탭: 모드 `단색(Flat)`, 전경색 `#FF10A37F`, 배경색 `#33FFFFFF`
2. **링 중앙 퍼센트 (`+` → 텍스트 / Text)** — 중앙(`Center`), 크기 `24~28`, 굵게:
   ```text
   $wg(gv(url), json, .items.codex.display_pct)$
   ```
3. **AI 이름 라벨 (`+` → 텍스트 / Text)** — Y 오프셋 `+76`, 크기 `18`, 굵게:
   ```text
   $wg(gv(url), json, .items.codex.short_label)$
   ```
4. **리셋 시각 (`+` → 텍스트 / Text)** — Y 오프셋 `+100`, 크기 `13`, 반투명 흰색 `#B3FFFFFF`:
   ```text
   $wg(gv(url), json, .items.codex.reset_kst)$
   ```

#### 4단계: 4번 복사해서 5개 링 완성하기
방금 만든 **오버랩 그룹**을 복사·붙여넣기 4번 해서 총 5개를 만든 뒤, JSON 키와 링 색상만 아래 표대로 바꿉니다.

| # | AI | 추천 링 색상 | 진행 바 Level (0~100) | 중앙 % 텍스트 | 라벨 | 리셋 시각 (KST) |
|---|---|---|---|---|---|---|
| 1 | **Codex** | `#FF10A37F` (민트) | `$wg(gv(url), json, .items.codex.ring_pct)$` | `$wg(gv(url), json, .items.codex.display_pct)$` | `CDX` | `$wg(gv(url), json, .items.codex.reset_kst)$` |
| 2 | **Claude Code** | `#FFD97757` (테라코타) | `$wg(gv(url), json, .items.claude_code.ring_pct)$` | `$wg(gv(url), json, .items.claude_code.display_pct)$` | `CLD` | `$wg(gv(url), json, .items.claude_code.reset_kst)$` |
| 3 | **AGY Gemini** | `#FF4285F4` (블루) | `$wg(gv(url), json, .items.antigravity_gemini.ring_pct)$` | `$wg(gv(url), json, .items.antigravity_gemini.display_pct)$` | `GEM` | `$wg(gv(url), json, .items.antigravity_gemini.reset_kst)$` |
| 4 | **AGY Claude** | `#FFA855F7` (퍼플) | `$wg(gv(url), json, .items.antigravity_claude.ring_pct)$` | `$wg(gv(url), json, .items.antigravity_claude.display_pct)$` | `AGC` | `$wg(gv(url), json, .items.antigravity_claude.reset_kst)$` |
| 5 | **Muse** | `#FFF59E0B` (앰버) | `$wg(gv(url), json, .items.muse.ring_pct)$` | `$wg(gv(url), json, .items.muse.display_pct)$` | `MUS` | `$wg(gv(url), json, .items.muse.reset_kst)$` |

> **💡 5시간 한도와 주간 한도를 따로 보고 싶다면?**
> 기본 `ring_pct`는 5시간·주간 중 **더 적게 남은(병목) 한도**를 표시합니다. 개별 창은 아래 경로를 쓰세요:
> - 5시간 남은 %: `$wg(gv(url), json, .items.codex.windows.session_5h.remaining_pct)$%`
> - 주간 남은 %: `$wg(gv(url), json, .items.codex.windows.weekly.remaining_pct)$%`

#### 5단계: 마지막 갱신 시각 & 터치 새로고침 추가
1. 최상위 루트 하단에 **텍스트** 추가:
   ```text
   갱신 $wg(gv(url), json, .updated_kst)$
   ```
2. 최상위 루트 **터치(Touch)** 탭 → `+` → **`Kustom 동작(Kustom Action)`** → **`텍스트/RSS/XML 강제 업데이트(Force RSS/Text/XML Update)`**
3. 우측 상단 **저장(💾)** 버튼을 누르고 홈 화면으로 돌아오면 완료입니다!

---

## JSON 표준 스키마 & 상태 코드

Secret Gist 안의 파일 구조는 다음과 같습니다.
- **`usage.json`**: 최상위 `{ schema_version, updated_at, updated_kst, source, items: { codex, claude_code, antigravity_gemini, antigravity_claude, muse } }`
- **`muse.json`**: `items.muse`에 들어가는 단일 항목 객체(bare item) 자체
- **`agy.json`**: `{ schema_version, updated_at, updated_kst, source, antigravity_gemini, antigravity_claude }` (PC `update_agy.py` 첫 푸시 시 자동 생성)

| 필드 | 타입 | 설명 |
|---|---|---|
| `remaining_pct` | `number \| null` | 남은 한도(%, 소수 1자리). 미설정/오류 시 `null` |
| `ring_pct` | `integer (0~100)` | KWGT 원형 진행 바 전용 정수(오류 시에도 `0` 보장) |
| `display_pct` | `string` | 화면 표시 문자열 (예: `"76%"`, 미설정 시 `"--"`) |
| `reset_at` | `string \| null` | 리셋 시각 ISO-8601 UTC (예: `"2026-12-20T18:00:00Z"`) |
| `reset_kst` | `string` | KWGT 바로 표시용 한국 시각 (예: `"12/21 03:00"`) |
| `updated_at` / `updated_kst` | `string \| null` | 마지막 갱신 시각 (UTC / KST) |
| `bottleneck_window` | `"session_5h" \| "weekly" \| null` | 5시간·주간 중 더 빡빡한 기준 창 |
| `windows` | `object` | `session_5h`, `weekly` 각각의 `remaining_pct`, `used_pct`, `reset_at`, `reset_kst` |
| `status` | `string` | `ok`(정상), `stale`(일시 오류로 직전 값 유지), `unconfigured`(토큰 미등록), `waiting_push`(Muse 첫 푸시 대기), `error`(조회 실패) |

---

## 문제 해결 (FAQ)

- **위젯에 `--`만 떠요**
  1. 브라우저에서 `https://gist.githubusercontent.com/<내아이디>/<GIST_ID>/raw/usage.json`을 열어 JSON이 정상 표시되는지 확인하세요.
  2. Secret Gist 안의 `usage.json`에서 해당 AI의 `status`와 `error` 항목을 확인하거나, Actions 로그의 `err=` 코드를 보세요.
- **`HTTP 401 인증 실패`가 떠요**
  - Access Token 만료 또는 1회용 Refresh Token이 다른 기기에서 이미 소비된 경우입니다. 새 토큰을 GitHub Secrets에 갱신하고 `GH_SECRET_PAT` 등록을 권장합니다.
- **`HTTP 429 요청 한도 초과`가 떠요**
  - 5분 주기 실행 중 가끔 발생할 수 있습니다. `fetch_limits.py`는 직전 정상 값을 `stale` 상태로 유지하므로 위젯이 비워지지 않고 다음 주기에 자동 복구됩니다.
- **5분마다 정확히 안 돌아요**
  - GitHub Actions `schedule`은 best-effort라서 혼잡 시 몇 분 늦거나 건너뛸 수 있습니다.
- **60일 뒤 갑자기 자동 실행이 멈췄어요**
  - 공개 저장소 무활동 자동 중지 정책입니다. 워크플로에 일 1회 keepalive 단계가 들어 있지만, 그래도 멈췄다면 **Actions** 탭 → **Update AI Limits** → **Enable workflow**를 클릭하세요.
- **Muse 링만 안 바뀌어요**
  - Muse VM에서 `crontab -l`과 `tail -n 30 ~/.cache/ai-limit-muse.log`를 확인해 `muse_push.sh`가 `[update_muse] OK`를 남기는지 점검하세요.
