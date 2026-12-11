# LiteLLM 포크 커스터마이징 내역 (1.112.1-fix1)

> **기준**: upstream `v1.112.1` (커밋 `acce1a113d`) 위에 얹은 브랜치 `1.112.1-fix1`
> **원본**: `1.80.11-fix1` (upstream `v1.80.11-stable` + 커밋 20개)의 커스터마이징을 다시 적용한 것
> **전체 diff**: `git diff v1.112.1..1.112.1-fix1`

1.80.11 이후 업스트림이 같은 기능을 여럿 직접 구현했다. 이 브랜치는 업스트림 구현이 있으면 그것을 쓰고, 없는 부분만 얹는다. 그래서 1.80.11-fix1과 구현 방식이 다른 항목이 있다. 아래 표의 "방식"을 먼저 볼 것.

---

## 1. 한눈에 보기

| # | 커스터마이징 | 방식 | 주요 파일 |
|---|---|---|---|
| 1 | 세션 토큰을 쿠키에 두지 않음 (sessionStorage 전용) | 포크 구현 | `ui_sso.py::set_session_token_cookie`, `cookieUtils.ts` |
| 2 | 세션 만료 | **업스트림 사용** (`LITELLM_UI_SESSION_DURATION`) | `login_utils.py::encode_ui_session_jwt` |
| 3 | 세션 갱신 `POST /session/refresh` + 만료 타이머·자동 갱신 | 포크 구현 | `session_endpoints.py`, `Navbar/SessionTimer/` |
| 4 | 단일 세션 (동시 로그인 차단) | 포크 구현, 업스트림 폐기 함수 재사용 | `login_utils.py::end_other_ui_sessions` |
| 5 | 서버 측 로그아웃 | **업스트림 사용** (`POST /session/logout`) | 변경 없음 |
| 6 | 로그인 실패 계정 잠금 | 포크 구현 | `auth/login_lockout.py`, `auth/unblock_user.py` |
| 7 | 비밀번호 정책 | 업스트림 정책 + 포크 추가 규칙 | `auth/password_policy.py` |
| 8 | 초대 링크 일회성 | **업스트림 사용**, 클레임 후 자동 로그인만 제거 | `OnboardingForm.tsx` |
| 9 | 민감 필드 응답 제거, 키 삭제 시 캐시 무효화 | **업스트림 사용** | 변경 없음 |
| 10 | 다른 곳에서 로그인하면 기존 탭 강제 로그아웃 | 포크 구현 | `networking.tsx::handleError` |
| 11 | 파일 로깅 (회전·보존·시간대) | 포크 구현 | `litellm/_logging.py` |
| 12 | 임베딩 기본 `encoding_format` | **업스트림 사용** (`LITELLM_DEFAULT_EMBEDDING_ENCODING_FORMAT`) | 변경 없음 |
| 13 | Docker: 전용 계정 `appusr`(1000), `/var/log/litellm`, UI 빌드 메모리 | 포크 구현 | `litellm/deploy/docker/Dockerfile` |

적용하지 않은 것은 §6에 있다.

---

## 2. 인증 / 세션

### 2.1 세션의 정체

대시보드 로그인은 팀 `litellm-dashboard` 소속 가상 키(세션 키)를 하나 만들고, 그 키를 담은 JWT(세션 토큰)를 브라우저에 준다. 대시보드의 모든 API 호출은 세션 키를 `Authorization: Bearer`로 보낸다. 그래서 **세션의 생사는 세션 키가 DB에 있는지, 만료됐는지로 결정된다.** 단일 세션, 갱신, 로그아웃은 전부 이 키를 지우거나 만료 시각을 바꾸는 것으로 구현한다.

1.80.11-fix1은 JWT에 `jti`를 넣고 사용자 metadata의 `active_token_jti`와 대조했다. 이 브랜치에는 그 방식이 없다. 업스트림이 JWT 검증을 Rust 코어로 옮겨 끼워 넣을 자리가 없고, 세션 키만으로 같은 동작이 나오기 때문이다.

### 2.2 쿠키 없이 sessionStorage만 사용

