# 🚀 밤톨이의 하루 — 공개 웹 배포 안내 (Vercel, 약 2분)

초음파·육아 사진 한 장을 올리면 **Gemini Vision이 참고용으로 읽어 주는** 공개 웹앱입니다.
기존 Pickle 미니앱(`work/baby_vision_mvp/`)은 그대로 두고, 공개 배포용 번들을 `work/baby_vision_web/`에 따로 만들었습니다.

| 파일 | 역할 |
|---|---|
| `public/index.html` | 공개 웹 화면 하나 (외부 CDN·폰트·스크립트 없음). 사진을 캔버스로 긴 변 1024px · JPEG 품질 0.78로 줄여 `/api/analyze`로 전송, 결과를 입력칸(임신 주수·BPD·AC·FL·EFW·심박수)에 자동 채움, 기록은 이 브라우저 `localStorage`에만 저장 + JSON/CSV 내보내기·삭제 |
| `api/analyze.py` | Vercel Python Serverless Function이자 Flask 앱(`app`). `GET /api/health`, `POST /api/analyze`. 키는 환경변수 `GEMINI_API_KEY`에서만 읽음 |
| `vercel.json` | `/api/health` → `api/analyze.py` 리라이트, 함수 최대 실행 30초, API `no-store` 헤더 |
| `requirements.txt` | `Flask`, `requests` (Vercel이 자동 설치) |
| `.env.example` | 환경변수 **이름만** 적어 둔 예시 (값 없음) |
| `test_gemini_web.py` | 키 없이 도는 단위 테스트 (프롬프트·요청·정규화·오류·라우트·정적 HTML·설정 파일 검증) |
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

### 배포 확인

```bash
# 1) 키 설정 여부 (키 값은 절대 나오지 않음: configured true/false만)
curl -s https://<프로젝트이름>.vercel.app/api/health
# → {"configured":true,"model":"gemini-2.5-flash","ok":true,"provider":"google_gemini"}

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

# (1) 키 없이 UI·배너만 확인
python3 api/analyze.py
# 브라우저에서 http://127.0.0.1:5000/ — 노란 ‘준비되지 않았어요’ 배너 확인

# (2) 키를 넣고 같은 주소에서 실제 판독
GEMINI_API_KEY=<키> python3 api/analyze.py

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
| GET | `/api/health` | — | `{"ok":true,"configured":bool,"provider":"google_gemini","model":"gemini-2.5-flash"}` — 키 값 없음 |
| POST | `/api/analyze` | `{"category":"ultrasound","image":"data:image/jpeg;base64,..."}` | 판독 JSON |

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
| 400 | `invalid_json` · `invalid_category` · `missing_image` · `invalid_image` | 요청 형식·사진 형식 오류 |
| 413 | `image_too_large` · `too_large` | 사진 2MB 초과 / 요청 본문 4MB 초과 |
| 429 | `rate_limited` | Gemini 사용량 한도(잠시 후 재시도) |
| 500 | `server_error` | 서버 내부 오류 |
| 503 | `key_not_configured` · `upstream_auth` · `model_not_found` · `invalid_model` | 키 미설정·키 오류·모델 설정 오류 |
| 504 | `timeout` | Gemini 응답이 15초를 넘음 |
| 502 | `upstream_error` · `upstream_unreachable` · `bad_ai_response` | Gemini 오류·연결 실패·응답 해석 실패 |

## 5. 보안·개인정보 메모

- `GEMINI_API_KEY`는 **환경변수에서만** 읽습니다. 코드·`vercel.json`·`.env.example`·프론트엔드 어디에도 키가 없고, 응답·화면·`/api/health`에도 키 값을 내보내지 않습니다.
- 키는 요청 헤더 `x-goog-api-key`로만 전달합니다(URL 쿼리·로그에 남지 않음).
- 업로드 사진은 Gemini 호출에만 쓰고 서버(메모리·디스크·DB·로그)에 저장하지 않습니다. 기록·썸네일은 사용자의 브라우저 `localStorage`에만 남고, 화면에서 JSON/CSV로 내보내거나 지울 수 있습니다.
- 키가 유출됐다고 판단되면 Google AI Studio에서 키를 폐기하고 Vercel 환경변수를 새 키로 바꾼 뒤 Redeploy하세요.
- Gemini 무료 등급에는 분당 요청 수 제한이 있습니다. 사용자가 몰리면 429 안내가 뜹니다.
- Vercel 함수 최대 실행 시간은 `vercel.json`에서 30초로 두었고, Gemini 호출 자체는 15초에 끊습니다(`timeout=15`).
- `gemini-2.5-flash`는 기본 ‘생각’ 시간이 길어 15초 제한을 넘기기 쉬워 `thinkingConfig.thinkingBudget = 0`으로 요청합니다(모델을 다른 것으로 바꾸면 자동으로 빠짐). 모델이 `responseSchema`를 지원하지 않아 400을 돌려주면 스키마 없이 한 번 더 시도합니다.

## 6. 문제 해결

| 증상 | 확인 |
|---|---|
| 노란 배너 “AI 판독 준비되지 않았어요” | Vercel 환경변수에 `GEMINI_API_KEY`가 있는지, 등록 후 **Redeploy**했는지 확인 |
| `upstream_auth` 오류 | 키를 잘못 붙여넣었거나 폐기됨 → 새 키로 교체 후 Redeploy |
| `rate_limited` | 무료 한도 → 1분 뒤 재시도 |
| `timeout` | 사진이 너무 크거나 네트워크가 느림 → 다시 시도, 계속되면 `GEMINI_MODEL` 변경 |
| 초음파 값이 “못 읽음” | 사진 글자가 흐리거나 잘렸을 수 있음 → 더 선명한 사진으로 재시도하거나 직접 입력 (심박수는 화면 아랫단 도플러 영역까지 잘 안 잘렸는지 확인) |
| 배포는 됐는데 404 | Root Directory가 `work/baby_vision_web`인지, `public/index.html`·`api/analyze.py`가 그 안에 있는지 확인 |

---

이 앱은 의료기기가 아니며, AI 판독은 참고용 1차 확인입니다. 진단·치료 결정은 담당 산부인과·소아과 선생님과 상담해 주세요.
