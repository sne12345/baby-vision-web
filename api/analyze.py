# -*- coding: utf-8 -*-
"""밤톨이의 하루 — 공개 웹 번들 Gemini Vision 판독 API.

- Vercel Python Serverless Function(`api/analyze.py`, Flask `app` = WSGI 진입점) 겸용
- 로컬 실행: `python3 api/analyze.py` → http://127.0.0.1:5000/ (public/index.html + /api/*)
- API 키는 오직 환경변수 `GEMINI_API_KEY`에서만 읽는다. 절대 하드코딩하거나 파일에 쓰지 않는다.
- 업로드 사진은 Gemini 호출에만 쓰고 서버(메모리·디스크·로그)에 저장하지 않는다.

엔드포인트
  GET  /api/health  → {"ok": true, "configured": bool, "provider": "google_gemini", "model": "..."}
                      (키 값은 절대 반환하지 않는다)
  POST /api/analyze → {"category", "image": "data:image/jpeg;base64,..."}
                      → 정규화된 판독 JSON (summary, bars, check_points, suggested_memo, flags,
                        confidence, 초음파 수치 exam_date·ultrasound_edd·ga_weeks·ga_days·bpd_mm·ac_mm·fl_mm·efw_g·fetal_hr_bpm)

  exam_date       = 초음파 사진에 찍힌 촬영 날짜 (YYYY-MM-DD, 안 보이면 null)
  ga_weeks/ga_days = 초음파 사진에 적힌 예상 주수 (GA)
  ultrasound_edd  = 초음파 사진에 적힌 예상 출산일 (YYYY-MM-DD, 안 보이면 null)

  촬영일 기준 실제 주수는 사용자의 기준 출산예정일(base EDD)로 프론트엔드에서 계산하므로
  서버는 기준 EDD를 받지 않는다. 같은 계산을 compute_ga_from_exam()으로 확인·CLI에서 쓸 수 있다.

가족 비밀번호 잠금(APP_PASSCODE) + 클라우드 동기화(Neon Postgres) 엔드포인트
  GET    /api/health            → ok·configured·provider·model + db_configured·db_connected·auth_required·passcode_configured
  POST   /api/auth/login        {"passcode": "..."} → {ok:true, token} + HttpOnly 쿠키(bv_session)
  POST   /api/auth/logout       → 쿠키 삭제
  GET    /api/auth/me           → {authenticated, db_configured, auth_required, passcode_configured}
  GET    /api/records           → {records:[...], settings:{base_edd:"..."}}        (잠금 필요)
  POST   /api/records           기록 1개 upsert                                       (잠금 필요)
  POST   /api/records/bulk      {"records":[...]} 기록 여러 개 upsert                  (잠금 필요)
  DELETE /api/records?id=<id>   기록 1개 삭제                                         (잠금 필요)
  PUT    /api/settings          {"base_edd":"YYYY-MM-DD"} 저장 → {settings}            (잠금 필요)

- APP_PASSCODE 환경변수가 비어 있으면 /api/records·/api/settings·/api/analyze·/api/auth/login 은
  모두 503 passcode_not_configured 를 돌려준다(아무 기록도 인증 없이 노출하지 않는다).
- 연결 문자열은 POSTGRES_URL·DATABASE_URL·POSTGRES_URL_NON_POOLING 환경변수에서만 읽고 응답·로그에 남기지 않는다.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
from datetime import date as _date
from typing import Any, Callable, Optional

import requests
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

# ---------------------------------------------------------------------------
# 상수
# ---------------------------------------------------------------------------

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-2.5-flash"
MODEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

CATEGORIES = ("feed", "diaper", "skin", "sleep", "ultrasound")
CATEGORY_LABELS = {
    "feed": "분유/수유",
    "diaper": "기저귀/대변",
    "skin": "피부/태열",
    "sleep": "수면/자세",
    "ultrasound": "초음파/검진",
}

LEVELS = ("ok", "info", "notice", "alert")
CONFIDENCES = ("high", "medium", "low")
CONFIDENCE_KO = {
    "high": "high",
    "medium": "medium",
    "low": "low",
    "높음": "high",
    "보통": "medium",
    "중간": "medium",
    "낮음": "low",
}

GEMINI_TIMEOUT = 15  # 초
MAX_BODY_BYTES = 4 * 1024 * 1024  # 요청 본문 상한 (1024px JPEG 60~140KB의 base64보다 충분히 큼)
MAX_IMAGE_BYTES = 2 * 1024 * 1024  # 디코드된 사진 1장 상한
MAX_IMAGE_B64_CHARS = (MAX_IMAGE_BYTES * 4 + 2) // 3 + 16
ALLOWED_MIME = ("image/jpeg", "image/png", "image/webp")

# 초음파 수치의 일반적인 범위(벗어나면 지어낸 값·오독으로 보고 null 처리)
US_RANGES = {
    "ga_weeks": (0, 45),
    "ga_days": (0, 6),
    "bpd_mm": (10.0, 150.0),
    "ac_mm": (30.0, 500.0),
    "fl_mm": (5.0, 120.0),
    "efw_g": (50, 6000),
    "fetal_hr_bpm": (40, 250),
}
US_FIELDS = ("ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm")
# 날짜 문자열(YYYY-MM-DD) 초음파 필드 — exam_date(촬영 날짜), ultrasound_edd(사진에 찍힌 예상 출산일)
US_DATE_FIELDS = ("exam_date", "ultrasound_edd")
US_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
US_DATE_YEAR_RANGE = (2000, 2100)  # 환자 생년월일(예: 1998-12-24)이 촬영일로 새는 것을 막는 현실적 범위

BAR_COLORS = ["#E2A462", "#C9B8A3", "#9C5A2B", "#7F8F6A", "#D8C7B4", "#A9342A"]
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
KEY_RE = re.compile(r"^[a-z0-9_]{1,24}$")
DATA_URL_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.*)$", re.DOTALL | re.IGNORECASE)

DISCLAIMER = (
    "이 앱은 의료기기가 아니며 AI 판독은 참고용 1차 확인입니다. "
    "진단·치료 결정은 담당 산부인과·소아과 선생님과 상담해 주세요."
)
ENGINE_NOTE = (
    "외부 비전 AI(Gemini)가 사진에서 보이는 글자와 색을 참고용으로 읽은 결과예요. "
    "의료 진단이 아니며, 담당 선생님 안내를 기준으로 해 주세요. "
    "사진은 판독 직후 서버에 저장하지 않아요."
)

DEFAULT_SUMMARY = {
    "feed": "사진에서 수유 정보를 자세히 읽지 못했어요. 수유량(ml)은 직접 입력해 주세요.",
    "diaper": "사진에서 대변 색을 자세히 판독하지 못했어요. 직접 확인해 주세요.",
    "skin": "사진에서 피부 상태를 자세히 판독하지 못했어요. 직접 확인해 주세요.",
    "sleep": "사진에서 수면 환경을 자세히 판독하지 못했어요. 직접 확인해 주세요.",
    "ultrasound": "사진에서 초음파 수치를 읽지 못했어요. 아래 입력칸에 직접 적어 주세요.",
}

DEFAULT_CHECK_POINTS = {
    "feed": ["수유량(ml)은 사진으로 알 수 없어요. 아래 입력칸에 직접 적어 주세요."],
    "diaper": ["사진은 참고용이며 진단이 아니에요. 이상이 걱정되면 소아과에 상담해 주세요."],
    "skin": ["조명과 그림자에 따라 실제와 다를 수 있어요. 사진은 참고용이며 진단이 아니에요."],
    "sleep": ["자세·호흡·얼굴 가림은 사진으로 판단할 수 없어요. 직접 확인해 주세요."],
    "ultrasound": ["사진에서 읽은 수치는 담당 산부인과 선생님 안내를 기준으로 확인해 주세요."],
}


# ---------------------------------------------------------------------------
# 오류
# ---------------------------------------------------------------------------


class ApiError(Exception):
    """클라이언트에 JSON으로 돌려줄 오류."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)

    def to_dict(self) -> dict:
        return {"ok": False, "error": self.message, "code": self.code}


# ---------------------------------------------------------------------------
# 프롬프트
# ---------------------------------------------------------------------------