- 서버: `ui_sso.py::set_session_token_cookie`가 아무것도 설정하지 않는다. 모든 로그인 경로가 이 함수를 거치므로 한 곳만 바꿨다.
- 토큰 전달: `/v2/login`은 응답 본문의 `token`. SSO와 HTML 폼 `/login`은 리다이렉트라 본문이 없으므로 일회용 코드로 넘긴다 (`ui_sso.py::login_code_redirect` → `/ui/login?code=...` → 로그인 페이지가 `POST /v3/login/exchange`로 교환). 코드는 60초, 1회용이다.
- `/v3/login/exchange`의 `control_plane_url` 조건을 없앴다. 이 조건이 있으면 일반 배포에서 SSO 로그인이 끝나지 않는다.
- UI: `cookieUtils.ts`에서 `token`만 sessionStorage로 읽고 쓴다. `getCookie("token")`, `getCookieFromDocument("token")`, `storeLoginToken`, `clearTokenCookies`의 이름과 호출부는 그대로다.

알아둘 동작:

- 토큰이 탭 단위다. 새 탭은 다시 로그인해야 하고, 그 로그인이 기존 탭의 세션을 끝낸다(§2.4). 탭 복제는 sessionStorage가 복사되어 같은 세션을 쓴다.
- 일회용 코드는 Redis가 없으면 워커 메모리에 저장된다. 워커가 여럿이고 Redis가 없으면 SSO 로그인이 간헐적으로 실패한다. 아이디·비밀번호 로그인은 영향 없다.
- **쿠키를 읽는 업스트림 기능은 동작하지 않는다**: MCP 대화형 로그인(`byok_oauth_endpoints.py::session_identity_from_cookie`), `/login/resume`, SSO의 same-origin `return_to` 복귀.

### 2.3 세션 만료와 갱신

- 수명은 업스트림 변수 `LITELLM_UI_SESSION_DURATION`(기본 `24h`, 예: `20m`)이다. **1.80.11-fix1의 `LITELLM_TOKEN_EXPIRY_MINUTES`는 읽지 않는다.**
- `encode_ui_session_jwt`가 `exp`와 함께 `session_duration_seconds`(전체 수명)를 토큰에 넣는다. 대시보드는 이 값으로 "절반"을 계산한다.
- `POST /session/refresh` (`session_endpoints.py::session_refresh`): 세션 키로 인증하고 본문에 현재 세션 토큰을 보낸다. 서버는 토큰 서명과 만료, 토큰 안의 키가 요청한 키와 같은지 확인한 뒤 키의 `expires`를 지금부터 한 수명 뒤로 옮기고 같은 `exp`의 토큰을 다시 발급한다. 키 자체는 바뀌지 않는다.
- 새 라우트라 허용 목록 세 곳에 추가했다: `_types.py`(internal user 라우트), `route_checks.py`, `runtime/backend/routes/allowlist.py`.

대시보드 타이머 (`Navbar/SessionTimer/useSessionWatch.ts`)는 Open WebUI 포크(`0.13.5-fix1.2`)와 같은 규칙이다.

| 규칙 | 값 |
|---|---|
| 자동 갱신 조건 | `keydown`·`click`·`touchstart`·`scroll`(capture) 발생 시 남은 시간이 수명의 절반 이하 |
| 제외 | `mousemove` |
| 시도 간격 | 최소 10초 |
| 갱신 실패 | 401이면 로그아웃, 그 외는 세션 유지 후 재시도 |
| 만료 임박 모달 | 60초 전 (수명 60초 이하면 10초 전), 탭이 보일 때만 |
| 수동 연장 버튼 | 10초 쿨다운 |
| 시계차 보정 | 서버가 방금 발급한 토큰의 `exp − session_duration_seconds`를 서버 현재 시각으로 보고 차이를 sessionStorage에 저장 (`sessionClock.ts`). `isJwtExpired`도 이 값을 쓴다 |
| 탭 동기화 | `BroadcastChannel('session-token')`. 같은 세션 키의 토큰만 채택 |

Open WebUI와 다른 점: 갱신해도 세션 키가 바뀌지 않으므로 한 탭의 갱신이 다른 탭을 끊지 않는다. 탭 동기화는 카운트다운을 맞추는 용도다. 웹소켓이 없어 소켓 토큰 교체도 없다.

