# 🚀 밤톨이의 하루 — 공개 웹 배포 안내 (Vercel, 약 2분)

초음파·육아 사진 한 장을 올리면 **Gemini Vision이 참고용으로 읽어 주는** 공개 웹앱입니다.
기존 Pickle 미니앱(`work/baby_vision_mvp/`)은 그대로 두고, 공개 배포용 번들을 `work/baby_vision_web/`에 따로 만들었습니다.

| 파일 | 역할 |
|---|---|
| `public/index.html` | 공개 웹 화면 하나 (외부 CDN·폰트·스크립트 없음). 가족 비밀번호 잠금 화면 + 사진을 캔버스로 긴 변 1024px · JPEG 품질 0.78로 줄여 `/api/analyze`로 전송, 결과를 입력칸(임신 주수·BPD·AC·FL·EFW·심박수)에 자동 채움. 기록은 가족 클라우드(Neon Postgres)에 저장하고 이 기기 `localStorage`에도 복사본을 둠 + JSON/CSV 내보내기·삭제 |
| `api/analyze.py` | Vercel Python Serverless Function이자 Flask 앱(`app`). `GET /api/health`, `POST /api/analyze`, 가족 비밀번호 인증(`/api/auth/login`·`/api/auth/logout`·`/api/auth/me`), 기록·설정(`/api/records`·`/api/records/bulk`·`/api/settings`) 담당. 키·비밀번호·DB 주소는 환경변수에서만 읽음 |
| `vercel.json` | `/api/health` 와 `/api/(.*)` → `api/analyze.py` 리라이트(새 엔드포인트도 같은 함수로), 함수 최대 실행 30초, API `no-store` 헤더 |
| `requirements.txt` | `Flask`, `requests`, `psycopg[binary]` (Vercel이 자동 설치) |
| `.env.example` | 환경변수 **이름만** 적어 둔 예시 (값 없음) |
| `test_gemini_web.py` | 키 없이 도는 단위 테스트 (프롬프트·요청·정규화·오류·라우트·가족 비밀번호 인증·Neon DB 레이어(가짜 DB)·정적 HTML·설정 파일 검증) |
| `test_one_photo.py` | 키를 받은 직후 실제 사진 1장으로 바로 확인하는 CLI 헬퍼 |

---

## 1. 준비물

- Google AI Studio에서 발급한 **Gemini API 키** 1개 (키 값은 이 저장소·파일·메시지 어디에도 적지 않습니다)
- Vercel 계정 (무료 Hobby 플랜으로 충분)

## 2. 배포 — Vercel CLI (약 2분)

> 준비물: Google AI Studio에서 발급한 **Gemini API 키** 1개, Vercel 계정(무료 Hobby로 충분), `npx`가 들어 있는 **Node.js 18 이상**(터미널에서 `node -v`로 확인).
> 키 값은 저장소·파일·메시지·Git 어디에도 적지 않고, 아래 **3)에서 Vercel 대시보드에만** 붙여넣습니다.

### 1) 로그인 (처음 한 번)

```bash
cd work/baby_vision_web
npx vercel login          # 브라우저가 열리면 Vercel 계정으로 승인
```

### 2) 배포

```bash
npx vercel --prod         # 첫 실행: 질문에 아래처럼 답하면 끝
```