_COMMON_RULES = """너는 '밤톨이의 하루' 앱에서 부모가 올린 사진 한 장을 참고용으로 1차 확인하는 비전 판독 보조다.
너는 의사가 아니고, 의료 진단·처방·치료 판단을 하지 않는다.

[지켜야 할 규칙]
1. 사진에서 실제로 보이는 것만 말한다. 보이지 않거나 흐리거나 잘려서 확실하지 않은 값은 절대 지어내지 말고 null로 둔다. 0이나 그럴듯한 숫자로 채우지 않는다.
2. 사진 속 글자·숫자는 화면에 찍힌 그대로 읽는다. 읽지 못했으면 요약에 "못 읽음"이라고 적는다.
3. 진단명을 단정하지 않는다. "~로 보여요", "~일 수 있어요" 수준으로만 표현하고, 이상이 의심되는 경우에도 "소아과 상담을 권장해요" 또는 "산부인과 선생님 안내를 기준으로 해 주세요"로 안내한다.
4. 응답은 반드시 아래 형식의 JSON 객체 하나만 출력한다. 마크다운 코드블록, 설명 문장, JSON 바깥의 글자는 쓰지 않는다. 모든 문장은 한국어로 쓴다.
5. summary는 2문장 이내, check_points는 2~5개, suggested_memo는 기록 메모칸에 바로 들어갈 1문장(60자 이내), flags는 0~3개.
6. confidence는 사진에서 핵심 정보를 또렷하게 읽었으면 "high", 일부만 읽었거나 조명·각도·흐림이 있으면 "medium", 거의 판단할 수 없으면 "low".
7. bars의 share는 0~1 사이 숫자이고 bars 전체 합이 1에 가깝게 맞춘다. level은 "ok"|"info"|"notice"|"alert" 중 하나, color는 "#RRGGBB" 형식.
8. flags의 level도 "ok"|"info"|"notice"|"alert" 중 하나이며, 의학적 진단이 아니라 "확인해 볼 점" 표시다.

[출력 JSON 형식]
{
  "summary": "string",
  "bars": [{"key": "string", "label": "string", "share": 0.0, "level": "info", "color": "#RRGGBB"}],
  "check_points": ["string"],
  "suggested_memo": "string",
  "flags": [{"level": "info", "label": "string", "detail": "string"}],
  "confidence": "high|medium|low",
  "exam_date": null, "ga_weeks": null, "ga_days": null, "ultrasound_edd": null, "bpd_mm": null, "ac_mm": null, "fl_mm": null, "efw_g": null, "fetal_hr_bpm": null,
  "extracted_text": ""
}
"""

_ULTRASOUND_RULES = """
[초음파/검진 사진 판독 규칙]
- 이 사진은 산부인과 초음파 화면을 찍은 사진일 수 있다. 화면의 위쪽·아래쪽·모서리에 작게 찍힌 글자와 숫자를 먼저 꼼꼼히 읽는다.
- 찾을 항목:
  · 촬영 날짜 (exam_date): 사진 맨 위(헤더)에 찍힌 검사 날짜·시각(예: "2026-12-18 10:55:56AM")에서 날짜만 골라 "YYYY-MM-DD"로 적는다. 환자 생년월일(예: "1998-12-24 / F")이나 예상 출산일과 헷갈리지 않는다. 촬영 날짜가 안 보이면 null.
  · GA (예상 주수, 임신 주수): "GA 36w5d", "GA=36W+5D", "36W 5D"(W D), "36주 5일", "GA 36w 1d" 같은 표기 → ga_weeks(정수, 주), ga_days(정수, 일, 0~6). 주만 보이면 ga_days는 null.
  · 예상 출산일 (ultrasound_edd): 사진에서 GA와 함께 찍힌 예상 출산일(EDD, 예: "GA 36w1d 2027-01-14"의 2027-01-14) → "YYYY-MM-DD". GA나 다른 날짜로 계산해서 지어내지 않는다. 안 보이면 null.
  · BPD (양두정경): "BPD 91.2mm", "BPD 9.12cm" → mm 단위 숫자(소수 첫째 자리까지). cm로 적혀 있으면 10을 곱해 mm로 바꾼다.
  · AC (복부 둘레): "AC 301mm", "AC 30.1cm" → mm 단위 숫자.
  · FL (대퇴골 길이): "FL 68mm", "FL 6.8cm" → mm 단위 숫자.
  · EFW (추정 태아 몸무게): "EFW 2850g", "EFW 2.85kg", "EFW 2850 g" → g 정수. kg면 1000을 곱해 정수로 반올림한다.
  · Fetal HR (태아 심박수): "Fetal HR 159 bpm", "Fetal HR 159bpm", "FHR 159 bpm", "심박수 159 bpm" → fetal_hr_bpm(정수, bpm, 40~250). 화면 아랫단 도플러 섹션 등에 작게 표시될 수 있다. 보이지 않거나 흐리면 반드시 null로 두고 추정하지 않는다.
  · 그 밖의 수치(HC, OFD, HL, AFI 등)는 수치 필드에 넣지 말고 extracted_text에만 원문 그대로 옮겨 적는다.
- 같은 사진에 GA와 예상 출산일이 여러 개 찍혀 있으면(측정 항목별 GA: BPD 옆 "GA 38w5d±22d 2026-12-27", AC 옆 "GA 34w4d±21d 2027-01-25", EFW 옆 "GA 36w1d 2027-01-14" 등), 특정 측정치에 딸린 ±오차가 붙지 않은 최종(종합) GA와 그 옆의 날짜를 ga_weeks·ga_days·ultrasound_edd로 고른다. 보통 EFW(추정 체중) 아래 함께 표시된 GA/날짜다. 측정 항목별 GA·날짜는 각각의 ±와 함께 extracted_text에 원문 그대로 남긴다.
- 헤더에 촬영 일시가 두 군데(위·아래 화면) 찍혀 있을 수 있다. exam_date는 위쪽 헤더의 첫 날짜 기준으로 적고, 같은 날짜인지 확인한다.
- 글자가 보이지 않거나 흐려서 읽을 수 없으면 해당 필드는 반드시 null로 둔다. 절대 지어내지 않는다. 읽은 값이 하나도 없으면 exam_date·ga_weeks·ga_days·ultrasound_edd·bpd_mm·ac_mm·fl_mm·efw_g·fetal_hr_bpm을 모두 null로 하고 summary에 "사진에서 초음파 수치를 읽지 못했어요"라고 적는다.
- 수치에 대한 의학적 해석(정상/작음/큼/위험 등)은 하지 않는다. 심박수(fetal_hr_bpm)도 정상·빠름·느림처럼 해석하지 않는다. 읽은 값과 "담당 산부인과 선생님 안내를 기준으로 확인해 주세요"만 적는다.
- bars는 반드시 빈 배열 []로 둔다. flags는 "여러 수치를 읽지 못했어요"(notice)처럼 판독 품질에 대한 알림만 쓰고, 의학적 경고(alert)는 쓰지 않는다.
- summary: 사진에서 읽은 값을 그대로 나열하고(예: "GA 36주 5일, EFW 2850g, BPD 91.2mm, Fetal HR 159bpm을 읽었어요."), 못 읽은 항목이 있으면 함께 적는다. 2문장 이내.
- check_points: "화면 글자가 작으면 직접 입력해 주세요", "수치는 담당 산부인과 선생님 안내를 기준으로 해 주세요", "초음파 사진은 참고용이며 진단이 아니에요" 같은 확인 항목 2~4개.
- suggested_memo: 읽은 값을 한 줄로 압축한 메모 초안. 예: "초음파: 36주 5일 · EFW 2850g · BPD 91.2mm · FHR 159bpm". 아무것도 못 읽으면 "초음파 사진 판독 불가 — 수치 직접 입력 필요".
- confidence: GA·EFW·BPD·AC·FL·Fetal HR·촬영 날짜 중 2개 이상의 핵심 수치를 또렷하게 읽었으면 high, 1개만 읽었으면 medium, 아무것도 못 읽었으면 low.
- extracted_text: 화면에서 읽은 글자·숫자를 원문 그대로(최대 200자). 없으면 "".
"""