타이머는 `DashboardHeader.tsx`와 `navbar.tsx` 두 헤더에 마운트한다. 한 페이지는 둘 중 하나만 그린다.

갱신은 화면을 새로 고치지 않는다. sessionStorage의 토큰만 바꾸고, 세션 키가 그대로라 데이터를 다시 불러오는 곳도 없다. 업스트림의 Aria 에이전트(`liteadmin/LiteAdmin.tsx`, `useLiteAdmin.ts`)만 세션을 토큰 문자열로 식별해서 갱신 때 대화가 초기화됐는데, 세션 키로 식별하도록 바꿨다. 새 코드가 세션을 토큰 문자열 전체로 비교하면 같은 문제가 다시 생긴다: `grep -rn 'getCookie("token") ===' litellm/ui/litellm-dashboard/src`

### 2.4 단일 세션

`login_utils.py::end_other_ui_sessions`가 세션 키 발급 직전에 그 사용자의 기존 세션 키를 전부 폐기한다 (업스트림 `revoke_ui_session_keys` 재사용). 호출 지점은 세 곳: `_sign_in`의 관리자 분기, DB 사용자 분기, `ui_sso.py`의 SSO 키 발급 직전.

기존 세션은 다음 API 호출에서 401(`Authentication Error, Invalid API key provided.`)을 받는다. 대시보드는 그 오류를 보면 세션 키가 실제로 거부되는지 `/management/v1/users/me`로 확인한 뒤 로그아웃한다 (`networking.tsx::handleError`). 확인 없이 오류 문구만 보면 다른 키를 시험하다 난 오류로도 로그아웃된다.

로그아웃은 페이지를 새로 고치므로 그 순간의 토스트는 읽을 수 없다. 그래서 사유를 sessionStorage에 남기고(`utils/sessionNotice.ts`) 로그인 페이지가 "You were logged out because this account signed in somewhere else."를 한 번 보여 준다.

`EXPERIMENTAL_UI_LOGIN`(DB 키 없이 암호화 토큰을 쓰는 모드)에서는 폐기할 키가 없어 단일 세션과 갱신이 적용되지 않는다.

### 2.5 로그인 실패 계정 잠금

`auth/login_lockout.py`. 업스트림 `login_throttle`(접속 IP 기준, 메모리 또는 Redis)과 별개로 계정 기준으로 센다. 상태는 사용자 `metadata`의 `failed_login_attempts`, `login_locked_until`에 저장하므로 워커 수나 재시작과 무관하다.

- `MAX_LOGIN_ATTEMPTS`(미설정이면 세지 않음)회 연속 실패하면 `LOGIN_LOCKOUT_MINUTES`(기본 15)분 잠근다. 잠긴 동안은 맞는 비밀번호도 403(`param=account_locked`).
- 실패 응답 메시지에 `Remaining attempts: N` 또는 `Account locked for N minutes.`가 붙는다.
- 성공하면 두 값을 지운다.
- 환경변수 관리자(`UI_USERNAME`/`UI_PASSWORD`) 로그인은 사용자 행이 없어 잠기지 않는다.
- 수동 해제: `python -m litellm.proxy.auth.unblock_user <user_id 또는 이메일>`. 패키지 안에 있어 이미지에 포함된다. 1.80.11-fix1의 `scripts/unblock_user.py`를 대체한다.

`_sign_in`의 삽입 지점은 세 곳: 비밀번호 확인 전(잠금 검사), 성공 분기(초기화), 실패 분기(카운트).

### 2.6 비밀번호 정책

업스트림 정책(`general_settings.password_policy_*`: 기본 12자, 대·소문자·숫자·특수문자, HIBP 유출 조회)에 포크 규칙을 더했다. `password_policy.py::_policy_violations` 한 곳이라 `/user/update`, `/user/bulk_update`, `/user/password/change`, 초대 링크 클레임에 모두 적용된다.

| 포크 규칙 | 비고 |
|---|---|
| 연속 문자 4자 이상 금지 (1234, dcba) | 대소문자 무시 |
| 같은 문자 4회 연속 금지 | |
| `PASSWORD_BLACKLIST` 단어 금지 (기본 `admin,password`) | 대소문자 무시 (1.80.11-fix1은 구분했다) |
| 계정 ID·이메일·이메일 앞부분(4자 이상) 포함 금지 | 대소문자 무시. 호출부가 계정을 아는 경로만 |
| 글자 1자 이상 | 대·소문자 규칙을 둘 다 끈 경우에만 의미가 있다 |