- 처음 실행에서 물어보는 질문은 모두 기본값으로 진행합니다.
  - `Set up and deploy?` → **Y**
  - `Which scope?` → 내 계정 선택
  - `Link to existing project?` → **N**
  - `What's your project's name?` → 원하는 이름 입력 후 Enter
  - `In which directory is your code located?` → **./** (현재 폴더)
  - `Want to modify these settings?` → **N** (Framework Preset: **Other**, Root Directory: 현재 폴더, Output Directory: 비움 → `public/`가 정적으로 서비스됨, Build Command: 없음)
- 배포가 끝나면 주소가 나옵니다: `https://<프로젝트이름>.vercel.app`

### 3) Vercel 대시보드에서 환경변수 `GEMINI_API_KEY` 등록 → Redeploy (딱 1회)

1. https://vercel.com/dashboard → 방금 만든 프로젝트 클릭
2. **Settings → Environment Variables**
3. **Key**: `GEMINI_API_KEY` · **Value**: 발급받은 키를 붙여넣기 → Environments: Production, Preview, Development 모두 체크 → **Save**
4. (선택) 모델을 바꾸고 싶으면 `GEMINI_MODEL` = `gemini-2.5-flash` (기본값) 또는 다른 모델명을 같은 방법으로 등록
5. **Deployments → 맨 위 배포 → ⋯ → Redeploy** → 확인 창에서 **Redeploy**
   - 환경변수는 **새 배포부터** 적용됩니다. 환경변수를 저장한 뒤 Redeploy를 빼먹으면 화면에 노란 배너(“AI 판독이 아직 준비되지 않았어요”)가 그대로 보입니다.

> 대시보드에서 GitHub 저장소를 Import해 배포해도 똑같습니다. Import 화면에서 Root Directory를 `work/baby_vision_web`으로 지정하고, Deploy 전에 Environment Variables에 `GEMINI_API_KEY`를 먼저 넣으세요.

### 4) 가족 비밀번호(APP_PASSCODE) + Neon Postgres 연결 — 다른 기기와 기록 함께 보기

1. Vercel 프로젝트 → **Storage** → **Create Database** → **Neon** 선택 → Continue
   - Terms of Service: **Accept and Create**
   - Configuration and Plan: Region은 **Singapore (Southeast) sin1** (한국에서 가장 가까움), Managed Better Auth는 끔, Plan은 **Free** (신용카드 없음) → Continue
   - Confirmation: Resource Name을 정하고 **Create** → 프로비저닝이 끝나면 **Continue**
   - Connect a Project: Project=`baby-vision-web`, Environments=`Production, Preview` 그대로 → **Connect**
2. Neon이 자동으로 넣어 주는 환경변수(이름만 확인, 값은 비밀): `POSTGRES_URL`, `DATABASE_URL`, `POSTGRES_URL_NON_POOLING`, `DATABASE_URL_UNPOOLED`, `PGHOST`, `PGHOST_UNPOOLED`, `PGUSER`, `PGDATABASE`, `PGPASSWORD`, `POSTGRES_USER`, `POSTGRES_HOST`, `POSTGRES_PASSWORD`, `POSTGRES_DATABASE`, `POSTGRES_PRISMA_URL`, `POSTGRES_URL_NO_SSL`
3. **Settings → Environment Variables** → **Add Environment Variable**
   - Key: `APP_PASSCODE` · Value: 가족이 함께 쓰는 비밀번호 1개 (영문·숫자, 추측하기 어려운 길이 8자 이상 권장) · Environments: Production 체크 → **Save**
   - 이 값은 코드·파일·메시지 어디에도 적지 않습니다. 나중에 이 값을 바꾸면 기존에 로그인해 둔 모든 기기의 잠금이 자동으로 풀립니다(다시 입력 필요).
4. **Deployments → 맨 위 배포 → ⋯ → Redeploy** → 새 배포가 끝나면 `https://baby-vision-web.vercel.app` 접속

- **APP_PASSCODE를 아직 설정하지 않았다면**: 잠금이 풀리지 않도록 `/api/records`, `/api/settings`, `/api/analyze`, `/api/auth/login` 이 모두 **503 `passcode_not_configured`** 를 돌려주고, 화면에는 “Vercel에서 가족 비밀번호(APP_PASSCODE)만 설정하면 바로 열려요!” 안내 카드만 보입니다. 아무 기록도 인증 없이 노출되지 않습니다.
- 테이블은 첫 요청 때 서버가 자동으로 만듭니다(`CREATE TABLE IF NOT EXISTS`): `bv_records (id, category, created_at, payload JSONB, updated_at)` · `bv_settings (key, value, updated_at)`.
- 잠금을 풀면(가족 비밀번호 입력) 화면 위에 `☁️ 클라우드 동기화됨` 배지가 뜨고, 저장·삭제·기준 출산예정일 변경이 바로 Neon DB에 반영됩니다. 예전에 이 기기(`localStorage`)에만 쌓인 기록이 있으면 `이 기기에 남아 있는 기록 N개를 DB로 올리기` 배너가 떠서 한 번에 올릴 수 있습니다.

### 배포 확인

```bash
# 1) 키 설정·DB 연결·잠금 설정 여부 (키 값은 절대 나오지 않음: true/false만)
curl -s https://<프로젝트이름>.vercel.app/api/health
# → {"ok":true,"configured":true,"provider":"google_gemini","model":"gemini-3.5-flash-lite","db_configured":true,"db_connected":true,"auth_required":true,"passcode_configured":true}

# 2) 화면 열기
open https://<프로젝트이름>.vercel.app      # 또는 폰 브라우저에서 접속
```

폰에서 **🤰 초음파/검진** 칩을 고르고 초음파 사진을 올리면:
- AI 판독 카드(요약·신뢰도·읽은 값/못 읽음·확인 항목)가 뜨고
- `임신 주수(주/일)`·`BPD`·`AC`·`FL`·`EFW`·`심박수(bpm)` 입력칸에 AI가 읽은 값이 자동으로 채워지며(초록 테두리 + `AI가 읽음` 배지)
- 못 읽은 항목은 입력칸을 비워 두고 AI 판독 카드에 `못 읽음`으로 표시합니다(지어내지 않음)
- 사진과 비교해 고치면 `수정함` 배지로 바뀌고, **타임라인에 저장**을 누르면 이 기기 `localStorage`에 저장됩니다.

### 키가 아직 없거나 문제가 있을 때 화면

- `/api/health`가 `configured:false` → 화면 위에 노란 배너 **“AI 판독이 아직 준비되지 않았어요”**가 뜨고, 판독 결과를 지어내지 않습니다. 기록은 직접 입력해 저장할 수 있어요.
- 서버 연결 실패 → 빨간 배너 **“분석 서버에 연결하지 못했어요”** + `다시 확인` 버튼.
- Gemini가 429(무료 사용량 한도)면 “1분쯤 뒤에 다시 시도” 안내, 15초를 넘기면 504 안내가 판독 영역에 뜹니다.

## 3. 로컬에서 먼저 확인하기

```bash
cd work/baby_vision_web

# (1) 가족 비밀번호를 넣고 UI·배너만 확인 (APP_PASSCODE 가 없으면 데이터 API 는 모두 503 으로 잠깁니다)
APP_PASSCODE=test-passcode python3 api/analyze.py
# 브라우저에서 http://127.0.0.1:5000/ — 잠금 화면 → test-passcode 입력 → 앱 화면(노란 ‘준비되지 않았어요’ 배너)

# (2) 키까지 넣고 같은 주소에서 실제 판독
GEMINI_API_KEY=<키> APP_PASSCODE=test-passcode python3 api/analyze.py

# (3) DB까지 붙여서 로컬에서 확인하려면 Neon 연결 문자열을 환경변수로 (터미널에서만)
POSTGRES_URL=<Neon 연결 문자열> APP_PASSCODE=test-passcode python3 api/analyze.py

# (3) 테스트 (키 없이 전부 통과해야 함)
python3 -m py_compile api/analyze.py
python3 -m unittest test_gemini_web -v

# (4) 키 도착 직후 실제 사진 1장으로 바로 확인 (CLI)
GEMINI_API_KEY=<키> python3 test_one_photo.py /경로/초음파.jpg ultrasound
GEMINI_API_KEY=<키> python3 test_one_photo.py /경로/기저귀.jpg diaper --raw
```

- `test_one_photo.py`는 키를 `os.environ["GEMINI_API_KEY"]`에서만 읽고 절대 출력하지 않습니다. `--save-json 결과.json`으로 정규화 결과를 저장할 수 있어요.
- 사진은 브라우저와 같은 방식(긴 변 1024px · JPEG 0.78)으로 줄여서 보냅니다(Pillow가 있을 때).

## 4. API 요약

| 메서드 | 경로 | 요청 | 응답 |
|---|---|---|---|
| GET | `/api/health` | — | `{"ok":true,"configured":bool,"provider":"google_gemini","model":"...","db_configured":bool,"db_connected":bool,"auth_required":true,"passcode_configured":bool}` — 키·비밀번호 값 없음 |
| POST | `/api/auth/login` | `{"passcode":"..."}` | `{ok:true, token, expires_in}` + `Set-Cookie: bv_session=…; HttpOnly; Secure; SameSite=Lax` · 틀리면 401 `invalid_passcode` |
| POST | `/api/auth/logout` | — | `{ok:true}` + 쿠키 삭제 |
| GET | `/api/auth/me` | — | `{ok:true, authenticated, db_configured, auth_required, passcode_configured}` |
| GET | `/api/records` | — (잠금 필요) | `{ok:true, records:[기록…], settings:{base_edd:"..."}}` |
| POST | `/api/records` | 기록 1개 JSON (또는 `{"record":{...}}`) (잠금 필요) | `{ok:true, record}` — 같은 id면 upsert |
| POST | `/api/records/bulk` | `{"records":[…기록…]}` (잠금 필요) | `{ok:true, upserted:N, ids:[…]}` — localStorage 기록 한 번에 올리기 |
| DELETE | `/api/records?id=<id>` | — (잠금 필요) | `{ok:true, deleted:bool, id}` |
| PUT | `/api/settings` | `{"base_edd":"YYYY-MM-DD"}` (잠금 필요) | `{ok:true, settings:{base_edd:"..."}}` |
| POST | `/api/analyze` | `{"category":"ultrasound","image":"data:image/jpeg;base64,..."}` (잠금 필요) | 판독 JSON |

- 잠금 토큰은 `APP_PASSCODE`에서 파생한 키로 HMAC-SHA256 서명한 만료 시각(30일) 포함 토큰입니다. `Authorization: Bearer <token>` · `X-App-Token: <token>` 헤더나 `HttpOnly` 쿠키(`bv_session`)로 보냅니다.
- `APP_PASSCODE`가 비어 있으면 `/api/records`·`/api/settings`·`/api/analyze`·`/api/auth/login` 은 모두 **503 `passcode_not_configured`** (`{"ok":false,"error":"passcode_not_configured","code":"passcode_not_configured","message":"Vercel 환경변수에 APP_PASSCODE를 먼저 설정해 주세요."}`).
- 로그인 전이면 **401 `unauthorized`**, DB가 연결되지 않았으면 **503 `db_not_configured`**.
- 기록은 통째로 `bv_records.payload`(JSONB)에 보존됩니다(`thumb`, `exam_date`, `actual_ga_weeks`, `actual_ga_days`, `exam_ga_label`, `base_edd`, `ga_weeks`, `ga_days`, `ultrasound_edd`, `bpd_mm`, `ac_mm`, `fl_mm`, `efw_g`, `fetal_hr_bpm`, `memo`, `analysis` 등 모든 필드).

`category`는 `feed` · `diaper` · `skin` · `sleep` · `ultrasound` 중 하나.

성공 응답의 주요 필드:

```json
{
  "ok": true,
  "category": "ultrasound",
  "engine": {"is_ai_vision": true, "llm_connected": true, "provider": "google_gemini", "model": "gemini-2.5-flash", "label": "Gemini Vision 참고 판독", "note": "..."},
  "summary": "GA 36주 5일, EFW 2850g, BPD 91.2mm를 읽었어요.",
  "bars": [],
  "check_points": ["...", "..."],
  "suggested_memo": "초음파: 36주 5일 · EFW 2850g · BPD 91.2mm",
  "flags": [{"level": "info", "label": "...", "detail": "..."}],
  "confidence": "high",
  "ga_weeks": 36, "ga_days": 1, "bpd_mm": 94.9, "ac_mm": 306.6, "fl_mm": null, "efw_g": 2854, "fetal_hr_bpm": 159,
  "extracted_text": "GA 36w5d ...",
  "disclaimer": "이 앱은 의료기기가 아니며 AI 판독은 참고용 1차 확인입니다. ..."
}
```

- **보이지 않는 수치는 절대 지어내지 않습니다.** 읽지 못한 항목은 `null`이고, 화면은 그 칸을 비워 둔 채 “못 읽음”으로 표시합니다.
- `fetal_hr_bpm`(Fetal HR·태아 심박수, bpm)은 **40~250 사이 정수**만 받습니다. 초음파 화면 아랫단 도플러 섹션처럼 작게 적힌 경우가 많고, 안 보이면 `null`입니다.
- 초음파에서 일반 범위를 벗어난 값(예: BPD 2000mm, 심박수 0·30·300bpm)은 `null`로 비우고 `flags`에 알림을 붙입니다.
- 초음파 수치(`ga_weeks`·`ga_days`·`bpd_mm`·`ac_mm`·`fl_mm`·`efw_g`·`fetal_hr_bpm`)는 `ultrasound` 카테고리에서만 값이 있고, 다른 카테고리에서는 항상 `null`입니다.
- `bars`의 각 항목은 `{key, label, share(0~1), level, color}`이며 초음파에서는 항상 빈 배열입니다.
- 오류 응답은 `{"ok":false,"error":"한국어 안내","code":"..."}` 형태입니다.

| 상태 | code | 뜻 |
|---|---|---|
| 400 | `invalid_json` · `invalid_category` · `missing_image` · `invalid_image` · `invalid_record` · `invalid_record_id` · `missing_id` · `missing_passcode` · `invalid_base_edd` · `invalid_request` | 요청 형식·사진·기록·날짜 오류 |
| 401 | `unauthorized` · `invalid_passcode` | 가족 비밀번호 로그인 전 / 비밀번호 불일치 |
| 413 | `image_too_large` · `too_large` · `record_too_large` · `too_many_records` | 사진 2MB 초과 / 요청 본문 4MB 초과 / 기록·개수 한도 초과 |
| 429 | `rate_limited` | Gemini 사용량 한도(잠시 후 재시도) |
| 500 | `server_error` | 서버 내부 오류 |
| 503 | `passcode_not_configured` · `db_not_configured` · `db_unreachable` · `db_error` · `db_driver_missing` · `key_not_configured` · `upstream_auth` · `model_not_found` · `invalid_model` | 잠금 미설정·DB 미연결/오류·키 미설정·키/모델 오류 |
| 504 | `timeout` | Gemini 응답이 15초를 넘음 |
| 502 | `upstream_error` · `upstream_unreachable` · `bad_ai_response` | Gemini 오류·연결 실패·응답 해석 실패 |

## 5. 보안·개인정보 메모

- `GEMINI_API_KEY`·`APP_PASSCODE`·Neon 연결 문자열(`POSTGRES_URL`·`DATABASE_URL` 등)은 **환경변수에서만** 읽습니다. 코드·`vercel.json`·`.env.example`·프론트엔드 어디에도 값이 없고, 응답·화면·`/api/health`에도 내보내지 않습니다. 연결 문자열은 서버 밖으로 나가지 않으며, DB 오류 응답에는 원본 예외·주소를 담지 않습니다.
- 키는 요청 헤더 `x-goog-api-key`로만 전달합니다(URL 쿼리·로그에 남지 않음).
- 업로드한 사진은 Gemini 호출에만 쓰고 서버(메모리·디스크·DB·로그)에 저장하지 않습니다. 판독 결과·기록·썸네일은 가족 비밀번호로 잠긴 Neon Postgres(`bv_records`·`bv_settings`)에 저장되고, 이 기기의 브라우저 `localStorage`에는 복사본만 둡니다. ‘내 기록 보관함’에서 언제든 JSON/CSV로 내보내거나 지울 수 있습니다.
- `APP_PASSCODE`는 상수시간 비교(`hmac.compare_digest`)로 확인하고, 세션 토큰은 `APP_PASSCODE`에서 파생한 키로 HMAC-SHA256 서명한 30일 만료 토큰입니다(쿠키 `HttpOnly; Secure; SameSite=Lax`). `APP_PASSCODE`를 바꾸면 기존 토큰은 모두 무효가 됩니다. 비밀번호는 URL·응답·로그 어디에도 남지 않습니다.
- `APP_PASSCODE`가 비어 있으면 데이터 API(`/api/records`·`/api/settings`·`/api/analyze`·`/api/auth/login`)가 503 `passcode_not_configured`로 잠깁니다. 잠금 전에는 아무 기록도, Gemini 사용량도 노출되지 않습니다.
- 키가 유출됐다고 판단되면 Google AI Studio에서 키를 폐기하고 Vercel 환경변수를 새 키로 바꾼 뒤 Redeploy하세요.
- Gemini 무료 등급에는 분당 요청 수 제한이 있습니다. 사용자가 몰리면 429 안내가 뜹니다.
- Vercel 함수 최대 실행 시간은 `vercel.json`에서 30초로 두었고, Gemini 호출 자체는 15초에 끊습니다(`timeout=15`).
- `gemini-2.5-flash`는 기본 ‘생각’ 시간이 길어 15초 제한을 넘기기 쉬워 `thinkingConfig.thinkingBudget = 0`으로 요청합니다(모델을 다른 것으로 바꾸면 자동으로 빠짐). 모델이 `responseSchema`를 지원하지 않아 400을 돌려주면 스키마 없이 한 번 더 시도합니다.
- Neon Free 플랜 범위(1GB 저장소, 신용카드 없음) 안에서만 동작하고, 기록 1건(썸네일 포함)은 보통 수 KB입니다.

## 6. 문제 해결

| 증상 | 확인 |
|---|---|
| 화면에 “Vercel에서 가족 비밀번호(APP_PASSCODE)만 설정하면 바로 열려요!” 카드만 보임 | Vercel 환경변수에 `APP_PASSCODE`가 있는지, 등록 후 **Redeploy**했는지 확인 (`/api/health`의 `passcode_configured`) |
| `passcode_not_configured` (503) | 위와 같음 — `APP_PASSCODE` 미설정 |
| `db_not_configured` (503) / 배지가 `📱 이 기기에만 저장` | Vercel Storage에 Neon이 연결돼 있는지, `POSTGRES_URL`·`DATABASE_URL`이 환경변수에 있는지, 등록 후 **Redeploy**했는지 확인 (`/api/health`의 `db_configured`·`db_connected`) |
| 화면 위 `⚠️ 오프라인 · 이 기기에 저장 중` | 인터넷 연결 확인 → 잠시 후 다시 열면 자동으로 동기화. 이 기기에만 남은 기록은 배너 `이 기기에 남아 있는 기록 N개를 DB로 올리기`로 올리기 |
| 다른 기기에서 기록이 안 보임 | 그 기기에서 가족 비밀번호로 잠금을 풀었는지 확인(잠금 풀면 자동으로 `/api/records`에서 불러옴) |
| 노란 배너 “AI 판독 준비되지 않았어요” | Vercel 환경변수에 `GEMINI_API_KEY`가 있는지, 등록 후 **Redeploy**했는지 확인 |
| `upstream_auth` 오류 | 키를 잘못 붙여넣었거나 폐기됨 → 새 키로 교체 후 Redeploy |
| `rate_limited` | 무료 한도 → 1분 뒤 재시도 |
| `timeout` | 사진이 너무 크거나 네트워크가 느림 → 다시 시도, 계속되면 `GEMINI_MODEL` 변경 |
| 초음파 값이 “못 읽음” | 사진 글자가 흐리거나 잘렸을 수 있음 → 더 선명한 사진으로 재시도하거나 직접 입력 (심박수는 화면 아랫단 도플러 영역까지 잘 안 잘렸는지 확인) |
| 배포는 됐는데 404 | Root Directory가 `work/baby_vision_web`인지, `public/index.html`·`api/analyze.py`가 그 안에 있는지 확인 |

---

이 앱은 의료기기가 아니며, AI 판독은 참고용 1차 확인입니다. 진단·치료 결정은 담당 산부인과·소아과 선생님과 상담해 주세요.