_FEED_RULES = """
[분유/수유 사진 판독 규칙]
- 사진은 젖병·수유컵·모유 저장팩 등을 찍은 것일 수 있다.
- 가장 중요한 금지 사항: 수유량(ml)은 사진만으로 정확히 알 수 없다. ml를 추정해서 숫자로 말하지 말고 suggested_memo에도 ml를 적지 않는다. "수유량은 부모가 직접 입력해야 한다"는 점을 check_points에 적는다.
- 참고로 볼 수 있는 것: 젖병에 분유·모유가 보이는지, 대략 얼마나 차 있는지(가득/절반/조금/비어 있음 정도의 표현만), 눈금이 보이는지, 거품·굳은 분유가 보이는지. 젖꼭지 구멍 크기·분유 농도·온도는 사진으로 판단할 수 없다고 적는다.
- bars: 사진에서 차지하는 비율을 2~3개로 나눈다. 예) {"key":"milk","label":"우윳빛(분유·모유)","share":0.35,"level":"info","color":"#F0E6D2"}, {"key":"bottle","label":"젖병·배경","share":0.6,"level":"info","color":"#C9B8A3"}, {"key":"other","label":"거품·기타","share":0.05,"level":"info","color":"#E8D9C0"}.
- flags: level은 "info" 또는 "notice". 예) 눈금이 보이지 않으면 {"level":"notice","label":"젖병 눈금이 보이지 않아요","detail":"수유량(ml)은 직접 입력해 주세요."}. 의학적 경고 금지.
- summary: 사진에서 보이는 것을 1~2문장으로. 예) "사진만으로는 정확한 수유량(ml)을 알 수 없어요. 젖병에 분유가 보여요."
- check_points: "수유량(ml)은 아래 입력칸에 직접 적어 주세요", "분유 농도·온도는 사진으로 알 수 없어요", "먹는 양·횟수가 갑자기 달라지면 소아과에 상담해 주세요" 중 2~4개.
- suggested_memo: ml 없이 짧게. 예: "분유 먹는 중 — 젖병에 분유 보임". ml 숫자는 절대 넣지 않는다.
- confidence: 젖병과 분유가 또렷하면 high, 일부만 보이면 medium, 판단이 어려우면 low.
- 초음파 수치(exam_date, ga_weeks, ga_days, ultrasound_edd, bpd_mm, ac_mm, fl_mm, efw_g, fetal_hr_bpm)는 모두 null, extracted_text는 "".
"""

_DIAPER_RULES = """
[기저귀/대변 사진 판독 규칙]
- 사진 가운데의 기저귀와 대변 색을 본다. 조명(노란 조명·어두움)과 기저귀 주름, 그림자에 따라 색이 달라 보일 수 있다는 한계를 적는다.
- 대변 색 분류(사진에서 보이는 대로): 황금변(노랑~황토빛, key "golden", color "#D9A441"), 녹변(초록빛, key "green", color "#6E8B4E"), 붉은기(빨강·분홍·피 섞임 의심, key "red", color "#C9554B"), 무채색(회백색·점토색·창백함, key "pale", color "#D8D2C4"), 기타·흰 기저귀 배경(key "other", color "#CFC4B4"). 각 비율을 bars로 0~1 share.
- 붉은기나 무채색(회백색·점토색)이 뚜렷하게 보이면 flags에 {"level":"alert","label":"붉은기(피)가 보일 수 있어요","detail":"진단이 아니에요. 기저귀를 보관해 소아과에 상담해 주세요."} 또는 {"level":"alert","label":"회백색·점토색 변이 보일 수 있어요","detail":"진단이 아니에요. 소아과에 바로 상담해 주세요."}를 넣는다. 단정하지 말고 "~로 보여요/보일 수 있어요"로 쓴다.
- 녹변은 {"level":"notice","label":"녹변으로 보여요","detail":"수유 내용·철분제 등에 따라 달라질 수 있어요. 지속되면 소아과에 상담해 주세요."}. 황금변이면 {"level":"info","label":"황금변으로 보여요","detail":"신생아에게 흔한 색이에요."}.
- summary: 보이는 색과 비율을 1~2문장으로. 예) "기저귀 가운데가 황금빛이에요. 조명에 따라 색이 달라 보일 수 있어요."
- check_points: 조명·그림자 한계, "이상이 걱정되면 기저귀·사진을 들고 소아과에 상담해 주세요", "대변 색은 진단이 아니라 참고 확인이에요" 중 2~4개.
- suggested_memo: 예) "황금변 · 기저귀 정상 범위로 보임(참고)" 또는 이상 의심 시 "붉은기 보임 — 소아과 상담 필요". 진단 단어 금지.
- confidence: 대변이 화면 가운데에 또렷하면 high, 일부만 보이거나 조명이 어두우면 medium, 대변으로 보이는 부분을 못 찾으면 low(이때 summary에 "대변으로 보이는 부분을 찾지 못했어요"라고 적는다).
- 초음파 수치(exam_date, ga_weeks, ga_days, ultrasound_edd, bpd_mm, ac_mm, fl_mm, efw_g, fetal_hr_bpm)는 모두 null, extracted_text는 "".
"""

_SKIN_RULES = """
[피부/태열 사진 판독 규칙]
- 아기 피부(얼굴·목·몸통 등)의 붉은기, 좁쌀 같은 발진, 건조·각질, 태열로 보이는 부위를 참고로 본다. 사진만으로 진단하지 않는다.
- bars: 예) 붉은기 비율 {"key":"red","label":"붉은 부위","share":0.2,"level":"info","color":"#C9554B"}, 피부톤 {"key":"skin","label":"피부톤","share":0.6,"level":"info","color":"#EBC3A8"}, 배경·기타 {"key":"other","label":"배경·기타","share":0.2,"level":"info","color":"#D8C7B4"}. 합이 1에 가깝게 2~3개.
- flags: 붉은 부위가 넓거나 뚜렷하면 {"level":"notice","label":"붉은 부위가 넓어 보여요","detail":"진단이 아니에요. 번지거나 열이 나면 소아과에 상담해 주세요."}. 건조·각질이 보이면 {"level":"info","label":"건조·각질이 보여요","detail":"보습 정도를 확인해 주세요."}. 진단명(아토피 등)을 단정하지 말고 "태열로 보일 수 있어요"까지만 쓴다.
- summary: 보이는 부위와 붉은기 정도를 1~2문장으로. 조명(따뜻한 조명·그림자) 때문에 실제보다 붉어 보일 수 있다는 한계를 적는다.
- check_points: "조명·그림자·피부가 겹친 부분 때문에 실제와 다르게 보일 수 있어요", "붉은기가 번지거나 물집·고름·열이 나면 소아과에 상담해 주세요", "사진은 참고용이며 진단이 아니에요" 중 2~4개.
- suggested_memo: 예) "볼·이마 붉은기 조금 보임(참고)".
- confidence: 피부가 화면에 크고 또렷하면 high, 일부만 보이거나 조명 영향이면 medium, 피부가 거의 안 보이면 low.
- 초음파 수치(exam_date, ga_weeks, ga_days, ultrasound_edd, bpd_mm, ac_mm, fl_mm, efw_g, fetal_hr_bpm)는 모두 null, extracted_text는 "".
"""

_SLEEP_RULES = """
[수면/자세 사진 판독 규칙]
- 아기가 자고 있는 침대·방의 밝기와 주변 물건을 참고로 본다.
- 가장 중요한 한계: 사진만으로 아기의 자세(엎드림/등 대고 있음), 호흡, 얼굴 가림 여부를 정확히 판단할 수 없다. 보이지 않거나 불확실하면 "사진으로는 판단할 수 없어요"라고 적는다. 보이더라도 "~로 보여요"로만 쓴다.
- bars: 밝기 구성 비율 3개. 어두운 부분 {"key":"dark","label":"어두운 부분","share":0.6,"level":"info","color":"#4A423A"}, 중간 밝기 {"key":"mid","label":"중간 밝기","share":0.3,"level":"info","color":"#8C7B68"}, 밝은 부분 {"key":"bright","label":"밝은 부분","share":0.1,"level":"info","color":"#EBD9B8"}. 합이 1에 가깝게.
- 참고로 볼 수 있는 것: 방이 어두운지(수면 환경), 밝은 조명·창문·화면 불빛이 있는지, 침대 안에 베개·쿠션·담요·범퍼·장난감처럼 질식 위험이 있는 물건이 보이는지, 아기가 보이는지.
- flags: 베개·쿠션·담요 등이 얼굴 근처에 보이면 {"level":"notice","label":"얼굴 근처에 물건이 보여요","detail":"안전한 수면을 위해 침대 안을 비워 주세요. 사진으로는 정확히 판단할 수 없어요."}. 밝은 불빛이 보이면 {"level":"info","label":"밝은 불빛이 보여요","detail":"수면 환경을 어둡게 해 주세요."}.
- check_points: "자세·호흡·얼굴 가림은 사진만으로 판단할 수 없어요. 직접 눈으로 확인해 주세요", "등을 대고 재우기, 침대 안 비우기 같은 안전 수면 수칙을 지켜 주세요", "사진은 참고용이며 진단이 아니에요" 중 2~4개.
- summary: 밝기와 보이는 물건을 1~2문장으로. 자세 판단은 하지 않는다.
- suggested_memo: 예) "밤 수면 환경 어두움 · 침대 정리됨(참고)".
- confidence: 침대와 주변은 보이지만 자세 판단은 불가하므로 medium 이하로 둔다. 사진이 너무 어두우면 low.
- 초음파 수치(exam_date, ga_weeks, ga_days, ultrasound_edd, bpd_mm, ac_mm, fl_mm, efw_g, fetal_hr_bpm)는 모두 null, extracted_text는 "".
"""