1.80.11-fix1과 같은 수준(8자, 대소문자 구분 없이 글자 1자)으로 맞추려면 config에 다음을 넣는다.

```yaml
general_settings:
  password_policy_min_length: 8
  password_policy_require_uppercase: false
  password_policy_require_lowercase: false
  password_policy_check_breached_passwords: false   # 폐쇄망: HIBP에 접속할 수 없다
```

### 2.7 초대 링크

업스트림이 일회성(15분짜리 온보딩 JWT, 트랜잭션, 재사용 거부)을 구현했다. 포크는 `OnboardingForm.tsx`에서 클레임 성공 후 자동 로그인을 없애고 로그인 페이지로 보내는 것만 유지한다.

---

## 3. 파일 로깅

`litellm/_logging.py::build_log_file_handler`. `LITELLM_LOG_FILE`을 설정하면 자정마다 회전하는 파일 핸들러가 붙고, 회전된 파일은 gzip으로 압축된다(`litellm.log.2026-12-10.gz`).

| 변수 | 기본값 | 내용 |
|---|---|---|
| `LITELLM_LOG_FILE` | 없음 | 로그 파일 경로. 상위 디렉터리는 자동 생성 |
| `LITELLM_LOG_ROTATION_DAYS` | 1 | 회전 주기(일) |
| `LITELLM_LOG_RETENTION_DAYS` | 14 | 보관할 압축 파일 수. 넘치면 오래된 것부터 지운다 |
| `LITELLM_LOG_TIMEZONE` | `Asia/Seoul` | 타임스탬프 시간대. 모르는 이름이면 Asia/Seoul |

- `JSON_LOGS=true`면 파일도 JSON이다.
- 파일에는 색상 코드가 없고 시크릿 마스킹이 적용된다.
- 회전 시점은 컨테이너 로컬 자정이다(`TZ`). `LITELLM_LOG_TIMEZONE`은 표기에만 쓰인다.
- 회전은 자정이 지난 뒤 첫 로그가 찍힐 때 일어난다. 재시작해도 건너뛰지 않는다(파일 수정 시각으로 판단).
- 압축은 그 로그를 찍던 요청 안에서 동기로 돈다. 하루치가 수백 MB면 자정 직후 요청 하나가 몇 초 늦어진다.
- 압축에 실패하면(디스크 부족 등) 그날 파일은 `litellm.log.2026-12-10`처럼 압축 없이 남고 stderr에 한 줄이 찍힌다. 이렇게 남은 파일과 이전 버전이 만든 비압축 파일은 보관 개수에 포함되지 않아 자동으로 지워지지 않는다.
- 파일 핸들러는 루트 로거에만 붙는다. 1.80.11-fix1처럼 LiteLLM 로거에도 같이 붙였던 이 브랜치의 초기 커밋은 모든 줄을 파일에 두 번씩 썼다.
- 워커마다 파일을 따로 연다. 워커가 여럿이면 먼저 회전한 워커만 새 파일에 쓰고 나머지 워커의 로그는 재시작 전까지 사라지므로(표준 라이브러리 코드로 판단, 실측하지 않음), 파일 로그를 쓸 때는 워커를 하나만 둔다.
- JSON 로그는 환경 변수 `JSON_LOGS=true`로 켠다. config.yaml의 `litellm_settings.json_logs`로 켜면 업스트림이 로거의 핸들러를 모두 갈아 끼우면서 파일 핸들러도 떨어진다.

---

## 4. Docker

`litellm/deploy/docker/Dockerfile` (업스트림이 루트 `Dockerfile`을 이 경로로 옮겼다).

| delta | 내용 |
|---|---|
| 실행 계정 | 업스트림 UID 65532 대신 `appusr:appgrp` (1000:1000) |
| `/var/log/litellm` | 생성 후 `appusr` 소유. 볼륨을 마운트해서 쓴다 |
| `UI_BUILD_NODE_OPTIONS` | UI 빌드 스테이지의 Node 힙을 4GB로. 기본 2GB로는 `next build`가 메모리 부족으로 죽는다 |