_CATEGORY_RULES = {
    "ultrasound": _ULTRASOUND_RULES,
    "feed": _FEED_RULES,
    "diaper": _DIAPER_RULES,
    "skin": _SKIN_RULES,
    "sleep": _SLEEP_RULES,
}

_CATEGORY_USER_TEXT = {
    "ultrasound": "이 초음파/검진 사진에서 화면 글자(촬영 날짜, GA, 예상 출산일, BPD, AC, FL, EFW, Fetal HR 등)를 읽어 지정한 JSON으로만 답해 주세요.",
    "feed": "이 분유/수유 사진을 참고로 확인해 지정한 JSON으로만 답해 주세요. 수유량(ml)은 추정하지 마세요.",
    "diaper": "이 기저귀/대변 사진을 참고로 확인해 지정한 JSON으로만 답해 주세요. 진단하지 마세요.",
    "skin": "이 피부/태열 사진을 참고로 확인해 지정한 JSON으로만 답해 주세요. 진단하지 마세요.",
    "sleep": "이 수면/자세 사진을 참고로 확인해 지정한 JSON으로만 답해 주세요. 자세·호흡은 사진으로 단정하지 마세요.",
}


def build_system_prompt(category: str) -> str:
    """카테고리별 한국어 시스템 프롬프트. 모르는 카테고리는 400."""
    if not isinstance(category, str) or category not in _CATEGORY_RULES:
        raise ApiError(
            400,
            "invalid_category",
            "category는 feed, diaper, skin, sleep, ultrasound 중 하나여야 해요.",
        )
    return _COMMON_RULES + _CATEGORY_RULES[category]


def build_user_prompt(category: str) -> str:
    if not isinstance(category, str) or category not in _CATEGORY_USER_TEXT:
        raise ApiError(
            400,
            "invalid_category",
            "category는 feed, diaper, skin, sleep, ultrasound 중 하나여야 해요.",
        )
    return _CATEGORY_USER_TEXT[category]


def build_response_schema(category: str) -> dict:
    """Gemini responseSchema (구조화 JSON 강제)."""
    if category not in CATEGORIES:
        raise ApiError(
            400,
            "invalid_category",
            "category는 feed, diaper, skin, sleep, ultrasound 중 하나여야 해요.",
        )
    props: dict[str, Any] = {
        "summary": {"type": "STRING"},
        "bars": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "key": {"type": "STRING"},
                    "label": {"type": "STRING"},
                    "share": {"type": "NUMBER"},
                    "level": {"type": "STRING", "enum": list(LEVELS)},
                    "color": {"type": "STRING"},
                },
                "required": ["key", "label", "share", "level", "color"],
            },
        },
        "check_points": {"type": "ARRAY", "items": {"type": "STRING"}},
        "suggested_memo": {"type": "STRING"},
        "flags": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "level": {"type": "STRING", "enum": list(LEVELS)},
                    "label": {"type": "STRING"},
                    "detail": {"type": "STRING"},
                },
                "required": ["level", "label", "detail"],
            },
        },
        "confidence": {"type": "STRING", "enum": list(CONFIDENCES)},
        "extracted_text": {"type": "STRING"},
    }
    if category == "ultrasound":
        props["exam_date"] = {"type": "STRING", "nullable": True}
        props["ga_weeks"] = {"type": "INTEGER", "nullable": True}
        props["ga_days"] = {"type": "INTEGER", "nullable": True}
        props["ultrasound_edd"] = {"type": "STRING", "nullable": True}
        props["bpd_mm"] = {"type": "NUMBER", "nullable": True}
        props["ac_mm"] = {"type": "NUMBER", "nullable": True}
        props["fl_mm"] = {"type": "NUMBER", "nullable": True}
        props["efw_g"] = {"type": "INTEGER", "nullable": True}
        props["fetal_hr_bpm"] = {"type": "INTEGER", "nullable": True}
    return {"type": "OBJECT", "properties": props, "required": list(props.keys())}


def build_gemini_request(
    category: str,
    image_b64: str,
    mime: str = "image/jpeg",
    model: Optional[str] = None,
    include_schema: bool = True,
) -> dict:
    """Gemini REST generateContent 요청(URL·헤더 제외 본문). 키는 절대 넣지 않는다.

    model을 생략하면 환경변수 GEMINI_MODEL → 없으면 DEFAULT_MODEL을 쓴다.
    """
    mdl = resolve_model(model)
    gen_config: dict[str, Any] = {
        "responseMimeType": "application/json",
        "temperature": 0.15,
        "maxOutputTokens": 1200,
    }
    if include_schema:
        gen_config["responseSchema"] = build_response_schema(category)
    # gemini-2.5-flash는 기본 '생각' 과정이 길어 15초 제한을 넘기기 쉬워 끈다.
    if mdl.startswith("gemini-2.5-flash"):
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}
    return {
        "url": "%s/%s:generateContent" % (GEMINI_API_BASE, mdl),
        "body": {
            "systemInstruction": {"parts": [{"text": build_system_prompt(category)}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": build_user_prompt(category)},
                        {"inline_data": {"mime_type": mime, "data": image_b64}},
                    ],
                }
            ],
            "generationConfig": gen_config,
        },
    }


# ---------------------------------------------------------------------------
# 정규화 도우미
# ---------------------------------------------------------------------------


def _to_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        n = float(value)
        if math.isnan(n) or math.isinf(n):
            return None
        return n
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        m = re.match(r"^[-+]?\d+(?:\.\d+)?", s)
        if not m:
            return None
        try:
            return float(m.group(0))
        except ValueError:
            return None
    return None


def _to_int_in_range(value: Any, lo: int, hi: int) -> Optional[int]:
    n = _to_number(value)
    if n is None:
        return None
    v = int(round(n))
    if v < lo or v > hi:
        return None
    return v


def _to_float_in_range(value: Any, lo: float, hi: float, ndigits: int = 1) -> Optional[float]:
    n = _to_number(value)
    if n is None:
        return None
    if n < lo or n > hi:
        return None
    return round(n, ndigits)


def _to_iso_date(value: Any) -> Optional[str]:
    """'YYYY-MM-DD' 형식의 실제 달력 날짜만 통과시킨다. 형식·날짜가 틀리면 None.

    예: "2026-12-18" → "2026-12-18", "2026-02-30"/"18/12/2026"/"2026-12-18 10:55"/1998-12-24 → None
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not US_DATE_RE.match(s):
        return None
    try:
        d = _date.fromisoformat(s)
    except ValueError:
        return None
    if d.year < US_DATE_YEAR_RANGE[0] or d.year > US_DATE_YEAR_RANGE[1]:
        return None
    return d.isoformat()


def compute_ga_from_exam(exam_date: Any, base_edd: Any) -> Optional[dict]:
    """촬영일(exam_date)과 사용자의 기준 출산예정일(base_edd)로 촬영일 기준 실제 주수를 계산한다.

    출산예정일 = 임신 280일(40주 0일)로 보고, EDD까지 남은 일수를 280에서 뺀다.
    예) 2026-12-18 촬영 · EDD 2027-01-10 → 23일 남음 → 280 - 23 = 257일 = 36주 5일.
    프론트엔드(public/index.html)의 computeGaFromExam()과 같은 계산이다. 계산 불가면 None.
    """
    e = _to_iso_date(exam_date)
    b = _to_iso_date(base_edd)
    if not e or not b:
        return None
    diff = (_date.fromisoformat(b) - _date.fromisoformat(e)).days
    total = 280 - diff
    if total < 0 or total > 44 * 7 + 6:
        return None
    weeks, days = divmod(total, 7)
    return {"weeks": weeks, "days": days, "total_days": total, "label": "%d주 %d일" % (weeks, days)}


def _clean_text(value: Any, max_len: int = 300) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        if isinstance(value, (list, tuple)):
            value = " ".join(str(v) for v in value if v is not None)
        else:
            value = str(value)
    s = re.sub(r"\s+", " ", value).strip()
    return s[:max_len]


def _clean_hex(value: Any, fallback: str) -> str:
    if isinstance(value, str):
        s = value.strip()
        if HEX_RE.match(s):
            return s.upper()
    return fallback


def _clean_key(value: Any, fallback: str) -> str:
    if isinstance(value, str):
        s = value.strip().lower()
        if KEY_RE.match(s):
            return s
    return fallback


def _normalize_bars(raw_bars: Any, category: str) -> list:
    # 초음파/검진 사진은 비율 막대를 쓰지 않는다.
    if category == "ultrasound":
        return []
    items: list[dict] = []
    if isinstance(raw_bars, list):
        for i, item in enumerate(raw_bars[:6]):
            if not isinstance(item, dict):
                continue
            label = _clean_text(item.get("label") or item.get("key"), 24)
            share = _to_number(item.get("share"))
            if not label or share is None:
                continue
            level = item.get("level") if item.get("level") in LEVELS else "info"
            items.append(
                {
                    "key": _clean_key(item.get("key"), "item%d" % (i + 1)),
                    "label": label,
                    "share": share,
                    "level": level,
                    "color": _clean_hex(item.get("color"), BAR_COLORS[i % len(BAR_COLORS)]),
                }
            )
    if not items:
        return []
    # 모델이 퍼센트(예: 60)로 준 경우를 0~1로 바꾼다.
    top = max(abs(b["share"]) for b in items)
    if top > 1.5:
        for b in items:
            b["share"] = b["share"] / 100.0
    for b in items:
        b["share"] = max(0.0, min(1.0, float(b["share"])))
    total = sum(b["share"] for b in items)
    if total > 0:
        for b in items:
            b["share"] = round(b["share"] / total, 4)
    return items


def _normalize_flags(raw_flags: Any, category: str) -> list:
    out: list[dict] = []
    if isinstance(raw_flags, list):
        for item in raw_flags[:4]:
            if isinstance(item, str):
                label = _clean_text(item, 60)
                if label:
                    out.append({"level": "info", "label": label, "detail": ""})
                continue
            if not isinstance(item, dict):
                continue
            label = _clean_text(item.get("label") or item.get("title") or item.get("message"), 60)
            if not label:
                continue
            level = item.get("level") if item.get("level") in LEVELS else "info"
            detail = _clean_text(item.get("detail") or item.get("description"), 200)
            out.append({"level": level, "label": label, "detail": detail})
    if category == "ultrasound":
        # 초음파는 판독 품질 알림만: 의학적 경고(alert)는 notice로 낮춘다.
        for f in out:
            if f["level"] == "alert":
                f["level"] = "notice"
    return out[:4]


def _normalize_check_points(raw: Any, category: str) -> list:
    out: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                item = item.get("text") or item.get("label") or ""
            s = _clean_text(item, 160)
            if s and s not in out:
                out.append(s)
            if len(out) >= 5:
                break
    if not out:
        out = list(DEFAULT_CHECK_POINTS.get(category, []))
    return out


def _normalize_confidence(value: Any) -> str:
    if isinstance(value, str):
        v = value.strip().lower()
        if v in CONFIDENCE_KO:
            return CONFIDENCE_KO[v]
    return "low"


def normalize_gemini_result(category: str, raw: Any) -> dict:
    """Gemini가 돌려준 JSON(dict)을 화면·저장용 표준 형태로 정규화·검증한다.

    - 없는 값은 절대 지어내지 않는다(null 유지).
    - 범위를 벗어나거나 해석할 수 없는 수치는 null로 비운다.
    - 초음파 수치·날짜 필드(exam_date, ultrasound_edd 포함)는 ultrasound 카테고리에서만 채워진다.
    - 날짜 필드는 유효한 YYYY-MM-DD만 통과시키고 아니면 null로 비운다.
    """
    if category not in CATEGORIES:
        raise ApiError(
            400,
            "invalid_category",
            "category는 feed, diaper, skin, sleep, ultrasound 중 하나여야 해요.",
        )
    if not isinstance(raw, dict):
        raw = {}

    result: dict[str, Any] = {
        "summary": _clean_text(raw.get("summary"), 400) or DEFAULT_SUMMARY[category],
        "bars": _normalize_bars(raw.get("bars"), category),
        "check_points": _normalize_check_points(raw.get("check_points"), category),
        "suggested_memo": _clean_text(raw.get("suggested_memo"), 120),
        "flags": _normalize_flags(raw.get("flags"), category),
        "confidence": _normalize_confidence(raw.get("confidence")),
        "extracted_text": "",
    }
    for field in US_FIELDS:
        result[field] = None
    for field in US_DATE_FIELDS:
        result[field] = None

    if category == "ultrasound":
        dropped: list[str] = []
        for field in US_DATE_FIELDS:
            # 형식이 틀리거나 달력에 없는 날짜는 지어낸 값으로 보고 null 처리한다.
            result[field] = _to_iso_date(raw.get(field))
        for field in US_FIELDS:
            value = raw.get(field)
            lo, hi = US_RANGES[field]
            if field in ("bpd_mm", "ac_mm", "fl_mm"):
                norm = _to_float_in_range(value, float(lo), float(hi), 1)
            else:
                norm = _to_int_in_range(value, int(lo), int(hi))
            if norm is None and value is not None and str(value).strip() != "":
                # 값이 들어왔는데 범위 밖/해석 불가 → 지어낸 값으로 보고 비운다. (fetal_hr_bpm은 40~250 정수만 허용)
                dropped.append(field)
            result[field] = norm
        if result["ga_weeks"] is None:
            result["ga_days"] = None  # 주 없이 일만 남는 값은 저장할 수 없다.
        result["extracted_text"] = _clean_text(raw.get("extracted_text"), 200)
        if dropped and len(result["flags"]) < 4:
            result["flags"].append(
                {
                    "level": "notice",
                    "label": "범위를 벗어난 수치를 비워 두었어요",
                    "detail": "사진과 비교해 직접 입력해 주세요.",
                }
            )
    return result


# ---------------------------------------------------------------------------
# 이미지 요청 검증
# ---------------------------------------------------------------------------


def _sniff_mime(raw: bytes) -> Optional[str]:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_analyze_payload(payload: Any) -> tuple[str, str, str]:
    """요청 본문 검증 → (category, base64 문자열, mime). 잘못되면 ApiError(400/413)."""
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_request", "요청 형식이 올바르지 않아요.")

    category = payload.get("category")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ApiError(
            400,
            "invalid_category",
            "category는 feed, diaper, skin, sleep, ultrasound 중 하나여야 해요.",
        )

    image = payload.get("image")
    if image is None:
        image = payload.get("image_base64") or payload.get("data_url")
    if not isinstance(image, str) or not image.strip():
        raise ApiError(400, "missing_image", "분석할 사진(image)이 없어요.")

    image = image.strip()
    mime: Optional[str] = None
    b64: Optional[str] = None
    if image.lower().startswith("data:"):
        m = DATA_URL_RE.match(image)
        if not m:
            raise ApiError(400, "invalid_image", "JPG·PNG·WEBP 사진만 분석할 수 있어요.")
        mime = m.group(1).lower()
        b64 = m.group(2)
    else:
        mime = payload.get("mime") or payload.get("mime_type") or "image/jpeg"
        mime = str(mime).strip().lower()
        b64 = image
    if mime == "image/jpg":
        mime = "image/jpeg"
    if mime not in ALLOWED_MIME:
        raise ApiError(400, "invalid_image", "JPG·PNG·WEBP 사진만 분석할 수 있어요.")

    b64 = re.sub(r"\s+", "", b64 or "")
    if not b64:
        raise ApiError(400, "missing_image", "분석할 사진(image)이 없어요.")
    if len(b64) > MAX_IMAGE_B64_CHARS:
        raise ApiError(413, "image_too_large", "사진이 너무 커요(2MB 이하). 사진을 다시 골라 주세요.")

    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(400, "invalid_image", "사진 데이터를 읽지 못했어요. 사진을 다시 골라 주세요.")
    if not raw:
        raise ApiError(400, "invalid_image", "사진 데이터가 비어 있어요.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ApiError(413, "image_too_large", "사진이 너무 커요(2MB 이하). 사진을 다시 골라 주세요.")

    sniffed = _sniff_mime(raw)
    if sniffed is None:
        raise ApiError(400, "invalid_image", "사진 파일이 아니에요. JPG·PNG·WEBP 사진을 골라 주세요.")
    mime = sniffed
    return category, b64, mime


# ---------------------------------------------------------------------------
# Gemini 호출
# ---------------------------------------------------------------------------


def read_api_key() -> str:
    """환경변수 GEMINI_API_KEY에서만 키를 읽는다."""
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def resolve_model(model: Optional[str] = None) -> str:
    m = model if model is not None else (os.environ.get("GEMINI_MODEL") or "")
    m = str(m).strip()
    if not m:
        m = DEFAULT_MODEL
    if not MODEL_RE.match(m):
        raise ApiError(503, "invalid_model", "AI 모델 설정(GEMINI_MODEL) 값이 올바르지 않아요.")
    return m


def _gemini_error_text(data: Any) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return ("%s %s" % (err.get("status") or "", err.get("message") or "")).strip()
        if isinstance(err, str):
            return err
    return ""


def _extract_candidate_text(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    cands = data.get("candidates")
    if not isinstance(cands, list) or not cands:
        return ""
    first = cands[0] if isinstance(cands[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    texts = []
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("text"), str):
            texts.append(p["text"])
    return "\n".join(texts).strip()


def _parse_json_loose(text: str) -> Optional[dict]:
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", t)
        t = re.sub(r"\s*```\s*$", "", t)
    candidates = [t]
    i, j = t.find("{"), t.rfind("}")
    if i != -1 and j > i:
        candidates.append(t[i : j + 1])
    for c in candidates:
        try:
            val = json.loads(c)
        except (ValueError, TypeError):
            continue
        if isinstance(val, dict):
            return val
    return None


def _map_gemini_http_error(status: int, data: Any) -> ApiError:
    err = _gemini_error_text(data)
    low = err.lower()
    if status == 429 or "resource_exhausted" in low or "quota" in low or "rate limit" in low:
        return ApiError(
            429,
            "rate_limited",
            "AI 판독 요청이 잠시 많아요(사용량 한도). 1분쯤 뒤에 다시 시도해 주세요.",
        )
    if status in (401, 403) or "api_key_invalid" in low or "api key not valid" in low or "invalid api key" in low:
        return ApiError(
            503,
            "upstream_auth",
            "AI 판독 키가 올바르지 않아요. 운영자가 환경변수 GEMINI_API_KEY를 확인해야 해요.",
        )
    if status == 404:
        return ApiError(
            503,
            "model_not_found",
            "설정된 AI 모델을 찾지 못했어요. 운영자가 GEMINI_MODEL 값을 확인해야 해요.",
        )
    if status >= 500:
        return ApiError(
            502,
            "upstream_error",
            "AI 판독 서비스가 잠시 응답하지 않아요. 잠시 후 다시 시도해 주세요.",
        )
    return ApiError(
        502,
        "upstream_error",
        "AI 판독에 실패했어요. 잠시 후 다시 시도해 주세요.",
    )


def call_gemini(
    category: str,
    image_b64: str,
    mime: str,
    api_key: str,
    model: str = DEFAULT_MODEL,
    timeout: int = GEMINI_TIMEOUT,
    http_post: Optional[Callable[..., Any]] = None,
) -> dict:
    """Gemini generateContent 호출 → 정규화된 판독 결과 dict."""
    if not api_key or not str(api_key).strip():
        raise ApiError(
            503,
            "key_not_configured",
            "AI 판독 키가 아직 설정되지 않았어요. 지금도 기록은 직접 입력해 저장할 수 있어요.",
        )
    post = http_post or requests.post
    req = build_gemini_request(category, image_b64, mime, model)
    headers = {"Content-Type": "application/json", "x-goog-api-key": str(api_key).strip()}

    def _send(url: str, body: dict):
        try:
            return post(url, headers=headers, json=body, timeout=timeout)
        except requests.Timeout:
            raise ApiError(
                504,
                "timeout",
                "AI 판독이 %d초 안에 끝나지 않았어요. 잠시 후 다시 시도해 주세요." % timeout,
            )
        except requests.RequestException:
            raise ApiError(
                502,
                "upstream_unreachable",
                "AI 판독 서버에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.",
            )

    resp = _send(req["url"], req["body"])
    status = getattr(resp, "status_code", 0)
    try:
        data = resp.json()
    except ValueError:
        data = None

    # 모델이 responseSchema를 지원하지 않아 400이 나면 스키마 없이 한 번 더 시도한다.
    if status == 400 and isinstance(data, dict) and "responseSchema" in req["body"]["generationConfig"]:
        err_low = _gemini_error_text(data).lower()
        if "schema" in err_low or "unknown name" in err_low:
            body2 = json.loads(json.dumps(req["body"]))
            body2["generationConfig"].pop("responseSchema", None)
            resp = _send(req["url"], body2)
            status = getattr(resp, "status_code", 0)
            try:
                data = resp.json()
            except ValueError:
                data = None

    if status != 200:
        raise _map_gemini_http_error(status, data)

    text = _extract_candidate_text(data)
    raw = _parse_json_loose(text)
    if raw is None:
        raise ApiError(
            502,
            "bad_ai_response",
            "AI 판독 응답을 해석하지 못했어요. 잠시 후 다시 시도해 주세요.",
        )
    return normalize_gemini_result(category, raw)


def analyze_payload(
    payload: Any,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    http_post: Optional[Callable[..., Any]] = None,
    timeout: int = GEMINI_TIMEOUT,
) -> dict:
    """POST /api/analyze의 핵심 로직 (Flask 없이도 테스트 가능)."""
    category, b64, mime = validate_analyze_payload(payload)
    key = (api_key if api_key is not None else read_api_key()).strip()
    if not key:
        raise ApiError(
            503,
            "key_not_configured",
            "AI 판독 키가 아직 설정되지 않았어요. 운영자가 환경변수 GEMINI_API_KEY를 등록하면 사진 판독이 시작돼요. 지금도 기록은 직접 입력해 저장할 수 있어요.",
        )
    mdl = resolve_model(model)
    result = call_gemini(category, b64, mime, key, mdl, timeout=timeout, http_post=http_post)
    out: dict[str, Any] = {
        "ok": True,
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "engine": {
            "is_ai_vision": True,
            "llm_connected": True,
            "provider": "google_gemini",
            "model": mdl,
            "label": "Gemini Vision 참고 판독",
            "note": ENGINE_NOTE,
        },
        "disclaimer": DISCLAIMER,
    }
    out.update(result)
    return out


# ---------------------------------------------------------------------------
# 인증 — 가족 비밀번호 1개(APP_PASSCODE) + HMAC 서명 세션 토큰
# ---------------------------------------------------------------------------

APP_PASSCODE_ENV = "APP_PASSCODE"
SESSION_COOKIE_NAME = "bv_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30일
AUTH_REQUIRED = True  # 이 앱은 항상 가족 비밀번호 잠금을 요구한다(미설정이면 데이터 API는 503).
PASSCODE_NOT_CONFIGURED_MSG = "Vercel 환경변수에 APP_PASSCODE를 먼저 설정해 주세요."
SESSION_KEY_PURPOSE = b"bvweb-session-v1"


def read_passcode() -> str:
    """환경변수 APP_PASSCODE에서만 가족 비밀번호를 읽는다(코드·파일·응답에 남기지 않는다)."""
    return (os.environ.get(APP_PASSCODE_ENV) or "").strip()


def passcode_configured() -> bool:
    return bool(read_passcode())


def check_passcode(candidate: Any) -> bool:
    """입력한 가족 비밀번호를 상수시간 비교(hmac.compare_digest)로 확인한다."""
    expected = read_passcode()
    if not expected or not isinstance(candidate, str):
        return False
    return hmac.compare_digest(candidate.strip().encode("utf-8"), expected.encode("utf-8"))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _session_key(passcode: str) -> bytes:
    """APP_PASSCODE에서 세션 서명 키를 파생한다 — 비밀번호를 바꾸면 기존 토큰은 모두 무효가 된다."""
    return hmac.new(passcode.encode("utf-8"), SESSION_KEY_PURPOSE, hashlib.sha256).digest()


def create_session_token(
    passcode: Optional[str] = None,
    now: Optional[int] = None,
    ttl: int = SESSION_TTL_SECONDS,
) -> str:
    """HMAC-SHA256으로 서명한 만료 시각 포함 세션 토큰(stateless)."""
    p = read_passcode() if passcode is None else passcode
    if not p:
        raise ApiError(503, "passcode_not_configured", PASSCODE_NOT_CONFIGURED_MSG)
    issued = int(time.time() if now is None else now)
    payload = json.dumps({"v": 1, "iat": issued, "exp": issued + int(ttl)}, separators=(",", ":"), sort_keys=True)
    body = _b64url_encode(payload.encode("utf-8"))
    sig = _b64url_encode(hmac.new(_session_key(p), body.encode("ascii"), hashlib.sha256).digest())
    return body + "." + sig


def verify_session_token(token: Any, passcode: Optional[str] = None, now: Optional[int] = None) -> Optional[dict]:
    """토큰 서명과 만료 시각을 확인한다. 통과하면 payload dict, 아니면 None."""
    p = read_passcode() if passcode is None else passcode
    if not p or not isinstance(token, str):
        return None
    token = token.strip()
    if not token or len(token) > 2048 or "." not in token:
        return None
    body, _, sig = token.partition(".")
    expected = _b64url_encode(hmac.new(_session_key(p), body.encode("ascii", "ignore"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return None
    if exp <= int(time.time() if now is None else now):
        return None
    return data


# ---------------------------------------------------------------------------
# 데이터베이스 — Neon Postgres (Vercel Storage 연동, 환경변수에서만 연결 문자열을 읽는다)
# ---------------------------------------------------------------------------

DB_URL_ENV_KEYS = ("POSTGRES_URL", "DATABASE_URL", "POSTGRES_URL_NON_POOLING", "DATABASE_URL_UNPOOLED")
DB_CONNECT_TIMEOUT = 8
SCHEMA_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS bv_settings ("
    "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
    "CREATE TABLE IF NOT EXISTS bv_records ("
    "id TEXT PRIMARY KEY, category TEXT NOT NULL, created_at TEXT NOT NULL, "
    "payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
)
RECORD_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_RECORD_JSON_BYTES = 400_000
MAX_BULK_RECORDS = 500
SETTING_KEYS = ("base_edd",)
UPSERT_RECORD_SQL = (
    "INSERT INTO bv_records (id, category, created_at, payload, updated_at) "
    "VALUES (%s, %s, %s, %s::jsonb, NOW()) "
    "ON CONFLICT (id) DO UPDATE SET category = EXCLUDED.category, created_at = EXCLUDED.created_at, "
    "payload = EXCLUDED.payload, updated_at = NOW()"
)
UPSERT_SETTING_SQL = (
    "INSERT INTO bv_settings (key, value, updated_at) VALUES (%s, %s, NOW()) "
    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"
)

_SCHEMA_READY = False
_SCHEMA_LOCK = threading.Lock()


def _is_local_db_host(host: str) -> bool:
    h = (host or "").lower()
    return h in ("localhost", "127.0.0.1", "::1", "[::1]", "")


def ensure_sslmode(url: str) -> str:
    """로컬이 아닌 DB URL에 sslmode=require가 없으면 붙인다."""
    if not url:
        return ""
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return url
    if _is_local_db_host(host) or "sslmode=" in url.lower():
        return url
    return url + ("&" if "?" in url else "?") + "sslmode=require"


def read_database_url() -> str:
    for key in DB_URL_ENV_KEYS:
        v = (os.environ.get(key) or "").strip()
        if v:
            return ensure_sslmode(v)
    return ""


def db_configured() -> bool:
    return bool(read_database_url())


def _connect_db():
    url = read_database_url()
    if not url:
        raise ApiError(
            503,
            "db_not_configured",
            "데이터베이스가 아직 연결되지 않았어요. Vercel Storage에서 Neon Postgres를 연결해 주세요.",
        )
    try:
        import psycopg  # 테스트·DB 미연결 환경에서 import 비용을 아끼려고 지연 import
    except Exception:
        raise ApiError(503, "db_driver_missing", "데이터베이스 드라이버를 불러오지 못했어요.")
    try:
        # prepare_threshold=None: PgBouncer(풀링) 연결에서도 안전하도록 서버측 prepared statement를 끈다.
        return psycopg.connect(url, connect_timeout=DB_CONNECT_TIMEOUT, prepare_threshold=None)
    except Exception as exc:  # noqa: BLE001
        print("bvweb db connect failed:", type(exc).__name__, file=sys.stderr)
        raise ApiError(503, "db_unreachable", "데이터베이스에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.")


def ensure_schema(conn) -> None:
    """프로세스당 한 번만 CREATE TABLE IF NOT EXISTS(멱등)를 실행한다."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        with conn.cursor() as cur:
            for stmt in SCHEMA_STATEMENTS:
                cur.execute(stmt)
        conn.commit()
        _SCHEMA_READY = True