**이미지 빌드에는 메모리가 많이 든다.** 업스트림 Dockerfile이 Rust 확장을 release 프로필로 컴파일한다. Docker VM 메모리 8GB에서는 `litellm-python-bridge` 컴파일이 OOM으로 죽는다(`signal: 9, SIGKILL`). 16GB 이상을 주거나 CI 러너에서 빌드한다.

`litellm/deploy/compose/docker-compose.yml`: 이미지 태그 `ax/litellm:1.112.1-fix1`, `TZ=Asia/Seoul`, `LITELLM_LOG=INFO`, `LITELLM_LOG_FILE`, 로그 볼륨.

빌드 (저장소 루트에서):

```bash
docker build -f litellm/deploy/docker/Dockerfile -t ax/litellm:1.112.1-fix1 .
```

이 Dockerfile은 UI를 소스에서 빌드하므로 `litellm/proxy/_experimental/out`을 다시 빌드해 커밋할 필요가 없다.

### 4.1 반입용 이미지 (덮어쓰기 빌드)

위 Dockerfile을 빌드할 메모리가 없을 때는 `litellm/deploy/docker/build_fork_overlay.sh`를 쓴다. 같은 업스트림 버전의 공식 이미지(`ghcr.io/berriai/litellm:v1.112.1`, 다이제스트 고정)에 포크가 바꾼 Python 파일, 호스트에서 빌드한 대시보드, 실행 계정 변경만 덮어쓴다(`Dockerfile.fork-overlay`). 포크가 Rust 코드나 의존성(`uv.lock`, `pyproject.toml`)을 바꾸면 내용이 달라지므로 스크립트가 거부한다. 업스트림 버전을 올리면 `UPSTREAM_TAG`와 `Dockerfile.fork-overlay`의 `UPSTREAM_IMAGE`를 함께 바꾼다.

```bash
litellm/deploy/docker/build_fork_overlay.sh     # 저장소 상위 디렉터리에 이미지 파일과 900MB 분할 zipx 생성
```

| 항목 | 값 |
|---|---|
| 이미지 | `ax/litellm:1.112.1-fix1`, `linux/amd64` |
| 빌드 기준 커밋 | `1f68e5a19d` — 로드 후 `docker run --rm --entrypoint sh ax/litellm:1.112.1-fix1 -c 'echo $LITELLM_FORK_REVISION'`로 확인 |
| 이미지 파일 | `ax-litellm-1.112.1-fix1-linux-amd64` (확장자 없음. 내용은 gzip으로 압축한 `docker save` 결과) |
| 이미지 파일 sha256 | `a520e64e06e559c4f1cbe0a865ba917909b8b6ea3803f515203fc3eedb133d5f` |
| 분할 파일 | `ax-litellm-1.112.1-fix1.zx01` (899,999,744바이트), `ax-litellm-1.112.1-fix1.zipx` — 이미지 파일을 무압축 zip으로 담아 900MB 단위로 나눈 것 |
| `.zx01` sha256 | `a043b95bcc5b13d8eb18e73a5510fc7d0fa745e54a4d54eef097b113ad50ea76` |
| `.zipx` sha256 | `b4022e6a97ab69070ca55f11e1c2551781ad241041a6b3b276602bc5a1f31a76` |

서버에서 올리기: 분할 파일 두 개를 같은 디렉터리에 두고 압축을 풀면 이미지 파일이 나온다.

```bash
sha256sum ax-litellm-1.112.1-fix1-linux-amd64     # 위의 이미지 파일 값과 비교
docker load -i ax-litellm-1.112.1-fix1-linux-amd64
```

분할 파일은 macOS의 `zip -0 -s 878906k`로 만든 뒤 `.z01`/`.zip`을 `.zx01`/`.zipx`로 이름만 바꾼 것이다. 분할 파일을 다시 합쳐 풀었을 때 이미지 파일의 sha256이 같은 것을 확인했다.