def reset_schema_cache() -> None:
    """테스트용 — 프로세스 스키마 캐시를 초기화한다."""
    global _SCHEMA_READY
    _SCHEMA_READY = False


@contextlib.contextmanager
def _db_conn():
    conn = _connect_db()
    try:
        ensure_schema(conn)
        yield conn
        conn.commit()
    except ApiError:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        print("bvweb db error:", type(exc).__name__, file=sys.stderr)
        raise ApiError(503, "db_error", "데이터베이스 작업에 실패했어요. 잠시 후 다시 시도해 주세요.")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def db_ping() -> bool:
    """연결 확인 + 첫 호출 시 스키마 생성. 실패해도 예외를 던지지 않는다."""
    if not db_configured():
        return False
    try:
        with _db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return True
    except Exception:  # noqa: BLE001
        return False


def _decode_payload(value: Any) -> Optional[dict]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            val = json.loads(value)
            return val if isinstance(val, dict) else None
        except Exception:
            return None
    return None


def db_get_settings() -> dict:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM bv_settings")
            rows = cur.fetchall() or []
    return {str(k): str(v) for k, v in rows}


def db_set_setting(key: str, value: str) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(UPSERT_SETTING_SQL, (key, value))


def db_delete_setting(key: str) -> None:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM bv_settings WHERE key = %s", (key,))