이 이미지를 amd64 에뮬레이션으로 PostgreSQL과 함께 띄워 확인했다(compose와 같은 `read_only`, `cap_drop: ALL`): x86_64에서 `appusr`(1000)로 기동, 쿠키 없는 로그인, `/session/refresh` 200, 두 번째 로그인 뒤 첫 세션 401, 대시보드 응답과 갱신 코드 포함, `unblock_user` 실행, KST 파일 로그.

---

## 5. 환경 변수

| 변수 | 출처 | 1.80.11-fix1에서 |
|---|---|---|
| `LITELLM_UI_SESSION_DURATION` (예: `20m`) | 업스트림 | `LITELLM_TOKEN_EXPIRY_MINUTES=20` **이름과 형식이 바뀜** |
| `MAX_LOGIN_ATTEMPTS`, `LOGIN_LOCKOUT_MINUTES` | 포크 | 동일 |
| `PASSWORD_BLACKLIST` | 포크 | 동일 (대소문자 무시로 바뀜) |
| `LITELLM_LOG_FILE`, `LITELLM_LOG_ROTATION_DAYS`, `LITELLM_LOG_RETENTION_DAYS`, `LITELLM_LOG_TIMEZONE` | 포크 | 동일 |
| `LITELLM_DEFAULT_EMBEDDING_ENCODING_FORMAT` | 업스트림 | `EMBEDDING_ENCODING_FORMAT` **이름이 바뀜** |
| `APP_USER`, `APP_PASSWORD`, `APP_DB`, `DB_HOST`, `DB_PORT` | 포크 | 동일 (`unblock_user` 전용) |

예시는 `litellm/deploy/docker/.env.example`에 있다.

---

## 6. 1.80.11-fix1에서 적용하지 않은 것

| 항목 | 이유 |
|---|---|
| `/user/new`의 `password` 필드 | 업스트림이 명시적으로 거부한다(초대 링크로 본인이 설정). 관리자가 비밀번호를 지정하려면 `/user/update`를 쓴다. 이 경우 다음 로그인에서 비밀번호 변경이 강제된다 |
| JTI (`active_token_jti`) | §2.1 |
| `POST /v2/logout`, `POST /refresh_token` | 업스트림 `/session/logout`, 포크 `/session/refresh`로 대체 |
| 기동 시 `prisma generate` + `prisma db push --accept-data-loss` | 업스트림이 기동 시 마이그레이션을 적용한다. `db push`는 스키마에 없는 컬럼을 지운다 |
| Prisma arm64·musl 바이너리 타깃 | 새 Dockerfile은 빌드하는 아키텍처에 맞는 엔진을 받는다 |
| `.env` 커밋, `.dockerignore`에서 `.env` 제외 해제 | 이미지에 `.env`가 들어간다. `.env.example`에 예시만 둔다 |
| `datetime.utcnow()` 교체 | 기능 변경이 아니고 업스트림 코드가 크게 바뀌었다 |
| `PROJECT_STRUCTURE.md`, 온보딩 한국어 오류 화면 | 구조가 바뀌어 내용이 맞지 않는다. 오류 화면은 업스트림 `OnboardingErrorView`를 쓴다 |
| 포매터 차이, 문서 마크다운 정리 | 기능과 무관 |

---

## 7. 검증 (2026-12-04)

공식 `ghcr.io/berriai/litellm:v1.112.1` 이미지에 이 브랜치의 변경 파일과 새로 빌드한 대시보드를 덮어씌워 PostgreSQL 16과 함께 띄우고 확인했다. `LITELLM_UI_SESSION_DURATION=3m`, `MAX_LOGIN_ATTEMPTS=3`, `LOGIN_LOCKOUT_MINUTES=1`.

| 항목 | 결과 |
|---|---|
| `/v2/login` | `Set-Cookie` 없음, 본문에 토큰, `exp`가 180초 뒤, `session_duration_seconds=180` |
| 단일 세션 | 두 번째 로그인 뒤 첫 세션 키 401, 사용자당 세션 키 1개 |
| `/session/refresh` | 200, 같은 키, 키의 `expires`와 새 토큰의 `exp`가 같은 시각. 폐기된 키·남의 토큰은 401, 마스터 키는 403 |
| `/session/logout` | 이후 그 키 401 |
| 비밀번호 정책 | 길이·연속·반복·금지어·계정명·글자 없음 각각 400. `/user/new`의 `password`는 422 |
| 초대 링크 | 클레임 200, 같은 링크 재사용 401 |
| 계정 잠금 | 3회 실패 → 남은 횟수 안내 → 잠금 → 맞는 비밀번호 403 → `unblock_user`로 해제 → 로그인. metadata는 JSON 객체로 저장되고 기존 키가 보존됨 |
| HTML 폼 `/login` | `/ui/login?code=...`로 303, 코드 교환 200, 재사용 401, 쿠키 없음 |
| 파일 로그 | `/var/log/litellm/litellm.log`에 KST 타임스탬프, 마스터 키 문자열 없음 |
| 파일 로그 회전 (2026-12-11) | 이틀 전 날짜의 로그 파일을 둔 채 기동하면 첫 로그에서 `litellm.log.2026-12-09.gz`로 넘어가고 압축을 풀면 원래 내용 그대로. 새 파일에는 줄이 한 번씩만 찍힘. 일반·`JSON_LOGS=true` 둘 다 |
| 브라우저: 저장 위치 | 로그인 후 sessionStorage에 토큰, `document.cookie`에 토큰 없음 |
| 브라우저: 자동 갱신 | 절반 전에는 클릭·키 입력에도 호출 없음. 절반 뒤 `mousemove`만으로는 호출 없음. 스크롤 한 번에 `/session/refresh` 1회, 카운트다운 01:23 → 02:58 |
| 브라우저: 갱신 시 화면 | 문서 재로드 없음, 표의 DOM 노드 유지, 요청은 `/session/refresh` 1건. Aria 입력창과 입력 중인 글 유지 |
| 브라우저: 만료 임박 | 58초 남았을 때 모달, Extend 클릭 후 닫히고 178초로 복귀 |
| 브라우저: 다른 곳 로그인 | 다음 페이지 이동에서 로그인 페이지로 이동, 사유 안내 표시 |
| 브라우저: 무활동 만료 | 178초 뒤 로그인 페이지, 토큰 삭제 |
| 브라우저: 초대 링크 | 비밀번호 설정 후 로그인 페이지로 이동, 새 비밀번호로 로그인 |

단위 테스트: 백엔드 `tests/unit/proxy/{auth,management_endpoints,proxy_server}`와 `tests/unit/test_logging.py` 통과. 대시보드 vitest 전체에서 실패는 `skillInstall.test.ts` 3건뿐이고 업스트림 원본에서도 같다.

실행 계정 변경은 공식 이미지 위에 같은 명령(`addgroup`/`adduser`, `chown`, `USER appusr:appgrp`, `nginx -t`)을 재현한 이미지로 확인했다. compose와 같은 제약(`read_only`, `cap_drop: ALL`, tmpfs)에서 UID 1000으로 기동하고, 로그 볼륨에 파일을 쓰고, 로그인과 `unblock_user`가 동작한다.

확인하지 못한 것: 이 브랜치의 Dockerfile로 처음부터 만든 이미지(로컬 Docker VM 8GB에서 Rust 컴파일이 OOM. UI 빌드 스테이지까지만 통과), SSO 실연동, 리버스 프록시 뒤 동작, 워커 여러 개.

---

## 8. 다음 버전으로 올릴 때

1. 업스트림이 이 문서의 포크 구현 항목을 직접 구현했는지 먼저 확인한다. 있으면 포크 코드를 버린다.
2. 세트로 움직이는 것:
   - 쿠키 제거: `set_session_token_cookie` ↔ `login_code_redirect` ↔ `/v3/login/exchange` 조건 ↔ `cookieUtils.ts`
   - 갱신: `/session/refresh` + 허용 목록 세 곳 ↔ `session_duration_seconds` 클레임 ↔ `SessionTimer`
   - 단일 세션: `end_other_ui_sessions` 호출 세 곳 ↔ `handleError`
3. 업스트림이 `set_cookie`로 토큰 쿠키를 다시 넣는 경로를 추가하지 않았는지 확인한다: `grep -rn 'set_cookie' litellm/proxy | grep -i token`
4. 새 로그인 경로가 생기면 `end_other_ui_sessions`를 거치는지 확인한다: `grep -rn 'team_id="litellm-dashboard"\|UI_TEAM_ID' litellm/proxy`