def db_list_records() -> list:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM bv_records ORDER BY created_at DESC, id DESC")
            rows = cur.fetchall() or []
    out = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or not row:
            continue
        payload = _decode_payload(row[0])
        if payload and isinstance(payload.get("id"), str):
            out.append(payload)
    return out


def db_upsert_record(rec: dict) -> dict:
    payload_json = json.dumps(rec, ensure_ascii=False)
    created_at = rec.get("ts") or rec.get("date") or ""
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(UPSERT_RECORD_SQL, (rec["id"], rec["category"], str(created_at), payload_json))
    return rec


def db_upsert_records(recs: list) -> int:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            for rec in recs:
                payload_json = json.dumps(rec, ensure_ascii=False)
                created_at = rec.get("ts") or rec.get("date") or ""
                cur.execute(UPSERT_RECORD_SQL, (rec["id"], rec["category"], str(created_at), payload_json))
    return len(recs)


def db_delete_record(rec_id: str) -> bool:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM bv_records WHERE id = %s", (rec_id,))
            return bool(getattr(cur, "rowcount", 0) and cur.rowcount > 0)


def validate_record_payload(raw: Any) -> dict:
    """기록 1개를 검증하고 저장용 dict로 돌려준다(전체 기록 객체를 payload에 그대로 보존)."""
    if not isinstance(raw, dict):
        raise ApiError(400, "invalid_record", "기록 형식이 올바르지 않아요.")
    rec_id = raw.get("id")
    if not isinstance(rec_id, str) or not RECORD_ID_RE.match(rec_id.strip()):
        raise ApiError(400, "invalid_record_id", "기록 id가 올바르지 않아요.")
    category = raw.get("category")
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ApiError(
            400,
            "invalid_category",
            "category는 feed, diaper, skin, sleep, ultrasound 중 하나여야 해요.",
        )
    ts = raw.get("ts")
    if ts is not None and not isinstance(ts, str):
        raise ApiError(400, "invalid_record", "기록 시간(ts)은 문자열이어야 해요.")
    rec = dict(raw)
    rec["id"] = rec_id.strip()
    try:
        dumped = json.dumps(rec, ensure_ascii=False)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_record", "기록을 JSON으로 저장할 수 없어요.")
    if len(dumped.encode("utf-8")) > MAX_RECORD_JSON_BYTES:
        raise ApiError(413, "record_too_large", "기록에 담긴 사진이 너무 커요(저장 한도 초과).")
    return rec


# ---------------------------------------------------------------------------
# Flask 앱 (Vercel WSGI 진입점 `app`)
# ---------------------------------------------------------------------------

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.normpath(os.path.join(_BASE_DIR, "..", "public"))

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
app.json.ensure_ascii = False


def _json_error(err: ApiError):
    resp = jsonify(err.to_dict())
    resp.status_code = err.status
    return resp


@app.after_request
def _no_store(resp):
    if request.path.startswith("/api/") or request.path in ("/health", "/analyze"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# Vercel 리라이트(/api/* → /api/analyze)에서도 경로가 어느 쪽으로 보이든 동작하게 GET은 모두 health.
@app.get("/api/health")
@app.get("/health")
@app.get("/api/analyze")
@app.get("/analyze")
def api_health():
    key = read_api_key()
    try:
        model = resolve_model()
    except ApiError:
        model = DEFAULT_MODEL
    out = {
        "ok": True,
        "configured": bool(key),
        "provider": "google_gemini",
        "model": model,
        "db_configured": db_configured(),
        "db_connected": False,
        "auth_required": AUTH_REQUIRED,
        "passcode_configured": passcode_configured(),
    }
    if out["db_configured"]:
        out["db_connected"] = db_ping()
    return jsonify(out)


# ---------------------------------------------------------------------------
# 요청 인증 도우미
# ---------------------------------------------------------------------------


def _request_token() -> str:
    """Authorization: Bearer <token> · X-App-Token 헤더 · HttpOnly 쿠키 순서로 토큰을 찾는다."""
    auth = request.headers.get("Authorization") or ""
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    x = (request.headers.get("X-App-Token") or "").strip()
    if x:
        return x
    return (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()


def _request_authenticated() -> bool:
    if not passcode_configured():
        return False
    return verify_session_token(_request_token()) is not None


def _json_message(status: int, code: str, message: str):
    resp = jsonify({"ok": False, "error": message, "code": code})
    resp.status_code = int(status)
    return resp


def _passcode_not_configured_response():
    """APP_PASSCODE 미설정 — 아무 기록도 인증 없이 노출하지 않는다(503)."""
    resp = jsonify(
        {
            "ok": False,
            "error": "passcode_not_configured",
            "code": "passcode_not_configured",
            "message": PASSCODE_NOT_CONFIGURED_MSG,
        }
    )
    resp.status_code = 503
    return resp


def _require_passcode_and_auth():
    """잠금 순서: APP_PASSCODE 미설정 → 503, 로그인 전 → 401. 통과하면 (True, None)."""
    if not passcode_configured():
        return False, _passcode_not_configured_response()
    if not _request_authenticated():
        return False, _json_message(401, "unauthorized", "가족 비밀번호로 먼저 잠금을 풀어 주세요.")
    return True, None


def _db_not_configured_error():
    return _json_message(
        503,
        "db_not_configured",
        "데이터베이스가 아직 연결되지 않았어요. Vercel Storage에서 Neon Postgres를 연결해 주세요.",
    )


def _set_session_cookie(resp, token: str, max_age: int) -> None:
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=max_age,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
    )


# ---------------------------------------------------------------------------
# 가족 비밀번호 인증 라우트
# ---------------------------------------------------------------------------


@app.post("/api/auth/login")
def api_auth_login():
    if not passcode_configured():
        return _passcode_not_configured_response()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _json_error(ApiError(400, "invalid_json", "요청 본문이 JSON 객체가 아니에요."))
    candidate = payload.get("passcode")
    if not isinstance(candidate, str) or not candidate.strip():
        return _json_error(ApiError(400, "missing_passcode", "가족 비밀번호를 입력해 주세요."))
    if not check_passcode(candidate):
        return _json_message(401, "invalid_passcode", "가족 비밀번호가 맞지 않아요. 다시 확인해 주세요.")
    token = create_session_token()
    resp = jsonify({"ok": True, "token": token, "expires_in": SESSION_TTL_SECONDS})
    _set_session_cookie(resp, token, SESSION_TTL_SECONDS)
    return resp


@app.post("/api/auth/logout")
def api_auth_logout():
    resp = jsonify({"ok": True})
    _set_session_cookie(resp, "", 0)
    return resp


@app.get("/api/auth/me")
def api_auth_me():
    configured = passcode_configured()
    return jsonify(
        {
            "ok": True,
            "authenticated": _request_authenticated() if configured else False,
            "db_configured": db_configured(),
            "auth_required": AUTH_REQUIRED,
            "passcode_configured": configured,
        }
    )


# ---------------------------------------------------------------------------
# 기록 · 설정 라우트 (Neon Postgres)
# ---------------------------------------------------------------------------


@app.get("/api/records")
def api_records_list():
    ok, err = _require_passcode_and_auth()
    if not ok:
        return err
    if not db_configured():
        return _db_not_configured_error()
    records = db_list_records()
    settings = db_get_settings()
    return jsonify({"ok": True, "records": records, "settings": settings})


@app.post("/api/records")
def api_records_upsert():
    ok, err = _require_passcode_and_auth()
    if not ok:
        return err
    if not db_configured():
        return _db_not_configured_error()
    payload = request.get_json(silent=True)
    if isinstance(payload, dict) and isinstance(payload.get("record"), dict) and "id" not in payload:
        payload = payload["record"]
    try:
        rec = validate_record_payload(payload)
        db_upsert_record(rec)
    except ApiError as err:
        return _json_error(err)
    return jsonify({"ok": True, "record": rec})


@app.post("/api/records/bulk")
def api_records_bulk():
    ok, err = _require_passcode_and_auth()
    if not ok:
        return err
    if not db_configured():
        return _db_not_configured_error()
    payload = request.get_json(silent=True)
    items = None
    if isinstance(payload, dict):
        items = payload.get("records")
    elif isinstance(payload, list):
        items = payload
    if not isinstance(items, list):
        return _json_error(ApiError(400, "invalid_request", "records 배열이 필요해요."))
    if not items:
        return jsonify({"ok": True, "upserted": 0, "ids": []})
    if len(items) > MAX_BULK_RECORDS:
        return _json_error(
            ApiError(413, "too_many_records", "한 번에 올릴 수 있는 기록은 %d개까지예요." % MAX_BULK_RECORDS)
        )
    try:
        cleaned = [validate_record_payload(r) for r in items]
        n = db_upsert_records(cleaned)
    except ApiError as err:
        return _json_error(err)
    return jsonify({"ok": True, "upserted": n, "ids": [r["id"] for r in cleaned]})


@app.delete("/api/records")
def api_records_delete():
    ok, err = _require_passcode_and_auth()
    if not ok:
        return err
    if not db_configured():
        return _db_not_configured_error()
    rec_id = (request.args.get("id") or "").strip()
    if not rec_id:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict) and isinstance(payload.get("id"), str):
            rec_id = payload["id"].strip()
    if not rec_id or not RECORD_ID_RE.match(rec_id):
        return _json_error(ApiError(400, "missing_id", "지울 기록 id가 필요해요."))
    try:
        deleted = db_delete_record(rec_id)
    except ApiError as err:
        return _json_error(err)
    return jsonify({"ok": True, "deleted": bool(deleted), "id": rec_id})


@app.put("/api/settings")
def api_settings_update():
    ok, err = _require_passcode_and_auth()
    if not ok:
        return err
    if not db_configured():
        return _db_not_configured_error()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _json_error(ApiError(400, "invalid_json", "요청 본문이 JSON 객체가 아니에요."))
    if "base_edd" not in payload:
        return _json_error(ApiError(400, "invalid_request", "저장할 설정(base_edd)이 없어요."))
    raw_edd = payload.get("base_edd")
    try:
        if raw_edd in (None, ""):
            db_delete_setting("base_edd")
        else:
            clean = _to_iso_date(raw_edd)
            if not clean:
                return _json_error(
                    ApiError(400, "invalid_base_edd", "기준 출산예정일은 YYYY-MM-DD 형식이어야 해요.")
                )
            db_set_setting("base_edd", clean)
        settings = db_get_settings()
    except ApiError as err:
        return _json_error(err)
    return jsonify({"ok": True, "settings": settings})


@app.post("/api/analyze")
@app.post("/analyze")
@app.post("/")
def api_analyze():
    # 가족 비밀번호가 설정·인증되지 않았으면 AI 판독을 막아 Gemini API 사용량이 새지 않게 한다.
    ok, err = _require_passcode_and_auth()
    if not ok:
        return err
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _json_error(
            ApiError(400, "invalid_json", "요청 본문이 JSON 객체가 아니에요.")
        )
    try:
        out = analyze_payload(payload)
    except ApiError as err:
        return _json_error(err)
    except Exception:  # noqa: BLE001 - 예상 못 한 오류도 JSON 500으로
        return _json_error(
            ApiError(500, "server_error", "서버에서 예상치 못한 문제가 생겼어요. 잠시 후 다시 시도해 주세요.")
        )
    return jsonify(out), 200


@app.get("/")
def index_page():
    idx = os.path.join(PUBLIC_DIR, "index.html")
    if os.path.isfile(idx):
        return send_from_directory(PUBLIC_DIR, "index.html")
    return jsonify({"ok": True, "service": "baby_vision_web"}), 200


@app.errorhandler(ApiError)
def _handle_api_error(err: ApiError):
    return _json_error(err)


@app.errorhandler(RequestEntityTooLarge)
def _handle_413(_err):
    return _json_error(
        ApiError(413, "too_large", "요청이 너무 커요(사진 2MB 이하). 사진을 다시 골라 주세요.")
    )


@app.errorhandler(404)
def _handle_404(_err):
    return _json_error(ApiError(404, "not_found", "요청한 주소를 찾지 못했어요."))


@app.errorhandler(405)
def _handle_405(_err):
    return _json_error(ApiError(405, "method_not_allowed", "지원하지 않는 요청 방식이에요."))


@app.errorhandler(500)
def _handle_500(_err):
    return _json_error(
        ApiError(500, "server_error", "서버에서 예상치 못한 문제가 생겼어요. 잠시 후 다시 시도해 주세요.")
    )


@app.errorhandler(HTTPException)
def _handle_http(e: HTTPException):
    code = e.code or 500
    if code == 413:
        return _handle_413(e)
    return _json_error(ApiError(code, "http_error", "요청을 처리하지 못했어요."))


if __name__ == "__main__":
    port = int((os.environ.get("PORT") or "5000").strip() or "5000")
    app.run(host="127.0.0.1", port=port, debug=False)
