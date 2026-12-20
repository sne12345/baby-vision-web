# -*- coding: utf-8 -*-
"""밤톨이의 하루 — 공개 웹 번들 단위 테스트 (GEMINI_API_KEY 없이 전부 실행 가능).

검증 범위
  - 카테고리별 한국어 시스템 프롬프트 (초음파 수치·null 규칙 포함)
  - Gemini REST 요청 형태 (responseMimeType application/json, inline_data, 키는 헤더만)
  - Base64/이미지 형식/크기 검증 (400/413)
  - 초음파 JSON 파싱·정규화·null 처리·범위 검증 (Fetal HR 심박수 40~250 포함)
  - mock Gemini 응답 왕복 (성공·타임아웃 504·429·5xx·스키마 폴백·잘못된 JSON)
  - Flask 라우트 (/api/health, /api/analyze) + 키 미노출
  - 정적 HTML 검증 (외부 CDN 없음·하드코딩 키 없음·필수 입력칸·자동 채움·localStorage·내보내기·안내 문구)
  - 배포 설정 파일 (vercel.json·requirements.txt·.env.example·README_DEPLOY.md)
  - test_one_photo.py 헬퍼 (--help, 키 없음 처리, 1024px 압축)
"""

import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests
from lxml import html as lxml_html

ROOT = Path(__file__).resolve().parent
API_PATH = ROOT / "api" / "analyze.py"
HTML_PATH = ROOT / "public" / "index.html"
VERCEL_PATH = ROOT / "vercel.json"
REQ_PATH = ROOT / "requirements.txt"
ENV_EXAMPLE_PATH = ROOT / ".env.example"
README_PATH = ROOT / "README_DEPLOY.md"
HELPER_PATH = ROOT / "test_one_photo.py"

# 테스트 전용 가짜 가족 비밀번호·가짜 DB 주소 (실제 값 아님 — 운영 환경변수는 Vercel 대시보드에만)
TEST_PASSCODE = "test-family-passcode-123"
TEST_DB_URL = "postgresql://bvuser:not-a-real-secret@ep-test.neon.tech/neondb?sslmode=require"


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


analyze = _load_module("bvweb_analyze", API_PATH)


@contextlib.contextmanager
def clean_env(**extra):
    """GEMINI_API_KEY·GEMINI_MODEL·APP_PASSCODE·DB 환경변수를 지운 환경을 만들고 필요하면 덮어쓴다."""
    cleared = (
        "GEMINI_API_KEY", "GEMINI_MODEL", "APP_PASSCODE",
        "DATABASE_URL", "POSTGRES_URL", "POSTGRES_URL_NON_POOLING", "DATABASE_URL_UNPOOLED",
    )
    env = {k: v for k, v in os.environ.items() if k not in cleared}
    env.update(extra)
    with mock.patch.dict(os.environ, env, clear=True):
        yield


class AuthedClient:
    """Flask test_client 래퍼 — 모든 요청에 가족 세션 토큰(X-App-Token)을 붙인다."""

    def __init__(self, client, token=TEST_PASSCODE):
        self._client = client
        self._token = analyze.create_session_token(token)

    def _headers(self, kwargs):
        h = dict(kwargs.pop("headers", None) or {})
        h.setdefault("X-App-Token", self._token)
        return h

    def get(self, path, **kw):
        return self._client.get(path, headers=self._headers(kw), **kw)

    def post(self, path, **kw):
        return self._client.post(path, headers=self._headers(kw), **kw)

    def put(self, path, **kw):
        return self._client.put(path, headers=self._headers(kw), **kw)

    def delete(self, path, **kw):
        return self._client.delete(path, headers=self._headers(kw), **kw)


# 아주 작은 가짜 JPEG / PNG 바이트 (매직 넘버 검사용)
TINY_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 40
TINY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def data_url(raw, mime="image/jpeg"):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


class FakeResp:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class FakePost:
    """requests.post 대역 — 호출 인자를 기록하고 준비된 응답을 순서대로 돌려준다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if not self.responses:
            raise AssertionError("mock 응답이 부족해요")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def gemini_ok(text):
    return FakeResp(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def us_raw(**over):
    raw = {
        "summary": "2026-12-18 촬영, GA 36주 5일, EFW 2850g, BPD 91.2mm를 읽었어요.",
        "bars": [],
        "check_points": ["수치는 담당 산부인과 선생님 안내를 기준으로 해 주세요."],
        "suggested_memo": "초음파: 36주 5일 · EFW 2850g · BPD 91.2mm",
        "flags": [{"level": "info", "label": "수치를 읽었어요", "detail": ""}],
        "confidence": "high",
        "exam_date": "2026-12-18",
        "ga_weeks": 36,
        "ga_days": 5,
        "ultrasound_edd": "2027-01-10",
        "bpd_mm": 91.2,
        "ac_mm": 301,
        "fl_mm": 68,
        "efw_g": 2850,
        "fetal_hr_bpm": 159,
        "extracted_text": "2026-12-18 10:55:56AM GA 36w5d 2027-01-10 EFW 2850g BPD 91.2mm",
    }
    raw.update(over)
    return raw


def img2425_raw(**over):
    """실제 사용자 초음파 사진 IMG_2425(산본제일병원 2026-12-18)에서 확인된 필드 구조.

    헤더 촬영일 2026-12-18 10:55:56AM → exam_date 2026-12-18.
    BPD 9.49cm → 94.9mm(측정 GA 38w5d±22d 2026-12-27), AC 30.66cm → 306.6mm(측정 GA 34w4d±21d 2027-01-25),
    EFW1 2854g(종합 GA 36w1d 2027-01-14) → ga_weeks/ga_days = 36/1, ultrasound_edd = 2027-01-14.
    FL 없음 → null, Fetal HR 159 bpm(아랫단 도플러 섹션).
    """
    raw = {
        "summary": "촬영일 2026-12-18, GA 36주 1일, EFW 2854g, BPD 94.9mm, AC 306.6mm, Fetal HR 159bpm을 읽었어요. FL은 사진에 없어 비워 두었어요.",
        "bars": [],
        "check_points": ["수치는 담당 산부인과 선생님 안내를 기준으로 해 주세요."],
        "suggested_memo": "초음파(2026-12-18): 36주 1일 · EFW 2854g · BPD 94.9mm · AC 306.6mm · FHR 159bpm",
        "flags": [{"level": "info", "label": "일부 수치를 읽었어요", "detail": "FL은 사진에 없어 비워 두었어요."}],
        "confidence": "high",
        "exam_date": "2026-12-18",
        "ga_weeks": 36,
        "ga_days": 1,
        "ultrasound_edd": "2027-01-14",
        "bpd_mm": 94.9,
        "ac_mm": 306.6,
        "fl_mm": None,
        "efw_g": 2854,
        "fetal_hr_bpm": 159,
        "extracted_text": "2026-12-18 10:55:56AM BPD 9.49cm GA 38w5d±22d 2026-12-27 AC 30.66cm GA 34w4d±21d 2027-01-25 EFW1 2854g GA 36w1d 2027-01-14 Fetal HR 159 bpm",
    }
    raw.update(over)
    return raw


# ---------------------------------------------------------------------------
# 1. 프롬프트 · 요청 구성
# ---------------------------------------------------------------------------


class PromptAndRequestTests(unittest.TestCase):
    def test_prompts_for_all_categories_are_korean_and_distinct(self):
        prompts = {}
        for cat in analyze.CATEGORIES:
            p = analyze.build_system_prompt(cat)
            self.assertIsInstance(p, str)
            self.assertGreater(len(p), 400, msg=cat)
            self.assertIn("JSON", p)
            self.assertIn("진단", p)
            self.assertIn("null", p)
            self.assertIn(analyze.CATEGORY_LABELS[cat].split("/")[0], p + analyze.build_user_prompt(cat))
            prompts[cat] = p
        self.assertEqual(len(set(prompts.values())), len(analyze.CATEGORIES))

    def test_ultrasound_prompt_reads_ga_bpd_ac_fl_efw_and_forbids_inventing(self):
        p = analyze.build_system_prompt("ultrasound")
        for token in ("GA", "BPD", "AC", "FL", "EFW", "Fetal HR", "FHR", "심박수", "bpm",
                      "ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
            self.assertIn(token, p, msg=token)
        self.assertIn("지어내지 않는다", p)
        self.assertIn("null", p)
        self.assertIn("cm", p)
        self.assertIn("kg", p)
        self.assertIn("responseSchema".replace("responseSchema", "JSON"), p)

    def test_ultrasound_prompt_reads_fetal_hr_and_forbids_guessing(self):
        p = analyze.build_system_prompt("ultrasound")
        self.assertIn("Fetal HR", p)
        self.assertIn("FHR", p)
        self.assertIn("심박수", p)
        self.assertIn("fetal_hr_bpm", p)
        self.assertIn("bpm", p)
        self.assertIn("40~250", p)
        self.assertIn("추정하지 않는다", p)
        # 도플러 섹션 위치 안내
        self.assertIn("도플러", p)
        # 예전처럼 심박수를 '수치 필드에 넣지 않는 항목'으로 빼놓지 않는다
        self.assertNotIn("AFI, 심박수", p)
        self.assertIn("Fetal HR 159 bpm", p)
        self.assertIn("FHR 159 bpm", p)
        # 타 카테고리 프롬프트도 fetal_hr_bpm을 강제 null로 지시
        for cat in ("feed", "diaper", "skin", "sleep"):
            self.assertIn("fetal_hr_bpm", analyze.build_system_prompt(cat), msg=cat)
        # 공통 출력 JSON 형식에도 fetal_hr_bpm이 있다
        self.assertIn('"fetal_hr_bpm": null', analyze.build_system_prompt("feed"))
        self.assertIn("Fetal HR", analyze.build_user_prompt("ultrasound"))

    def test_ultrasound_prompt_reads_exam_date_and_ultrasound_edd(self):
        p = analyze.build_system_prompt("ultrasound")
        for token in ("exam_date", "ultrasound_edd", "촬영 날짜", "예상 출산일", "YYYY-MM-DD",
                      "생년월일", "±", "extracted_text", "EFW"):
            self.assertIn(token, p, msg=token)
        # 측정 항목별 GA가 여러 개면 최종(종합) GA를 고르라고 안내한다
        self.assertIn("종합", p)
        self.assertIn("계산해서 지어내지 않는다", p)
        # 공통 출력 JSON 형식에도 날짜 필드가 있다
        self.assertIn('"exam_date": null', analyze.build_system_prompt("feed"))
        self.assertIn('"ultrasound_edd": null', analyze.build_system_prompt("feed"))
        # 타 카테고리 프롬프트는 날짜 필드를 강제 null로 지시한다
        for cat in ("feed", "diaper", "skin", "sleep"):
            cp = analyze.build_system_prompt(cat)
            self.assertIn("exam_date", cp, msg=cat)
            self.assertIn("ultrasound_edd", cp, msg=cat)
        self.assertIn("촬영 날짜", analyze.build_user_prompt("ultrasound"))
        self.assertIn("예상 출산일", analyze.build_user_prompt("ultrasound"))

    def test_ultrasound_schema_has_date_fields(self):
        props = analyze.build_response_schema("ultrasound")["properties"]
        for key in ("exam_date", "ultrasound_edd"):
            self.assertEqual(props[key], {"type": "STRING", "nullable": True}, msg=key)
        # 날짜 필드는 기존 수치 필드와 별개로 존재한다
        self.assertEqual(props["ga_weeks"], {"type": "INTEGER", "nullable": True})
        for cat in ("feed", "diaper", "skin", "sleep"):
            other = analyze.build_response_schema(cat)["properties"]
            self.assertNotIn("exam_date", other, msg=cat)
            self.assertNotIn("ultrasound_edd", other, msg=cat)

    def test_feed_prompt_forbids_ml_estimation(self):
        p = analyze.build_system_prompt("feed")
        self.assertIn("ml", p)
        self.assertIn("추정", p)
        self.assertIn("수유량", p)

    def test_other_prompts_have_their_own_safety_rules(self):
        self.assertIn("소아과", analyze.build_system_prompt("diaper"))
        self.assertIn("회백색", analyze.build_system_prompt("diaper"))
        self.assertIn("소아과", analyze.build_system_prompt("skin"))
        self.assertIn("판단할 수 없다", analyze.build_system_prompt("sleep"))
        self.assertIn("등을 대고", analyze.build_system_prompt("sleep"))

    def test_invalid_category_prompt_raises_400(self):
        for fn in (analyze.build_system_prompt, analyze.build_user_prompt, analyze.build_response_schema):
            with self.assertRaises(analyze.ApiError) as cm:
                fn("unknown")
            self.assertEqual(cm.exception.status, 400)
            self.assertEqual(cm.exception.code, "invalid_category")

    def test_gemini_request_shape(self):
        b64 = base64.b64encode(TINY_JPEG).decode("ascii")
        req = analyze.build_gemini_request("ultrasound", b64, "image/jpeg", "gemini-2.5-flash")
        self.assertEqual(
            req["url"],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        )
        body = req["body"]
        self.assertIn("GA", body["systemInstruction"]["parts"][0]["text"])
        parts = body["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"], {"mime_type": "image/jpeg", "data": b64})
        gc = body["generationConfig"]
        self.assertEqual(gc["responseMimeType"], "application/json")
        self.assertEqual(gc["responseSchema"]["type"], "OBJECT")
        props = gc["responseSchema"]["properties"]
        for key in ("summary", "bars", "check_points", "suggested_memo", "flags", "confidence",
                    "exam_date", "ga_weeks", "ga_days", "ultrasound_edd",
                    "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
            self.assertIn(key, props)
        self.assertEqual(props["exam_date"], {"type": "STRING", "nullable": True})
        self.assertEqual(props["ultrasound_edd"], {"type": "STRING", "nullable": True})
        self.assertTrue(props["bpd_mm"].get("nullable"))
        self.assertEqual(props["fetal_hr_bpm"], {"type": "INTEGER", "nullable": True})
        self.assertEqual(gc["thinkingConfig"], {"thinkingBudget": 0})
        # 키·비밀은 본문/URL 어디에도 없다
        dumped = json.dumps(req, ensure_ascii=False)
        self.assertNotIn("x-goog-api-key", dumped)
        self.assertNotIn("key=", req["url"])

    def test_non_ultrasound_schema_has_no_measurement_fields(self):
        for cat in ("feed", "diaper", "skin", "sleep"):
            schema = analyze.build_response_schema(cat)
            self.assertNotIn("ga_weeks", schema["properties"], msg=cat)
            self.assertNotIn("fetal_hr_bpm", schema["properties"], msg=cat)
            self.assertIn("flags", schema["properties"], msg=cat)

    def test_model_default_and_env_override(self):
        with clean_env():
            self.assertEqual(analyze.resolve_model(), "gemini-2.5-flash")
        with clean_env(GEMINI_MODEL="gemini-2.5-pro"):
            self.assertEqual(analyze.resolve_model(), "gemini-2.5-pro")
            req = analyze.build_gemini_request("feed", "AAAA", "image/jpeg")
            self.assertIn("/gemini-2.5-pro:generateContent", req["url"])
            self.assertNotIn("thinkingConfig", req["body"]["generationConfig"])
        with clean_env(GEMINI_MODEL="bad model name!"):
            with self.assertRaises(analyze.ApiError) as cm:
                analyze.resolve_model()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.code, "invalid_model")


# ---------------------------------------------------------------------------
# 2. 정규화 · null 처리
# ---------------------------------------------------------------------------


class NormalizeTests(unittest.TestCase):
    def test_ultrasound_full_normalization(self):
        out = analyze.normalize_gemini_result("ultrasound", us_raw())
        self.assertEqual(out["ga_weeks"], 36)
        self.assertEqual(out["ga_days"], 5)
        self.assertIsInstance(out["ga_weeks"], int)
        self.assertEqual(out["bpd_mm"], 91.2)
        self.assertEqual(out["ac_mm"], 301.0)
        self.assertEqual(out["fl_mm"], 68.0)
        self.assertEqual(out["efw_g"], 2850)
        self.assertIsInstance(out["efw_g"], int)
        self.assertEqual(out["fetal_hr_bpm"], 159)
        self.assertIsInstance(out["fetal_hr_bpm"], int)
        self.assertEqual(out["confidence"], "high")
        self.assertEqual(out["bars"], [])
        self.assertEqual(out["suggested_memo"], "초음파: 36주 5일 · EFW 2850g · BPD 91.2mm")
        self.assertEqual(out["extracted_text"], "2026-12-18 10:55:56AM GA 36w5d 2027-01-10 EFW 2850g BPD 91.2mm")
        self.assertEqual(out["exam_date"], "2026-12-18")
        self.assertEqual(out["ultrasound_edd"], "2027-01-10")
        self.assertIn("산부인과", out["check_points"][0])

    def test_ultrasound_nulls_are_never_invented(self):
        raw = us_raw(
            summary="사진에서 초음파 수치를 읽지 못했어요.",
            ga_weeks=None, ga_days=None, bpd_mm=None, ac_mm=None, fl_mm=None, efw_g=None, fetal_hr_bpm=None,
            confidence="low", suggestions=None, extracted_text="",
        )
        raw["suggested_memo"] = "초음파 사진 판독 불가 — 수치 직접 입력 필요"
        out = analyze.normalize_gemini_result("ultrasound", raw)
        for field in ("ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
            self.assertIsNone(out[field], msg=field)
        self.assertEqual(out["confidence"], "low")
        self.assertEqual(out["bars"], [])

    def test_zero_or_empty_strings_do_not_become_numbers(self):
        raw = us_raw(bpd_mm=0, ac_mm="", fl_mm="  ", efw_g=None, ga_weeks=None, ga_days=4, fetal_hr_bpm=0)
        out = analyze.normalize_gemini_result("ultrasound", raw)
        self.assertIsNone(out["bpd_mm"])  # 0은 지어낸 값으로 보고 버림
        self.assertIsNone(out["ac_mm"])
        self.assertIsNone(out["fl_mm"])
        self.assertIsNone(out["efw_g"])
        self.assertIsNone(out["ga_weeks"])
        self.assertIsNone(out["ga_days"])  # 주 없이 일만 남으면 버림
        self.assertIsNone(out["fetal_hr_bpm"])  # 심박수 0도 버림
        labs = [f["label"] for f in out["flags"]]
        self.assertIn("범위를 벗어난 수치를 비워 두었어요", labs)
        # 빈 문자열·공백은 null (flags 없이)
        for empty in ("", "   ", None):
            o = analyze.normalize_gemini_result("ultrasound", us_raw(fetal_hr_bpm=empty))
            self.assertIsNone(o["fetal_hr_bpm"], msg=repr(empty))
            self.assertNotIn("범위를 벗어난 수치를 비워 두었어요", [f["label"] for f in o["flags"]], msg=repr(empty))

    def test_out_of_range_values_are_dropped(self):
        raw = us_raw(ga_weeks=99, ga_days=12, bpd_mm=2000, ac_mm=5, fl_mm=500, efw_g=99999, fetal_hr_bpm=300)
        out = analyze.normalize_gemini_result("ultrasound", raw)
        for field in ("ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
            self.assertIsNone(out[field], msg=field)

    def test_fetal_hr_bpm_normalization_range_and_flags(self):
        ok = analyze.normalize_gemini_result("ultrasound", us_raw(fetal_hr_bpm=159))
        self.assertEqual(ok["fetal_hr_bpm"], 159)
        self.assertIsInstance(ok["fetal_hr_bpm"], int)
        self.assertNotIn("범위를 벗어난 수치를 비워 두었어요", [f["label"] for f in ok["flags"]])
        # 허용 범위 40~250 밖(30·300·음수)과 해석 불가는 null + flags 안내
        for bad in (30, 300, 39, 251, -5, "abc"):
            out = analyze.normalize_gemini_result("ultrasound", us_raw(fetal_hr_bpm=bad))
            self.assertIsNone(out["fetal_hr_bpm"], msg=repr(bad))
            self.assertIn("범위를 벗어난 수치를 비워 두었어요", [f["label"] for f in out["flags"]], msg=repr(bad))
        # 경계값과 문자열 숫자는 정수로 받아들인다
        for raw_val, want in ((40, 40), (250, 250), ("159 bpm", 159), ("159bpm", 159), (159.0, 159)):
            out = analyze.normalize_gemini_result("ultrasound", us_raw(fetal_hr_bpm=raw_val))
            self.assertEqual(out["fetal_hr_bpm"], want, msg=repr(raw_val))
            self.assertIsInstance(out["fetal_hr_bpm"], int, msg=repr(raw_val))

    def test_string_numbers_are_coerced(self):
        raw = us_raw(ga_weeks="36", ga_days="5", bpd_mm="91.2 mm", ac_mm="301", fl_mm="68.0", efw_g="2,850", fetal_hr_bpm="159 bpm")
        out = analyze.normalize_gemini_result("ultrasound", raw)
        self.assertEqual(out["ga_weeks"], 36)
        self.assertEqual(out["bpd_mm"], 91.2)
        self.assertEqual(out["ac_mm"], 301.0)
        self.assertEqual(out["efw_g"], 2850)
        self.assertEqual(out["fetal_hr_bpm"], 159)

    def test_ultrasound_flags_downgrade_alert_and_force_bars_empty(self):
        raw = us_raw(
            flags=[{"level": "alert", "label": "위험", "detail": "x"}],
            bars=[{"key": "a", "label": "A", "share": 1, "level": "info", "color": "#112233"}],
        )
        out = analyze.normalize_gemini_result("ultrasound", raw)
        self.assertEqual(out["bars"], [])
        self.assertEqual(out["flags"][0]["level"], "notice")

    def test_exam_date_and_ultrasound_edd_normalization(self):
        out = analyze.normalize_gemini_result("ultrasound", us_raw())
        self.assertEqual(out["exam_date"], "2026-12-18")
        self.assertEqual(out["ultrasound_edd"], "2027-01-10")
        # 공백은 다듬어 받아들인다
        o = analyze.normalize_gemini_result("ultrasound", us_raw(exam_date=" 2026-12-18 "))
        self.assertEqual(o["exam_date"], "2026-12-18")

    def test_invalid_dates_become_null(self):
        bad_values = (
            "2026-13-01",       # 없는 달
            "2026-02-30",       # 없는 날
            "2026-2-3",         # 자리수 부족
            "18/12/2026",       # 다른 형식
            "2026.12.18",       # 다른 형식
            "2026-12-18 10:55", # 시각이 붙음
            "1998-12-24",       # 환자 생년월일(촬영일이 아님)
            "", "   ", None, 20261218, "abc",
        )
        for bad in bad_values:
            out = analyze.normalize_gemini_result("ultrasound", us_raw(exam_date=bad, ultrasound_edd=bad))
            self.assertIsNone(out["exam_date"], msg=repr(bad))
            self.assertIsNone(out["ultrasound_edd"], msg=repr(bad))
        # 잘못된 날짜 하나만 있어도 다른 필드는 그대로 남는다
        out = analyze.normalize_gemini_result("ultrasound", us_raw(ultrasound_edd="2026-02-30"))
        self.assertEqual(out["exam_date"], "2026-12-18")
        self.assertIsNone(out["ultrasound_edd"])
        self.assertEqual(out["ga_weeks"], 36)

    def test_other_categories_force_dates_null(self):
        raw = us_raw(category="feed")
        for cat in ("feed", "diaper", "skin", "sleep"):
            out = analyze.normalize_gemini_result(cat, raw)
            self.assertIsNone(out["exam_date"], msg=cat)
            self.assertIsNone(out["ultrasound_edd"], msg=cat)
            self.assertIsNone(out["ga_weeks"], msg=cat)

    def test_compute_ga_from_exam_matches_expected_values(self):
        # IMG_2425: 2026-12-18 촬영 · 기준 EDD 2027-01-10 → 23일 남음 → 280 - 23 = 257일 = 36주 5일
        ga = analyze.compute_ga_from_exam("2026-12-18", "2027-01-10")
        self.assertEqual((ga["weeks"], ga["days"], ga["total_days"], ga["label"]), (36, 5, 257, "36주 5일"))
        # 촬영일이 EDD 당일이면 40주 0일
        self.assertEqual(analyze.compute_ga_from_exam("2027-01-10", "2027-01-10")["label"], "40주 0일")
        # 280일 전이면 0주 0일
        self.assertEqual(analyze.compute_ga_from_exam("2026-04-05", "2027-01-10")["label"], "0주 0일")
        # 주/일 경계: 2027-01-03 → 7일 전 → 273일 = 39주 0일
        self.assertEqual(analyze.compute_ga_from_exam("2027-01-03", "2027-01-10")["label"], "39주 0일")
        # 잘못된 입력이나 범위 밖은 None
        for e, b in ((None, "2027-01-10"), ("2026-12-18", None), ("2026-02-30", "2027-01-10"),
                     ("18/12/2026", "2027-01-10"), ("2027-03-10", "2027-01-10"), ("2026-01-01", "2027-01-10")):
            self.assertIsNone(analyze.compute_ga_from_exam(e, b), msg=repr((e, b)))

    def test_other_categories_force_measurements_null(self):
        raw = {
            "summary": "기저귀 가운데가 황금빛이에요.",
            "bars": [{"key": "golden", "label": "황금변", "share": 60, "level": "info", "color": "#D9A441"},
                     {"key": "other", "label": "기저귀·배경", "share": 40, "level": "info", "color": "not-a-color"}],
            "check_points": ["조명에 따라 달라 보일 수 있어요", "이상이 걱정되면 소아과에 상담해 주세요"],
            "suggested_memo": "황금변",
            "flags": [{"level": "info", "label": "황금변으로 보여요", "detail": "흔한 색이에요"}],
            "confidence": "medium",
            "ga_weeks": 30, "ga_days": 1, "bpd_mm": 80, "ac_mm": 250, "fl_mm": 60, "efw_g": 1500, "fetal_hr_bpm": 159,
            "exam_date": "2026-12-18", "ultrasound_edd": "2027-01-14",
            "extracted_text": "should be dropped",
        }
        out = analyze.normalize_gemini_result("diaper", raw)
        for field in ("exam_date", "ultrasound_edd", "ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
            self.assertIsNone(out[field], msg=field)
        self.assertEqual(out["extracted_text"], "")
        # 퍼센트(60, 40)는 0~1로 바뀌어 합이 1
        self.assertAlmostEqual(sum(b["share"] for b in out["bars"]), 1.0, places=3)
        self.assertAlmostEqual(out["bars"][0]["share"], 0.6, places=3)
        self.assertEqual(out["bars"][1]["color"], analyze.BAR_COLORS[1])  # 잘못된 색은 기본 팔레트

    def test_bars_level_and_empty_are_sanitized(self):
        raw = us_raw(category="skin")
        raw["bars"] = [
            {"key": "red", "label": "붉은 부위", "share": 0.2, "level": "weird", "color": "#c9554b"},
            "not a dict",
            {"key": "skin", "label": "피부톤", "share": "0.8", "level": "info", "color": "#EBC3A8"},
        ]
        out = analyze.normalize_gemini_result("skin", raw)
        self.assertEqual(len(out["bars"]), 2)
        self.assertEqual(out["bars"][0]["level"], "info")
        self.assertEqual(out["bars"][0]["color"], "#C9554B")
        self.assertAlmostEqual(sum(b["share"] for b in out["bars"]), 1.0, places=3)
        empty = analyze.normalize_gemini_result("skin", us_raw(category="skin", bars=[]))
        self.assertEqual(empty["bars"], [])

    def test_flags_and_check_points_limits_and_fallbacks(self):
        raw = us_raw(
            flags=["문자열 플래그", {"level": "alert", "label": "A" * 200, "detail": "d" * 400},
                   {"level": "info", "label": ""}, {"label": "넷"}, {"label": "다섯"}, {"label": "여섯"}],
            check_points=["", "  ", "항목 하나", "항목 하나", "항목 둘", "항목 셋", "항목 넷", "항목 다섯", "항목 여섯"],
        )
        out = analyze.normalize_gemini_result("ultrasound", raw)
        self.assertLessEqual(len(out["flags"]), 4)
        self.assertEqual(out["flags"][0]["label"], "문자열 플래그")
        self.assertLessEqual(len(out["flags"][1]["label"]), 60)
        self.assertLessEqual(len(out["flags"][1]["detail"]), 200)
        self.assertEqual(out["flags"][1]["level"], "notice")  # 초음파 alert → notice
        self.assertEqual(out["check_points"][0], "항목 하나")
        self.assertLessEqual(len(out["check_points"]), 5)
        self.assertEqual(out["check_points"].count("항목 하나"), 1)

        no_cp = analyze.normalize_gemini_result("feed", {"summary": "", "check_points": []})
        self.assertEqual(no_cp["check_points"], analyze.DEFAULT_CHECK_POINTS["feed"])
        self.assertEqual(no_cp["summary"], analyze.DEFAULT_SUMMARY["feed"])
        self.assertEqual(no_cp["confidence"], "low")

    def test_confidence_mapping(self):
        self.assertEqual(analyze.normalize_gemini_result("feed", {"confidence": "HIGH"})["confidence"], "high")
        self.assertEqual(analyze.normalize_gemini_result("feed", {"confidence": "보통"})["confidence"], "medium")
        self.assertEqual(analyze.normalize_gemini_result("feed", {"confidence": "낮음"})["confidence"], "low")
        self.assertEqual(analyze.normalize_gemini_result("feed", {"confidence": "???"})["confidence"], "low")

    def test_long_text_is_clipped(self):
        out = analyze.normalize_gemini_result("feed", {"summary": "가" * 1000, "suggested_memo": "나" * 500})
        self.assertLessEqual(len(out["summary"]), 400)
        self.assertLessEqual(len(out["suggested_memo"]), 120)


# ---------------------------------------------------------------------------
# 3. 요청 검증 (Base64 · 크기 · 형식)
# ---------------------------------------------------------------------------


class ValidationTests(unittest.TestCase):
    def test_valid_data_url(self):
        cat, b64, mime = analyze.validate_analyze_payload({"category": "ultrasound", "image": data_url(TINY_JPEG)})
        self.assertEqual(cat, "ultrasound")
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual(base64.b64decode(b64), TINY_JPEG)

    def test_mime_is_sniffed_from_bytes(self):
        # PNG라고 적었지만 실제로는 JPEG 바이트 → 실제 형식으로 보정
        cat, b64, mime = analyze.validate_analyze_payload({"category": "feed", "image": data_url(TINY_JPEG, "image/png")})
        self.assertEqual(mime, "image/jpeg")
        cat, b64, mime = analyze.validate_analyze_payload({"category": "skin", "image": data_url(TINY_PNG, "image/png")})
        self.assertEqual(mime, "image/png")

    def test_raw_base64_with_mime_is_accepted(self):
        b64 = base64.b64encode(TINY_JPEG).decode("ascii")
        cat, out_b64, mime = analyze.validate_analyze_payload({"category": "sleep", "image": b64, "mime": "image/jpg"})
        self.assertEqual((cat, mime), ("sleep", "image/jpeg"))
        self.assertEqual(out_b64, b64)

    def test_invalid_category_rejected(self):
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.validate_analyze_payload({"category": "xray", "image": data_url(TINY_JPEG)})
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "invalid_category"))

    def test_missing_or_empty_image_rejected(self):
        for payload in ({}, {"category": "feed"}, {"category": "feed", "image": ""}, {"category": "feed", "image": "   "}):
            with self.assertRaises(analyze.ApiError) as cm:
                analyze.validate_analyze_payload(payload)
            self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.validate_analyze_payload(["not", "a", "dict"])
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "invalid_request"))

    def test_non_image_data_url_and_bad_mime_rejected(self):
        for payload in (
            {"category": "feed", "image": "data:text/plain;base64,aGVsbG8="},
            {"category": "feed", "image": "data:image/gif;base64,R0lGODlh"},
            {"category": "feed", "image": base64.b64encode(TINY_JPEG).decode("ascii"), "mime": "application/pdf"},
        ):
            with self.assertRaises(analyze.ApiError) as cm:
                analyze.validate_analyze_payload(payload)
            self.assertEqual(cm.exception.status, 400, msg=str(payload))

    def test_bad_base64_and_non_image_bytes_rejected(self):
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.validate_analyze_payload({"category": "feed", "image": "data:image/jpeg;base64,@@@not-base64@@@"})
        self.assertEqual(cm.exception.status, 400)
        hello = "data:image/jpeg;base64," + base64.b64encode(b"hello world this is not an image").decode("ascii")
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.validate_analyze_payload({"category": "feed", "image": hello})
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "invalid_image"))

    def test_oversized_image_rejected_413(self):
        big = TINY_JPEG + b"\x00" * (analyze.MAX_IMAGE_BYTES + 10)
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.validate_analyze_payload({"category": "feed", "image": data_url(big)})
        self.assertEqual((cm.exception.status, cm.exception.code), (413, "image_too_large"))


# ---------------------------------------------------------------------------
# 4. Gemini 호출 (mock)
# ---------------------------------------------------------------------------


class GeminiCallTests(unittest.TestCase):
    def test_call_gemini_success_roundtrip(self):
        fake = FakePost(gemini_ok(json.dumps(us_raw(), ensure_ascii=False)))
        b64 = base64.b64encode(TINY_JPEG).decode("ascii")
        out = analyze.call_gemini("ultrasound", b64, "image/jpeg", "secret-test-key", "gemini-2.5-flash", http_post=fake)
        self.assertEqual(out["ga_weeks"], 36)
        self.assertEqual(out["efw_g"], 2850)
        self.assertEqual(out["fetal_hr_bpm"], 159)
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["headers"]["x-goog-api-key"], "secret-test-key")
        self.assertNotIn("secret-test-key", call["url"])
        self.assertNotIn("key=", call["url"])
        self.assertEqual(call["timeout"], analyze.GEMINI_TIMEOUT)
        self.assertEqual(call["json"]["contents"][0]["parts"][1]["inline_data"]["data"], b64)

    def test_img2425_mock_roundtrip_matches_real_photo_values(self):
        """실제 사용자 초음파 사진 IMG_2425(산본제일병원 2026-12-18)와 같은 값으로 mock 왕복."""
        raw = img2425_raw()
        fake = FakePost(gemini_ok(json.dumps(raw, ensure_ascii=False)))
        out = analyze.call_gemini("ultrasound", "AAAA", "image/jpeg", "secret-img-key", "gemini-2.5-flash", http_post=fake)
        # IMG_2425 확인값: 촬영일 2026-12-18, BPD 94.9, AC 306.6, FL null, EFW 2854, GA 36·1, 예상 출산일 2027-01-14, Fetal HR 159
        self.assertEqual(out["exam_date"], "2026-12-18")
        self.assertEqual(out["ultrasound_edd"], "2027-01-14")
        self.assertEqual(out["ga_weeks"], 36)
        self.assertEqual(out["ga_days"], 1)
        # 촬영일(2026-12-18)과 나은님 기준 EDD(2027-01-10)로 계산한 실제 주수는 36주 5일
        actual = analyze.compute_ga_from_exam(out["exam_date"], "2027-01-10")
        self.assertEqual((actual["weeks"], actual["days"], actual["label"]), (36, 5, "36주 5일"))
        # 사진에 적힌 예상 주수(36주 1일)와 실제 주수(36주 5일)는 서로 다른 값으로 분리되어 있다
        self.assertNotEqual((actual["weeks"], actual["days"]), (out["ga_weeks"], out["ga_days"]))
        self.assertEqual(out["bpd_mm"], 94.9)
        self.assertEqual(out["ac_mm"], 306.6)
        self.assertIsNone(out["fl_mm"])
        self.assertEqual(out["efw_g"], 2854)
        self.assertEqual(out["fetal_hr_bpm"], 159)
        self.assertIsInstance(out["fetal_hr_bpm"], int)
        self.assertEqual(out["bars"], [])
        # 요청 위생: 키는 헤더에만, 스키마·프롬프트에 날짜 필드 포함
        call = fake.calls[0]
        self.assertEqual(call["headers"]["x-goog-api-key"], "secret-img-key")
        self.assertNotIn("secret-img-key", call["url"])
        schema_props = call["json"]["generationConfig"]["responseSchema"]["properties"]
        self.assertEqual(schema_props["fetal_hr_bpm"], {"type": "INTEGER", "nullable": True})
        self.assertEqual(schema_props["exam_date"], {"type": "STRING", "nullable": True})
        self.assertEqual(schema_props["ultrasound_edd"], {"type": "STRING", "nullable": True})
        sys_prompt = call["json"]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("Fetal HR", sys_prompt)
        self.assertIn("exam_date", sys_prompt)
        self.assertIn("ultrasound_edd", sys_prompt)
        self.assertNotIn("secret-img-key", json.dumps(out, ensure_ascii=False))

    def test_img2425_mock_roundtrip_via_analyze_payload_and_route(self):
        fake = FakePost(gemini_ok(json.dumps(img2425_raw(), ensure_ascii=False)))
        out = analyze.analyze_payload(
            {"category": "ultrasound", "image": data_url(TINY_JPEG)},
            api_key="img-key-555", http_post=fake,
        )
        self.assertEqual(
            (out["exam_date"], out["ultrasound_edd"], out["ga_weeks"], out["ga_days"], out["bpd_mm"], out["ac_mm"], out["fl_mm"], out["efw_g"], out["fetal_hr_bpm"]),
            ("2026-12-18", "2027-01-14", 36, 1, 94.9, 306.6, None, 2854, 159),
        )
        self.assertNotIn("img-key-555", json.dumps(out, ensure_ascii=False))

        client = analyze.app.test_client()
        fake2 = FakePost(gemini_ok(json.dumps(img2425_raw(), ensure_ascii=False)))
        with clean_env(GEMINI_API_KEY="img-route-key-555", APP_PASSCODE=TEST_PASSCODE):
            with mock.patch.object(analyze.requests, "post", fake2):
                res = client.post(
                    "/api/analyze",
                    json={"category": "ultrasound", "image": data_url(TINY_JPEG)},
                    headers={"X-App-Token": analyze.create_session_token(TEST_PASSCODE)},
                )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["fetal_hr_bpm"], 159)
        self.assertEqual(data["exam_date"], "2026-12-18")
        self.assertEqual(data["ultrasound_edd"], "2027-01-14")
        self.assertEqual(data["ga_weeks"], 36)
        self.assertEqual(data["ga_days"], 1)
        self.assertEqual(data["bpd_mm"], 94.9)
        self.assertEqual(data["ac_mm"], 306.6)
        self.assertIsNone(data["fl_mm"])
        self.assertEqual(data["efw_g"], 2854)
        self.assertNotIn("img-route-key-555", res.get_data(as_text=True))

    def test_call_gemini_parses_fenced_noisy_json(self):
        text = "판독 결과입니다.\n```json\n" + json.dumps(us_raw(), ensure_ascii=False) + "\n```\n감사합니다."
        fake = FakePost(gemini_ok(text))
        out = analyze.call_gemini("ultrasound", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual(out["bpd_mm"], 91.2)

    def test_call_gemini_timeout_returns_504(self):
        fake = FakePost(requests.Timeout("slow"))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual((cm.exception.status, cm.exception.code), (504, "timeout"))

    def test_call_gemini_connection_error_returns_502(self):
        fake = FakePost(requests.ConnectionError("down"))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual((cm.exception.status, cm.exception.code), (502, "upstream_unreachable"))

    def test_call_gemini_429_rate_limit(self):
        fake = FakePost(FakeResp(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual((cm.exception.status, cm.exception.code), (429, "rate_limited"))

    def test_call_gemini_500_upstream_error(self):
        fake = FakePost(FakeResp(503, {"error": {"status": "UNAVAILABLE", "message": "try later"}}))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(cm.exception.code, "upstream_error")

    def test_call_gemini_invalid_key_maps_to_503(self):
        fake = FakePost(FakeResp(400, {"error": {"status": "INVALID_ARGUMENT", "message": "API key not valid. Please pass a valid API key."}}))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual((cm.exception.status, cm.exception.code), (503, "upstream_auth"))

    def test_call_gemini_bad_json_returns_502(self):
        fake = FakePost(gemini_ok("이건 JSON이 아니에요"))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual((cm.exception.status, cm.exception.code), (502, "bad_ai_response"))

    def test_call_gemini_empty_candidates_returns_502(self):
        fake = FakePost(FakeResp(200, {"candidates": []}))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual(cm.exception.code, "bad_ai_response")

    def test_call_gemini_retries_without_schema_on_400(self):
        first = FakeResp(400, {"error": {"status": "INVALID_ARGUMENT",
                                         "message": "Invalid JSON payload received. Unknown name \"responseSchema\""}})
        fake = FakePost(first, gemini_ok(json.dumps(us_raw(), ensure_ascii=False)))
        out = analyze.call_gemini("ultrasound", "AAAA", "image/jpeg", "k", http_post=fake)
        self.assertEqual(out["ga_weeks"], 36)
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("responseSchema", fake.calls[0]["json"]["generationConfig"])
        self.assertNotIn("responseSchema", fake.calls[1]["json"]["generationConfig"])
        self.assertEqual(fake.calls[1]["json"]["generationConfig"]["responseMimeType"], "application/json")

    def test_call_gemini_without_key_raises_503(self):
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.call_gemini("feed", "AAAA", "image/jpeg", "")
        self.assertEqual((cm.exception.status, cm.exception.code), (503, "key_not_configured"))

    def test_analyze_payload_success_and_no_echo(self):
        fake = FakePost(gemini_ok(json.dumps(us_raw(), ensure_ascii=False)))
        payload = {"category": "ultrasound", "image": data_url(TINY_JPEG)}
        out = analyze.analyze_payload(payload, api_key="secret-key-777", http_post=fake)
        self.assertTrue(out["ok"])
        self.assertEqual(out["category"], "ultrasound")
        self.assertEqual(out["engine"]["is_ai_vision"], True)
        self.assertEqual(out["engine"]["provider"], "google_gemini")
        self.assertEqual(out["engine"]["model"], "gemini-2.5-flash")
        self.assertIn("의료기기", out["disclaimer"])
        dumped = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("secret-key-777", dumped)
        self.assertNotIn(payload["image"].split(",", 1)[1], dumped)  # 사진을 되돌려 보내지 않는다

    def test_analyze_payload_reads_key_only_from_env(self):
        with clean_env():
            with self.assertRaises(analyze.ApiError) as cm:
                analyze.analyze_payload({"category": "feed", "image": data_url(TINY_JPEG)})
            self.assertEqual((cm.exception.status, cm.exception.code), (503, "key_not_configured"))
        fake = FakePost(gemini_ok(json.dumps({"summary": "우윳빛이 보여요.", "confidence": "medium"}, ensure_ascii=False)))
        with clean_env(GEMINI_API_KEY="env-key-123"):
            out = analyze.analyze_payload({"category": "feed", "image": data_url(TINY_JPEG)}, http_post=fake)
            self.assertTrue(out["ok"])
            self.assertEqual(fake.calls[0]["headers"]["x-goog-api-key"], "env-key-123")
            self.assertNotIn("env-key-123", json.dumps(out, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 5. Flask 라우트
# ---------------------------------------------------------------------------


class FlaskRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 가족 비밀번호(APP_PASSCODE) 잠금이 생겨서 라우트 테스트는 인증 토큰을 붙여 호출한다.
        cls.client = AuthedClient(analyze.app.test_client())

    def test_health_without_key(self):
        with clean_env():
            res = self.client.get("/api/health")
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertEqual(
                data,
                {
                    "ok": True,
                    "configured": False,
                    "provider": "google_gemini",
                    "model": "gemini-2.5-flash",
                    "db_configured": False,
                    "db_connected": False,
                    "auth_required": True,
                    "passcode_configured": False,
                },
            )
            self.assertEqual(res.headers.get("Cache-Control"), "no-store")

    def test_health_with_key_never_exposes_key(self):
        with clean_env(GEMINI_API_KEY="super-secret-key-abc"):
            res = self.client.get("/api/health")
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.get_json()["configured"])
            text = res.get_data(as_text=True)
            self.assertNotIn("super-secret-key-abc", text)

    def test_health_on_rewrite_and_alt_paths(self):
        with clean_env():
            for path in ("/health", "/api/analyze", "/analyze"):
                res = self.client.get(path)
                self.assertEqual(res.status_code, 200, msg=path)
                self.assertIn("configured", res.get_json())

    def test_analyze_without_key_returns_503_korean_guide(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            res = self.client.post("/api/analyze", json={"category": "ultrasound", "image": data_url(TINY_JPEG)})
            self.assertEqual(res.status_code, 503)
            data = res.get_json()
            self.assertFalse(data["ok"])
            self.assertEqual(data["code"], "key_not_configured")
            self.assertIn("기록은 직접 입력해 저장할 수 있어요", data["error"])

    def test_analyze_rejects_non_json_body(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            res = self.client.post("/api/analyze", data="not json", content_type="text/plain")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.get_json()["code"], "invalid_json")

    def test_analyze_invalid_category_route(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            res = self.client.post("/api/analyze", json={"category": "nope", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.get_json()["code"], "invalid_category")

    def test_analyze_oversized_image_route(self):
        big = TINY_JPEG + b"\x00" * (analyze.MAX_IMAGE_BYTES + 10)
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(big)})
        self.assertEqual(res.status_code, 413)
        self.assertEqual(res.get_json()["code"], "image_too_large")

    def test_request_entity_too_large_route(self):
        body = b"{" + b" " * (analyze.MAX_BODY_BYTES + 64)
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            res = self.client.post("/api/analyze", data=body, content_type="application/json")
        self.assertEqual(res.status_code, 413)
        self.assertFalse(res.get_json()["ok"])

    def test_analyze_route_roundtrip_with_mock(self):
        fake = FakePost(gemini_ok(json.dumps(us_raw(), ensure_ascii=False)))
        with clean_env(GEMINI_API_KEY="route-test-key-999", APP_PASSCODE=TEST_PASSCODE):
            with mock.patch.object(analyze.requests, "post", fake):
                res = self.client.post("/api/analyze", json={"category": "ultrasound", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["ga_weeks"], 36)
        self.assertEqual(data["ga_days"], 5)
        self.assertEqual(data["bpd_mm"], 91.2)
        self.assertEqual(data["ac_mm"], 301.0)
        self.assertEqual(data["fl_mm"], 68.0)
        self.assertEqual(data["efw_g"], 2850)
        self.assertEqual(data["fetal_hr_bpm"], 159)
        self.assertEqual(data["summary"], us_raw()["summary"])
        self.assertEqual(data["confidence"], "high")
        self.assertIn("check_points", data)
        self.assertIn("suggested_memo", data)
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")
        text = res.get_data(as_text=True)
        self.assertNotIn("route-test-key-999", text)

    def test_analyze_route_mock_timeout_504(self):
        fake = FakePost(requests.Timeout("slow"))
        with clean_env(GEMINI_API_KEY="route-test-key", APP_PASSCODE=TEST_PASSCODE):
            with mock.patch.object(analyze.requests, "post", fake):
                res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 504)
        self.assertEqual(res.get_json()["code"], "timeout")

    def test_analyze_route_mock_429(self):
        fake = FakePost(FakeResp(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "quota"}}))
        with clean_env(GEMINI_API_KEY="route-test-key", APP_PASSCODE=TEST_PASSCODE):
            with mock.patch.object(analyze.requests, "post", fake):
                res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.get_json()["code"], "rate_limited")

    def test_analyze_route_unexpected_exception_returns_500_json(self):
        with clean_env(GEMINI_API_KEY="route-test-key", APP_PASSCODE=TEST_PASSCODE):
            with mock.patch.object(analyze, "analyze_payload", side_effect=RuntimeError("boom")):
                res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 500)
        self.assertEqual(res.get_json()["code"], "server_error")

    def test_unknown_route_404_json(self):
        res = self.client.get("/api/nope")
        self.assertEqual(res.status_code, 404)
        self.assertFalse(res.get_json()["ok"])

    def test_index_serves_public_html_locally(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("밤톨이의 하루", res.get_data(as_text=True))
        res.close()


# ---------------------------------------------------------------------------
# 6. 정적 HTML · 배포 설정
# ---------------------------------------------------------------------------


def balanced(js: str):
    """문자열·주석·정규식·템플릿 리터럴을 건너뛰며 괄호 짝을 검사한다."""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack = []
    i, n = 0, len(js)
    mode = "code"
    prev = ""
    regex_class = False
    regex_starts = "([{:;,=!&|?+-*%^~<>"
    while i < n:
        c = js[i]
        nxt = js[i + 1] if i + 1 < n else ""
        if mode == "code":
            if c == "/" and nxt == "/":
                mode = "line"; i += 2; continue
            if c == "/" and nxt == "*":
                mode = "block"; i += 2; continue
            if c == "'":
                mode = "sq"; i += 1; continue
            if c == '"':
                mode = "dq"; i += 1; continue
            if c == "`":
                mode = "tpl"; i += 1; continue
            if c == "/" and (prev == "" or prev in regex_starts):
                mode = "regex"; regex_class = False; i += 1; continue
            if c in "([{":
                stack.append(c)
            elif c in ")]}":
                if not stack or stack.pop() != pairs[c]:
                    return False, "unmatched %r at %d" % (c, i)
            if not c.isspace():
                prev = c
            i += 1
        elif mode == "line":
            if c == "\n":
                mode = "code"; prev = ""
            i += 1
        elif mode == "block":
            if c == "*" and nxt == "/":
                mode = "code"; i += 2; continue
            i += 1
        elif mode == "regex":
            if c == "\\":
                i += 2; continue
            if c == "[":
                regex_class = True
            elif c == "]":
                regex_class = False
            elif c == "/" and not regex_class:
                mode = "code"; prev = "/"
            i += 1
        elif mode in ("sq", "dq"):
            if c == "\\":
                i += 2; continue
            if (mode == "sq" and c == "'") or (mode == "dq" and c == '"'):
                mode = "code"; prev = '"'
            i += 1
        elif mode == "tpl":
            if c == "\\":
                i += 2; continue
            if c == "`":
                mode = "code"; prev = "`"
            i += 1
    if stack:
        return False, "unclosed %r" % stack[-1]
    return True, "ok"


class StaticBundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_text = HTML_PATH.read_text(encoding="utf-8")
        cls.tree = lxml_html.fromstring(cls.html_text)
        cls.script_text = "\n".join(s.text or "" for s in cls.tree.xpath("//script"))
        cls.style_text = "\n".join(s.text or "" for s in cls.tree.xpath("//style"))
        cls.ids = set(cls.tree.xpath("//*[@id]/@id"))

    # --- 문서 기본 ---
    def test_bundle_files_exist(self):
        for p in (HTML_PATH, API_PATH, VERCEL_PATH, REQ_PATH, ENV_EXAMPLE_PATH, README_PATH, HELPER_PATH):
            self.assertTrue(p.exists(), msg=str(p))
        self.assertLess(HTML_PATH.stat().st_size, 150_000)

    def test_document_head(self):
        self.assertEqual(self.tree.get("lang"), "ko")
        self.assertIsNotNone(self.tree.get("data-wide"))
        title = self.tree.xpath("string(//title)")
        self.assertIn("밤톨이의 하루", title)
        viewport = self.tree.xpath("string(//meta[@name='viewport']/@content)")
        self.assertIn("width=device-width", viewport)
        self.assertIn("viewport-fit=cover", viewport)

    def test_required_controls_and_categories(self):
        file_input = self.tree.xpath("//input[@type='file']")
        self.assertEqual(len(file_input), 1)
        self.assertEqual(file_input[0].get("id"), "photoInput")
        self.assertEqual(file_input[0].get("accept"), "image/*")
        cats = self.tree.xpath("//button[contains(@class,'cat-chip')]/@data-cat")
        self.assertEqual(cats, ["feed", "diaper", "skin", "sleep", "ultrasound"])
        text = " ".join(self.tree.xpath("//button[contains(@class,'cat-chip')]//text()"))
        for word in ("분유/수유", "기저귀/대변", "피부/태열", "수면/자세", "초음파/검진"):
            self.assertIn(word, text)
        for emoji in ("🍼", "👶", "🩹", "😴", "🤰"):
            self.assertIn(emoji, self.html_text)

    def test_every_button_has_type(self):
        missing = self.tree.xpath("//button[not(@type)]")
        self.assertEqual(len(missing), 0)

    # --- 외부 의존·하드코딩 키 없음 ---
    def test_no_external_urls_cdn_or_prompt_links(self):
        for el in self.tree.iter():
            for attr in ("src", "href", "poster", "action"):
                v = el.get(attr)
                if v:
                    self.assertFalse(v.startswith("http://") or v.startswith("https://") or v.startswith("//"),
                                     msg="external %s=%s" % (attr, v))
        self.assertNotRegex(self.html_text, r"<link\b")
        self.assertNotRegex(self.html_text, r"https?://")
        self.assertNotRegex(self.style_text, r"@import")
        self.assertNotRegex(self.style_text, r"url\(\s*['\"]?https?://")
        fonts = set(re.findall(r"font-family\s*:\s*([^;]+);", self.style_text))
        self.assertTrue(fonts)
        for decl in fonts:
            first = decl.split(",")[0].strip().strip("'\"")
            self.assertIn(first, {"Jua", "Pretendard"})

    def test_web_ui_replaces_prompt_handoff(self):
        self.assertNotIn("prompt:", self.html_text)
        self.assertNotIn("haru_handoff", self.html_text)
        self.assertNotIn("하루에게", self.html_text)

    def test_no_hardcoded_api_keys(self):
        key_like = re.compile("AI" + "za[0-9A-Za-z_-]{20,}")
        for path in (HTML_PATH, API_PATH, VERCEL_PATH, ENV_EXAMPLE_PATH, REQ_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(key_like.search(text), msg=str(path))
        api_text = API_PATH.read_text(encoding="utf-8")
        # 코드에서 키를 문자열로 대입하지 않는다
        self.assertNotRegex(api_text, r"GEMINI_API_KEY\s*=\s*['\"][^'\"]+['\"]")
        self.assertNotRegex(self.script_text, r"GEMINI_API_KEY\s*=\s*['\"][^'\"]+['\"]")
        # 프론트엔드에는 키 관련 비밀 값 자체가 없다
        self.assertNotIn("GEMINI_API_KEY", self.script_text)
        env_text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        self.assertIn("GEMINI_API_KEY=", env_text)
        self.assertIn("GEMINI_MODEL=", env_text)
        self.assertRegex(env_text, r"(?m)^GEMINI_API_KEY=\s*$")

    # --- 이미지 압축 · API 연결 ---
    def test_client_compression_1024_jpeg_078(self):
        self.assertIn("MAX_SIDE = 1024", self.script_text)
        self.assertIn("JPEG_QUALITY = 0.78", self.script_text)
        self.assertIn('toDataURL("image/jpeg"', self.script_text)
        self.assertIn("compressForApi", self.script_text)
        self.assertIn("canvas", self.script_text)
        self.assertIn('fetch("api/analyze"', self.script_text)
        self.assertIn("category: category, image: compressed.dataUrl", self.script_text)
        self.assertIn("AbortController", self.script_text)
        self.assertIn("ANALYZE_TIMEOUT_MS", self.script_text)

    def test_ultrasound_fields_exist_and_are_autofilled(self):
        field = self.tree.xpath("//*[@id='ultrasoundField']")
        self.assertEqual(len(field), 1)
        self.assertIsNotNone(field[0].get("hidden"))
        expected = {"gaWeeks": "36", "gaDays": "5", "bpdMm": "91.2", "acMm": "301", "flMm": "68", "efwG": "2850", "fetalHrBpm": "159"}
        for fid, ph in expected.items():
            el = self.tree.xpath("//input[@id='%s']" % fid)
            self.assertEqual(len(el), 1, msg=fid)
            self.assertEqual(el[0].get("type"), "number", msg=fid)
            self.assertIn("예:" if "." in ph or fid in ("acMm", "flMm") else ph[:1], el[0].get("placeholder") or "", msg=fid)
            inside = self.tree.xpath("//*[@id='ultrasoundField']//input[@id='%s']" % fid)
            self.assertEqual(len(inside), 1, msg=fid)
            badge = self.tree.xpath("//*[@id='%sBadge']" % fid)
            self.assertEqual(len(badge), 1, msg=fid + "Badge")
        for token in ("ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm",
                      "autoFillFromAnalysis", "fieldEdited", "aiFilled", "AI가 읽음", "수정함", "updateFieldBadges"):
            self.assertIn(token, self.script_text, msg=token)

    def test_fetal_hr_bpm_input_badge_and_bindings(self):
        # 초음파 작성 카드의 '심박수 (bpm)' 입력칸: id=fetalHrBpm, inputmode=numeric, 40~250
        el = self.tree.xpath("//input[@id='fetalHrBpm']")
        self.assertEqual(len(el), 1)
        inp = el[0]
        self.assertEqual(inp.get("type"), "number")
        self.assertEqual(inp.get("inputmode"), "numeric")
        self.assertEqual(inp.get("min"), "40")
        self.assertEqual(inp.get("max"), "250")
        self.assertEqual(inp.get("step"), "1")
        self.assertEqual(len(self.tree.xpath("//*[@id='ultrasoundField']//input[@id='fetalHrBpm']")), 1)
        self.assertEqual(len(self.tree.xpath("//*[@id='ultrasoundField']//label[@for='fetalHrBpm']")), 1)
        self.assertIn("심박수 (bpm)", " ".join(self.tree.xpath("//label[@for='fetalHrBpm']//text()")))
        badge = self.tree.xpath("//*[@id='fetalHrBpmBadge']")
        self.assertEqual(len(badge), 1)
        self.assertIsNotNone(badge[0].get("hidden"))
        # US_INPUTS 목록에 연결되어 자동 채움·배지·저장·복원 대상에 포함
        for token in (
            '{ key: "fetal_hr_bpm", id: "fetalHrBpm", badge: "fetalHrBpmBadge", name: "심박수" }',
            "fetalHrBpm", "fetalHrBpmBadge", "fetal_hr_bpm", "40~250", "심박수 (bpm)",
            "AI가 읽음", "수정함", "못 읽음",
        ):
            self.assertIn(token, self.script_text, msg=token)
        # 최근 초음파 배지·타임라인 카드가 쓰는 공통 표기(formatUs)와 상세 표시(usDisplayList)에 심박수 포함
        fmt_start = self.script_text.index("function formatUs(r)")
        fmt_end = self.script_text.index("function updateUsPreview", fmt_start)
        fmt_fn = self.script_text[fmt_start:fmt_end]
        self.assertIn("fetal_hr_bpm", fmt_fn)
        self.assertIn("bpm", fmt_fn)
        self.assertIn("formatUs(latestUs)", self.script_text)   # 최근 초음파 배지
        self.assertIn("formatUs(r)", self.script_text)          # 타임라인 카드
        d_start = self.script_text.index("function usDisplayList(r)")
        d_end = self.script_text.index("function formatUsFull", d_start)
        detail_fn = self.script_text[d_start:d_end]
        self.assertIn("fetal_hr_bpm", detail_fn)
        self.assertIn("심박수", detail_fn)
        # JSON 내보내기는 기록 객체 전체(rec.fetal_hr_bpm 포함)를 그대로 내보낸다
        self.assertIn("fetal_hr_bpm: us.fetal_hr_bpm", self.script_text)
        self.assertIn("us.fetal_hr_bpm = checked.fetal_hr_bpm", self.script_text)
        self.assertIn("JSON.stringify(payload, null, 2)", self.script_text)
        # CSV 헤더와 행에 fetal_hr_bpm 포함
        cols_m = re.search(r"var CSV_COLS = \[([^\]]+)\];", self.script_text)
        self.assertIsNotNone(cols_m)
        self.assertIn('"fetal_hr_bpm"', cols_m.group(1))
        self.assertLess(cols_m.group(1).index('"efw_g"'), cols_m.group(1).index('"fetal_hr_bpm"'))
        row_m = re.search(r"r\.feed_ml[^\n]*r\.efw_g[^\n]*", self.script_text)
        self.assertIsNotNone(row_m)
        self.assertIn("r.fetal_hr_bpm", row_m.group(0))
        # 안내 문구에도 심박수 포함
        self.assertIn("EFW·심박수", self.html_text)
        self.assertIn("EFW·심박수", self.script_text)

    def test_exam_date_and_actual_ga_ui_separation(self):
        # 기준 출산예정일(내 EDD): localStorage에 저장하는 입력칸 — 나은님 EDD를 하드코딩하지 않는다
        self.assertNotIn("2027-01-10", self.html_text)
        self.assertIn('LS_EDD_KEY = "bvweb.edd"', self.script_text)
        self.assertIn("localStorage.setItem(LS_EDD_KEY", self.script_text)
        for fid in ("baseEdd", "baseEddInline", "baseEddStatus", "examDate", "examDateBadge",
                    "examGaCalc", "examGaNeed", "usEdd", "usEddBadge", "recTimeHint"):
            self.assertEqual(len(self.tree.xpath("//*[@id='%s']" % fid)), 1, msg=fid)
        for fid in ("baseEdd", "baseEddInline", "examDate", "usEdd"):
            self.assertEqual(self.tree.xpath("//input[@id='%s']/@type" % fid), ["date"], msg=fid)
        # 두 갈래를 화면에서 명확히 분리: ① 촬영일 기준 실제 주수 / ② 초음파 사진에 표시된 예상값
        for phrase in ("촬영 날짜", "기준 출산예정일", "예상 주수 (GA)", "예상 출산일 (EDD)",
                       "촬영일 기준 실제 주수", "초음파 사진에 표시된 예상값", "촬영일 기준 주수"):
            self.assertIn(phrase, self.html_text, msg=phrase)
        for token in ("computeGaFromExam", "280 - diff", "getBaseEdd", "saveBaseEdd", "updateExamGaUI",
                      "exam_date", "ultrasound_edd", "actual_ga_weeks", "actual_ga_days", "exam_ga_label",
                      "base_edd", "recordActualGa", "gaPairText", "isValidYmd"):
            self.assertIn(token, self.script_text, msg=token)
        # 저장 레코드에 촬영일·실제 주수·예상 주수·예상 출산일이 구분되어 들어간다
        for token in ("exam_date: us.exam_date", "actual_ga_weeks: actualGa ? actualGa.weeks : null",
                      "actual_ga_days: actualGa ? actualGa.days : null",
                      "ga_weeks: us.ga_weeks", "ga_days: us.ga_days", "ultrasound_edd: us.ultrasound_edd",
                      "us.exam_date = checked.exam_date", "us.ultrasound_edd = checked.ultrasound_edd"):
            self.assertIn(token, self.script_text, msg=token)
        # CSV 내보내기 열과 행
        cols_m = re.search(r"var CSV_COLS = \[([^\]]+)\];", self.script_text)
        self.assertIsNotNone(cols_m)
        for col in ('"exam_date"', '"actual_ga_weeks"', '"actual_ga_days"', '"exam_ga_label"', '"ultrasound_edd"'):
            self.assertIn(col, cols_m.group(1), msg=col)
        self.assertLess(cols_m.group(1).index('"exam_date"'), cols_m.group(1).index('"ga_weeks"'))
        self.assertLess(cols_m.group(1).index('"ga_days"'), cols_m.group(1).index('"ultrasound_edd"'))
        row_m = re.search(r"r\.feed_ml[^\n]*r\.efw_g[^\n]*", self.script_text)
        self.assertIsNotNone(row_m)
        for tok in ("r.exam_date", "r.actual_ga_weeks", "r.actual_ga_days", "r.exam_ga_label", "r.ultrasound_edd"):
            self.assertIn(tok, row_m.group(0), msg=tok)
        # AI 판독 결과 자동 채움 대상에 날짜 입력칸 포함
        self.assertIn('{ key: "exam_date", id: "examDate", badge: "examDateBadge", name: "촬영 날짜" }', self.script_text)
        self.assertIn('{ key: "ultrasound_edd", id: "usEdd", badge: "usEddBadge", name: "예상 출산일(EDD)" }', self.script_text)
        self.assertIn("US_ALL_INPUTS", self.script_text)

    def test_ultrasound_badge_and_empty_measure_text(self):
        badge = self.tree.xpath("//*[@id='ultrasoundBadge']")
        self.assertEqual(len(badge), 1)
        self.assertIsNotNone(badge[0].get("hidden"))
        self.assertIn("못 읽음", self.script_text)
        self.assertIn("지어내지 않고", self.script_text)

    # --- 안내 배너 · 가짜 판독 금지 ---
    def test_service_banner_and_health_check(self):
        banner = self.tree.xpath("//*[@id='serviceBanner']")
        self.assertEqual(len(banner), 1)
        self.assertIsNotNone(banner[0].get("hidden"))
        self.assertEqual(banner[0].get("role"), "status")
        for token in ('fetch("api/health"', "configured", "renderServiceBanner", "key_not_configured",
                      "분석 서버에 연결하지 못했어요", "AI 판독이 아직 준비되지 않았어요", "지어내지 않"):
            self.assertIn(token, self.script_text, msg=token)
        # 규칙 기반(가짜) 판독 대체물이 없다
        self.assertNotIn("color_rules_v1", self.script_text)
        self.assertNotIn("참고용 색감 체크", self.html_text)

    # --- localStorage · 타임라인 · 내보내기 ---
    def test_local_storage_timeline_and_exports(self):
        self.assertIn("localStorage", self.script_text)
        self.assertIn('LS_PREFIX = "bvweb.rec:"', self.script_text)
        for token in ("sortedRecords", "visibleRecords", "renderTimeline", "compactAnalysis", "thumb"):
            self.assertIn(token, self.script_text, msg=token)
        for bid in ("exportJson", "exportCsv", "clearAll", "clearConfirm", "clearYes", "clearNo", "storageInfo"):
            self.assertEqual(len(self.tree.xpath("//*[@id='%s']" % bid)), 1, msg=bid)
        for token in ("Blob", "application/json", "text/csv", 'download = filename', "buildCsv", "exportJson", "exportCsv", "clearAllRecords"):
            self.assertIn(token, self.script_text, msg=token)
        for token in ("rangeToday", "rangeAll"):
            self.assertIn('$("%s")' % token, self.script_text)

    def test_medical_disclaimer_and_privacy_copy(self):
        for phrase in ("의료기기가 아니", "진단·치료 결정이 아니", "참고용", "소아과", "산부인과",
                       "판독 직후 서버에 저장하지 않아요", "localStorage", "Google Gemini API",
                       "지어내지 않고 비워 둬요"):
            self.assertIn(phrase, self.html_text, msg=phrase)

    # --- JS 무결성 ---
    def test_js_braces_balanced(self):
        ok, msg = balanced(self.script_text)
        self.assertTrue(ok, msg=msg)

    def test_all_dollar_ids_exist_in_html(self):
        refs = set(re.findall(r'\$\("([A-Za-z0-9_]+)"\)', self.script_text))
        self.assertTrue(refs)
        missing = sorted(r for r in refs if r not in self.ids)
        self.assertEqual(missing, [])

    def test_referenced_dynamic_ids_are_created_in_script(self):
        for dyn in ("retryAnalyze", "reanalyzeBtn", "recheckHealth"):
            self.assertIn('id="%s"' % dyn, self.script_text, msg=dyn)

    # --- CSS 대응 ---
    def test_css_responsive_dark_touch(self):
        for token in ("env(safe-area-inset-bottom)", "prefers-color-scheme: dark",
                      "@media (min-width: 860px)", "prefers-reduced-motion", "min-width: 0",
                      "min-height: 44px", ":focus-visible"):
            self.assertIn(token, self.style_text, msg=token)

    # --- 배포 설정 ---
    def test_vercel_config(self):
        cfg = json.loads(VERCEL_PATH.read_text(encoding="utf-8"))
        self.assertIn("functions", cfg)
        self.assertGreaterEqual(cfg["functions"]["api/analyze.py"]["maxDuration"], 16)
        rewrites = cfg.get("rewrites", [])
        self.assertTrue(any(r.get("source") == "/api/health" and r.get("destination") == "/api/analyze" for r in rewrites))
        # 새 엔드포인트(/api/records·/api/settings·/api/auth/*)도 같은 Flask 함수로 들어오도록 /api/(.*) 리라이트
        self.assertTrue(any(r.get("source") == "/api/(.*)" and r.get("destination") == "/api/analyze" for r in rewrites))
        self.assertNotRegex(VERCEL_PATH.read_text(encoding="utf-8"), "AI" + "za[0-9A-Za-z_-]{20,}")

    def test_requirements_and_readme(self):
        req = REQ_PATH.read_text(encoding="utf-8")
        self.assertRegex(req, r"(?im)^Flask")
        self.assertRegex(req, r"(?im)^requests")
        self.assertRegex(req, r"(?im)^psycopg\[binary\]>=3\.[0-9]+,<4\s*$")
        readme = README_PATH.read_text(encoding="utf-8")
        for token in ("Vercel", "GEMINI_API_KEY", "Environment Variables", "Redeploy", "api/health",
                      "python3 api/analyze.py", "test_gemini_web", "test_one_photo.py", "GEMINI_MODEL",
                      "fetal_hr_bpm", "Fetal HR", "심박수",
                      "APP_PASSCODE", "Neon", "/api/auth/login", "/api/records", "/api/settings",
                      "POSTGRES_URL", "DATABASE_URL", "passcode_not_configured"):
            self.assertIn(token, readme, msg=token)
        # .env.example — 변수 이름만, 값은 비어 있음
        env_text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        for key in ("APP_PASSCODE=", "POSTGRES_URL=", "DATABASE_URL="):
            self.assertRegex(env_text, r"(?m)^" + key + r"\s*$", msg=key)
        # README에 실제 비밀번호·연결 문자열 완성본이 없다
        self.assertNotRegex(readme, r"postgres(?:ql)?://[^\s`]*:[^\s`*]+@")

    def test_readme_vercel_quickstart_is_beginner_friendly(self):
        readme = README_PATH.read_text(encoding="utf-8")
        for token in (
            "약 2분", "npx vercel login", "npx vercel --prod",
            "Settings → Environment Variables", "GEMINI_API_KEY", "Redeploy",
            "configured", "fetal_hr_bpm",
        ):
            self.assertIn(token, readme, msg=token)
        # CLI 배포 → 환경변수 등록 → Redeploy 순서가 본문에 이 순서대로 안내된다
        order = [readme.index(t) for t in ("npx vercel --prod", "Settings → Environment Variables", "⋯ → Redeploy")]
        self.assertEqual(order, sorted(order))
        # README 어디에도 실제 키 값이 없다
        self.assertIsNone(re.search("AI" + "za[0-9A-Za-z_-]{20,}", readme))


# ---------------------------------------------------------------------------
# 7. test_one_photo.py 헬퍼
# ---------------------------------------------------------------------------


class HelperScriptTests(unittest.TestCase):
    def _run(self, args, env=None):
        e = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GEMINI_MODEL")}
        if env:
            e.update(env)
        return subprocess.run(
            [sys.executable, str(HELPER_PATH)] + args,
            capture_output=True, text=True, env=e, timeout=60, cwd=str(ROOT),
        )

    def test_helper_source_reads_key_from_env_only(self):
        src = HELPER_PATH.read_text(encoding="utf-8")
        self.assertIn('os.environ.get("GEMINI_API_KEY")', src)
        self.assertNotIn('os.environ["GEMINI_API_KEY"] = ', src)
        self.assertIn("MAX_SIDE = 1024", src)
        self.assertIn("JPEG_QUALITY = 0.78", src)
        self.assertNotRegex(src, "AI" + "za[0-9A-Za-z_-]{20,}")
        # 키를 출력하는 코드가 없다
        self.assertNotRegex(src, r"print\([^)]*key")

    def test_helper_help_mentions_base_edd(self):
        res = self._run(["--help"])
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("--base-edd", res.stdout)
        self.assertIn("촬영일 기준 실제 주수", res.stdout)

    def test_helper_base_edd_calculation_and_summary_output(self):
        helper = _load_module("bvweb_helper_ga", HELPER_PATH)
        res = analyze.normalize_gemini_result("ultrasound", img2425_raw())
        res.update({"category": "ultrasound", "category_label": "초음파/검진",
                    "engine": {"model": "gemini-3.5-flash-lite"}, "disclaimer": "참고용"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            helper.print_summary(res, 1.2, {"bytes": 12345}, base_edd="2027-01-10")
        out = buf.getvalue()
        for token in ("촬영 날짜 (exam_date): 2026-12-18", "예상 주수 (GA): 36주 1일",
                      "예상 출산일 (EDD): 2027-01-14", "36주 5일째 촬영", "기준 출산예정일 2027-01-10",
                      "① 촬영일 기준 실제 주수", "② 초음파 사진에 표시된 예상값"):
            self.assertIn(token, out, msg=token)
        # 계산 로직은 analyze.compute_ga_from_exam 과 같은 값을 낸다
        ga = analyze.compute_ga_from_exam(res["exam_date"], "2027-01-10")
        self.assertEqual((ga["weeks"], ga["days"]), (36, 5))
        # base_edd 없이 부르면 안내만 나오고 그대로 동작한다
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            helper.print_summary(res, 1.2, {"bytes": 1})
        self.assertIn("--base-edd", buf2.getvalue())

    def test_helper_help(self):
        res = self._run(["--help"])
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("GEMINI_API_KEY", res.stdout)
        self.assertIn("ultrasound", res.stdout)

    def test_helper_without_key_exits_2_with_guidance(self):
        res = self._run(["some_photo.jpg", "ultrasound"])
        self.assertEqual(res.returncode, 2)
        self.assertIn("GEMINI_API_KEY", res.stderr)
        self.assertEqual(res.stdout.strip(), "")

    def test_helper_missing_file_and_no_key_leak(self):
        dummy = "dummy-key-value-should-not-print-123"
        res = self._run(["/no/such/photo.jpg", "ultrasound"], env={"GEMINI_API_KEY": dummy})
        self.assertEqual(res.returncode, 2)
        self.assertIn("찾지 못했어요", res.stderr)
        self.assertNotIn(dummy, res.stdout + res.stderr)

    def test_helper_prepare_image_compresses_to_1024_jpeg(self):
        if importlib.util.find_spec("PIL") is None:
            self.skipTest("Pillow 없음")
        helper = _load_module("bvweb_helper", HELPER_PATH)
        from PIL import Image
        img = Image.new("RGB", (2048, 1536), (200, 170, 140))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "big.jpg"
            img.save(p, format="JPEG", quality=95)
            b64, mime, meta = helper.prepare_image(p)
        self.assertEqual(mime, "image/jpeg")
        raw = base64.b64decode(b64)
        self.assertEqual(raw[:3], b"\xff\xd8\xff")
        self.assertEqual(max(meta["sent"]), 1024)
        self.assertEqual(meta["original"], (2048, 1536))
        self.assertTrue(meta["compressed"])


# ---------------------------------------------------------------------------
# 8. 가족 비밀번호 인증 · 세션 토큰
# ---------------------------------------------------------------------------


class AuthAndTokenTests(unittest.TestCase):
    def test_passcode_not_configured_locks_every_data_route(self):
        client = analyze.app.test_client()
        with clean_env():
            calls = (
                ("get", "/api/records", None),
                ("post", "/api/records", {"id": "r_x", "category": "feed", "ts": "2026-12-20T10:00:00+09:00"}),
                ("post", "/api/records/bulk", {"records": []}),
                ("delete", "/api/records?id=r_x", None),
                ("put", "/api/settings", {"base_edd": "2027-01-10"}),
                ("post", "/api/auth/login", {"passcode": "anything"}),
                ("post", "/api/analyze", {"category": "feed", "image": "x"}),
            )
            for method, path, body in calls:
                fn = getattr(client, method)
                res = fn(path, json=body) if body is not None else fn(path)
                self.assertEqual(res.status_code, 503, msg=path)
                data = res.get_json()
                self.assertEqual(data["error"], "passcode_not_configured", msg=path)
                self.assertEqual(data["code"], "passcode_not_configured", msg=path)
                self.assertEqual(data["message"], "Vercel 환경변수에 APP_PASSCODE를 먼저 설정해 주세요.", msg=path)
                self.assertFalse(data["ok"], msg=path)
            # /api/auth/me 와 /api/health 는 잠겨 있어도 상태를 알려 준다
            me = client.get("/api/auth/me").get_json()
            self.assertEqual(me["authenticated"], False)
            self.assertEqual(me["passcode_configured"], False)
            self.assertEqual(me["auth_required"], True)
            self.assertEqual(me["db_configured"], False)
            health = client.get("/api/health").get_json()
            self.assertEqual(health["ok"], True)
            self.assertEqual(health["auth_required"], True)
            self.assertEqual(health["passcode_configured"], False)

    def test_health_reports_db_and_passcode_without_leaking_values(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE, POSTGRES_URL=TEST_DB_URL):
            client = analyze.app.test_client()
            res = client.get("/api/health")
            data = res.get_json()
            self.assertEqual(data["passcode_configured"], True)
            self.assertEqual(data["db_configured"], True)
            self.assertEqual(data["db_connected"], False)  # psycopg 없이(db 미연결)도 200 으로 응답
            self.assertEqual(data["auth_required"], True)
            text = res.get_data(as_text=True)
            self.assertNotIn(TEST_PASSCODE, text)
            self.assertNotIn("not-a-real-secret", text)
            self.assertNotIn("ep-test.neon.tech", text)

    def test_login_success_wrong_and_cookie_flags(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            client = analyze.app.test_client()
            bad = client.post("/api/auth/login", json={"passcode": "wrong-passcode"})
            self.assertEqual(bad.status_code, 401)
            self.assertEqual(bad.get_json()["code"], "invalid_passcode")
            self.assertIn("맞지 않아요", bad.get_json()["error"])
            missing = client.post("/api/auth/login", json={"passcode": "   "})
            self.assertEqual(missing.status_code, 400)
            self.assertEqual(missing.get_json()["code"], "missing_passcode")
            self.assertEqual(client.get("/api/auth/me").get_json()["authenticated"], False)

            ok = client.post("/api/auth/login", json={"passcode": TEST_PASSCODE})
            self.assertEqual(ok.status_code, 200)
            data = ok.get_json()
            self.assertTrue(data["ok"])
            self.assertIsInstance(data["token"], str)
            self.assertGreater(len(data["token"]), 20)
            self.assertEqual(data["expires_in"], analyze.SESSION_TTL_SECONDS)
            cookie = ok.headers.get("Set-Cookie") or ""
            for part in ("bv_session=", "HttpOnly", "Secure", "SameSite=Lax", "Path=/"):
                self.assertIn(part, cookie, msg=part)
            self.assertNotIn(TEST_PASSCODE, json.dumps(data, ensure_ascii=False))
            # 같은 클라이언트(쿠키 자동 전송)로 /api/auth/me → authenticated true
            me = client.get("/api/auth/me").get_json()
            self.assertEqual(me["authenticated"], True)
            self.assertEqual(me["passcode_configured"], True)
            # 헤더 토큰으로도 인증된다
            c2 = analyze.app.test_client()
            self.assertEqual(c2.get("/api/auth/me", headers={"X-App-Token": data["token"]}).get_json()["authenticated"], True)
            self.assertEqual(c2.get("/api/auth/me", headers={"Authorization": "Bearer " + data["token"]}).get_json()["authenticated"], True)
            # 로그아웃 → 쿠키 만료
            out = client.post("/api/auth/logout")
            self.assertEqual(out.status_code, 200)
            self.assertTrue(out.get_json()["ok"])
            clear_cookie = out.headers.get("Set-Cookie") or ""
            self.assertIn("bv_session=;", clear_cookie)
            self.assertIn("Max-Age=0", clear_cookie)
            self.assertEqual(client.get("/api/auth/me").get_json()["authenticated"], False)

    def test_unauthorized_when_passcode_set_but_no_valid_token(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE, POSTGRES_URL=TEST_DB_URL):
            client = analyze.app.test_client()
            for method, path, body in (
                ("get", "/api/records", None),
                ("post", "/api/records", {"id": "r_x", "category": "feed"}),
                ("post", "/api/records/bulk", {"records": []}),
                ("delete", "/api/records?id=r_x", None),
                ("put", "/api/settings", {"base_edd": "2027-01-10"}),
                ("post", "/api/analyze", {"category": "feed", "image": "x"}),
            ):
                fn = getattr(client, method)
                res = fn(path, json=body) if body is not None else fn(path)
                self.assertEqual(res.status_code, 401, msg=path)
                self.assertEqual(res.get_json()["code"], "unauthorized", msg=path)
            # 위조·다른 비밀번호로 만든 토큰은 401
            other = analyze.create_session_token("some-other-passcode")
            res = client.get("/api/records", headers={"X-App-Token": other})
            self.assertEqual(res.status_code, 401)
            res = client.get("/api/records", headers={"Authorization": "Bearer not.a.token"})
            self.assertEqual(res.status_code, 401)

    def test_analyze_requires_auth_when_passcode_configured(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE, GEMINI_API_KEY="gemini-route-test-key"):
            client = analyze.app.test_client()
            res = client.post("/api/analyze", json={"category": "feed", "image": data_url(TINY_JPEG)})
            self.assertEqual(res.status_code, 401)
            self.assertEqual(res.get_json()["code"], "unauthorized")
            fake = FakePost(gemini_ok(json.dumps({"summary": "우윳빛이 보여요.", "confidence": "medium"}, ensure_ascii=False)))
            token = analyze.create_session_token(TEST_PASSCODE)
            with mock.patch.object(analyze.requests, "post", fake):
                ok = client.post(
                    "/api/analyze",
                    json={"category": "feed", "image": data_url(TINY_JPEG)},
                    headers={"X-App-Token": token},
                )
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(ok.get_json()["ok"])

    def test_token_is_hmac_signed_expiring_and_passcode_bound(self):
        tok = analyze.create_session_token("pass-a", now=1000, ttl=100)
        self.assertIn(".", tok)
        payload = analyze.verify_session_token(tok, passcode="pass-a", now=1050)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["exp"], 1100)
        self.assertEqual(payload["iat"], 1000)
        # 만료
        self.assertIsNone(analyze.verify_session_token(tok, passcode="pass-a", now=1100))
        self.assertIsNone(analyze.verify_session_token(tok, passcode="pass-a", now=99999))
        # 다른 비밀번호 → 파생 키가 달라 서명 불일치
        self.assertIsNone(analyze.verify_session_token(tok, passcode="pass-b", now=1050))
        # 서명 변조
        body, _, sig = tok.partition(".")
        flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
        self.assertIsNone(analyze.verify_session_token(body + "." + flipped, passcode="pass-a", now=1050))
        self.assertIsNone(analyze.verify_session_token(body + ".", passcode="pass-a", now=1050))
        self.assertIsNone(analyze.verify_session_token(body, passcode="pass-a", now=1050))
        # 페이로드 변조(만료 연장) → 서명 불일치
        forged = base64.urlsafe_b64encode(json.dumps({"exp": 9999999999, "iat": 1, "v": 1}).encode()).rstrip(b"=").decode()
        self.assertIsNone(analyze.verify_session_token(forged + "." + sig, passcode="pass-a", now=1050))
        for bad in (None, "", "garbage", "a.b.c", 12345, [tok]):
            self.assertIsNone(analyze.verify_session_token(bad, passcode="pass-a", now=1050), msg=repr(bad))
        # APP_PASSCODE가 비어 있으면 토큰 발급 자체가 503
        with clean_env():
            with self.assertRaises(analyze.ApiError) as cm:
                analyze.create_session_token()
            self.assertEqual((cm.exception.status, cm.exception.code), (503, "passcode_not_configured"))

    def test_check_passcode_uses_constant_time_compare(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE):
            self.assertTrue(analyze.check_passcode(TEST_PASSCODE))
            self.assertTrue(analyze.check_passcode("  " + TEST_PASSCODE + "  "))
            for bad in ("", TEST_PASSCODE + "x", TEST_PASSCODE[:-1], None, 123, [TEST_PASSCODE]):
                self.assertFalse(analyze.check_passcode(bad), msg=repr(bad))
        with clean_env():
            self.assertFalse(analyze.check_passcode(""))
            self.assertFalse(analyze.check_passcode(TEST_PASSCODE))
        src = API_PATH.read_text(encoding="utf-8")
        self.assertIn("hmac.compare_digest", src)


# ---------------------------------------------------------------------------
# 9. Neon Postgres 레이어 · 기록/설정 라우트 (가짜 DB로 오프라인 검증)
# ---------------------------------------------------------------------------


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        self.conn.sql_log.append((s, params))
        if s.startswith("CREATE TABLE"):
            self.conn.ddl.append(s)
            self.rowcount = 0
        elif s.startswith("INSERT INTO bv_records"):
            rec_id, category, created_at, payload = params
            if not isinstance(payload, str):
                raise TypeError("payload must be a JSON string")
            rec = json.loads(payload)
            if rec.get("id") != rec_id or rec.get("category") != category:
                raise AssertionError("payload/columns mismatch")
            self.conn.records[rec_id] = {"category": category, "created_at": created_at, "payload": rec}
            self.rowcount = 1
        elif s.startswith("SELECT payload FROM bv_records"):
            rows = sorted(
                self.conn.records.values(),
                key=lambda r: (r["created_at"], r["payload"]["id"]),
                reverse=True,
            )
            self._rows = [(json.dumps(r["payload"], ensure_ascii=False),) for r in rows]
        elif s.startswith("DELETE FROM bv_records"):
            rec_id = params[0]
            self.rowcount = 1 if self.conn.records.pop(rec_id, None) is not None else 0
        elif s.startswith("INSERT INTO bv_settings"):
            key, value = params
            self.conn.settings[key] = value
            self.rowcount = 1
        elif s.startswith("DELETE FROM bv_settings"):
            key = params[0]
            self.rowcount = 1 if self.conn.settings.pop(key, None) is not None else 0
        elif s.startswith("SELECT key, value FROM bv_settings"):
            self._rows = list(self.conn.settings.items())
        elif s == "SELECT 1":
            self._rows = [(1,)]
        else:
            raise AssertionError("unexpected SQL: " + s)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    """psycopg 연결 대역 — 메모리에 bv_records/bv_settings 를 들고 SQL 로그를 남긴다."""

    def __init__(self):
        self.records = {}
        self.settings = {}
        self.ddl = []
        self.sql_log = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def sample_record(rid="r_test_1", category="feed", **over):
    rec = {
        "id": rid,
        "ts": "2026-12-20T10:30:00+09:00",
        "date": "2026-12-20",
        "category": category,
        "feed_ml": 120,
        "exam_date": None,
        "actual_ga_weeks": None,
        "actual_ga_days": None,
        "exam_ga_label": "",
        "base_edd": None,
        "ga_weeks": None,
        "ga_days": None,
        "ultrasound_edd": None,
        "bpd_mm": None,
        "ac_mm": None,
        "fl_mm": None,
        "efw_g": None,
        "fetal_hr_bpm": None,
        "memo": "잘 먹음",
        "analysis": None,
        "has_photo": True,
        "thumb": "data:image/jpeg;base64,AAAA",
    }
    rec.update(over)
    return rec


class DbLayerTests(unittest.TestCase):
    def setUp(self):
        analyze.reset_schema_cache()
        self.conn = FakeConn()

    def tearDown(self):
        analyze.reset_schema_cache()

    def patch_db(self):
        return mock.patch.object(analyze, "_connect_db", return_value=self.conn)

    def test_read_database_url_priority_and_sslmode(self):
        pooled = "postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
        with clean_env(POSTGRES_URL=pooled, DATABASE_URL="postgresql://u:p@other/db"):
            self.assertEqual(analyze.read_database_url(), pooled)  # POSTGRES_URL 우선
            self.assertTrue(analyze.db_configured())
        with clean_env(DATABASE_URL="postgresql://u:p@ep-x.neon.tech/neondb"):
            self.assertEqual(analyze.read_database_url(), "postgresql://u:p@ep-x.neon.tech/neondb?sslmode=require")
        with clean_env(DATABASE_URL="postgresql://u:p@ep-x.neon.tech/neondb?options=endpoint%3Dep-x"):
            self.assertTrue(analyze.read_database_url().endswith("&sslmode=require"))
        with clean_env(POSTGRES_URL_NON_POOLING="postgresql://u:p@ep-x.neon.tech/neondb"):
            self.assertEqual(analyze.read_database_url(), "postgresql://u:p@ep-x.neon.tech/neondb?sslmode=require")
        with clean_env(POSTGRES_URL="postgresql://bv:bvpw@localhost:5432/bv"):
            self.assertEqual(analyze.read_database_url(), "postgresql://bv:bvpw@localhost:5432/bv")  # 로컬은 그대로
        with clean_env():
            self.assertEqual(analyze.read_database_url(), "")
            self.assertFalse(analyze.db_configured())

    def test_connect_without_url_raises_503_db_not_configured(self):
        with clean_env():
            with self.assertRaises(analyze.ApiError) as cm:
                analyze._connect_db()
            self.assertEqual((cm.exception.status, cm.exception.code), (503, "db_not_configured"))

    def test_ensure_sslmode_local_hosts(self):
        for url in ("postgresql://u:p@127.0.0.1:5432/db", "postgresql://u:p@[::1]:5432/db", "postgresql:///db"):
            self.assertEqual(analyze.ensure_sslmode(url), url, msg=url)
        self.assertEqual(analyze.ensure_sslmode(""), "")

    def test_schema_created_once_per_process_and_ping(self):
        with clean_env(POSTGRES_URL=TEST_DB_URL):
            with self.patch_db():
                self.assertTrue(analyze.db_ping())
                self.assertEqual(len(self.conn.ddl), 2)
                self.assertEqual(self.conn.ddl[0], analyze.SCHEMA_STATEMENTS[0])
                self.assertEqual(self.conn.ddl[1], analyze.SCHEMA_STATEMENTS[1])
                self.assertIn("bv_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())", self.conn.ddl[0])
                self.assertIn("bv_records (id TEXT PRIMARY KEY, category TEXT NOT NULL, created_at TEXT NOT NULL, payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())", self.conn.ddl[1])
                # 두 번째 호출은 CREATE TABLE 을 다시 실행하지 않는다
                analyze.db_upsert_record(sample_record())
                self.assertEqual(len(self.conn.ddl), 2)
                self.assertTrue(any(sql == "SELECT 1" for sql, _ in self.conn.sql_log))
                self.assertTrue(self.conn.closed)
        # DB 미설정이면 연결을 시도하지 않고 False
        with clean_env():
            with mock.patch.object(analyze, "_connect_db", side_effect=AssertionError("should not connect")):
                self.assertFalse(analyze.db_ping())
        # 연결 실패해도 예외 없이 False
        with clean_env(POSTGRES_URL=TEST_DB_URL):
            with mock.patch.object(analyze, "_connect_db", side_effect=RuntimeError("down")):
                self.assertFalse(analyze.db_ping())

    def test_upsert_sql_shape_uses_on_conflict_and_jsonb(self):
        with clean_env(POSTGRES_URL=TEST_DB_URL):
            with self.patch_db():
                analyze.db_upsert_record(sample_record())
        sql, params = self.conn.sql_log[-1]
        self.assertIn("INSERT INTO bv_records (id, category, created_at, payload, updated_at)", sql)
        self.assertIn("%s::jsonb", sql)
        self.assertIn("ON CONFLICT (id) DO UPDATE SET", sql)
        self.assertEqual(params[0], "r_test_1")
        self.assertEqual(params[1], "feed")
        self.assertEqual(params[2], "2026-12-20T10:30:00+09:00")
        self.assertEqual(json.loads(params[3])["id"], "r_test_1")

    def test_record_roundtrip_is_lossless(self):
        us = sample_record(
            "r_us_1", "ultrasound", feed_ml=None,
            exam_date="2026-12-18", actual_ga_weeks=36, actual_ga_days=5, exam_ga_label="36주 5일",
            base_edd="2027-01-10", ga_weeks=36, ga_days=1, ultrasound_edd="2027-01-14",
            bpd_mm=94.9, ac_mm=306.6, fl_mm=None, efw_g=2854, fetal_hr_bpm=159,
            analysis={"engine": "gemini_vision_v1", "model": "gemini-3.5-flash-lite", "summary": "36주 1일",
                      "flags": [{"level": "info", "label": "읽었어요", "detail": ""}], "confidence": "high"},
            thumb="data:image/jpeg;base64," + "Q" * 2000,
        )
        with clean_env(POSTGRES_URL=TEST_DB_URL):
            with self.patch_db():
                analyze.db_upsert_record(us)
                got = analyze.db_list_records()
        self.assertEqual(got, [us])

    def test_delete_and_settings_operations(self):
        with clean_env(POSTGRES_URL=TEST_DB_URL):
            with self.patch_db():
                analyze.db_upsert_records([sample_record("r_a"), sample_record("r_b", "diaper", feed_ml=None)])
                self.assertEqual(len(analyze.db_list_records()), 2)
                self.assertTrue(analyze.db_delete_record("r_a"))
                self.assertFalse(analyze.db_delete_record("r_a"))
                self.assertEqual([r["id"] for r in analyze.db_list_records()], ["r_b"])
                self.assertEqual(analyze.db_get_settings(), {})
                analyze.db_set_setting("base_edd", "2027-01-10")
                analyze.db_set_setting("base_edd", "2027-01-11")
                self.assertEqual(analyze.db_get_settings(), {"base_edd": "2027-01-11"})
                analyze.db_delete_setting("base_edd")
                self.assertEqual(analyze.db_get_settings(), {})
        self.assertTrue(any("DELETE FROM bv_settings WHERE key = %s" in s for s, _ in self.conn.sql_log))

    def test_validate_record_payload(self):
        rec = analyze.validate_record_payload(sample_record(" r_pad "))
        self.assertEqual(rec["id"], "r_pad")
        for bad in (
            None, "str", [],
            {"id": "", "category": "feed"},
            {"id": "has space", "category": "feed"},
            {"id": "x" * 200, "category": "feed"},
            {"id": "r_1", "category": "nope"},
            {"id": "r_1", "category": "feed", "ts": 123},
        ):
            with self.assertRaises(analyze.ApiError) as cm:
                analyze.validate_record_payload(bad)
            self.assertEqual(cm.exception.status, 400, msg=repr(bad))
        big = sample_record("r_big", thumb="data:image/jpeg;base64," + "A" * (analyze.MAX_RECORD_JSON_BYTES + 10))
        with self.assertRaises(analyze.ApiError) as cm:
            analyze.validate_record_payload(big)
        self.assertEqual((cm.exception.status, cm.exception.code), (413, "record_too_large"))


class RecordsRouteTests(unittest.TestCase):
    def setUp(self):
        analyze.reset_schema_cache()
        self.conn = FakeConn()
        self.client = analyze.app.test_client()
        self.token = analyze.create_session_token(TEST_PASSCODE)

    def tearDown(self):
        analyze.reset_schema_cache()

    def patch_db(self):
        return mock.patch.object(analyze, "_connect_db", return_value=self.conn)

    def auth(self):
        return {"X-App-Token": self.token}

    def test_records_full_crud_roundtrip(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE, POSTGRES_URL=TEST_DB_URL), self.patch_db():
            empty = self.client.get("/api/records", headers=self.auth())
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(empty.get_json(), {"ok": True, "records": [], "settings": {}})

            rec = sample_record()
            r = self.client.post("/api/records", json=rec, headers=self.auth())
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json()["record"]["id"], "r_test_1")
            # 같은 id로 다시 올리면 교체(upsert) — {record: {...}} 형태도 받는다
            r = self.client.post("/api/records", json={"record": sample_record(memo="다시 적음")}, headers=self.auth())
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(self.conn.records), 1)

            us = sample_record(
                "r_us_1", "ultrasound", feed_ml=None, exam_date="2026-12-18", actual_ga_weeks=36,
                actual_ga_days=5, exam_ga_label="36주 5일", base_edd="2027-01-10", ga_weeks=36, ga_days=1,
                ultrasound_edd="2027-01-14", bpd_mm=94.9, ac_mm=306.6, efw_g=2854, fetal_hr_bpm=159,
                thumb="data:image/jpeg;base64,BBBB",
            )
            self.assertEqual(self.client.post("/api/records", json=us, headers=self.auth()).status_code, 200)

            put = self.client.put("/api/settings", json={"base_edd": "2027-01-10"}, headers=self.auth())
            self.assertEqual(put.status_code, 200)
            self.assertEqual(put.get_json(), {"ok": True, "settings": {"base_edd": "2027-01-10"}})

            got = self.client.get("/api/records", headers=self.auth()).get_json()
            self.assertEqual(len(got["records"]), 2)
            by_id = {x["id"]: x for x in got["records"]}
            self.assertEqual(by_id["r_test_1"]["memo"], "다시 적음")
            self.assertEqual(by_id["r_us_1"]["bpd_mm"], 94.9)
            self.assertEqual(by_id["r_us_1"]["fetal_hr_bpm"], 159)
            self.assertEqual(by_id["r_us_1"]["exam_date"], "2026-12-18")
            self.assertEqual(by_id["r_us_1"]["actual_ga_weeks"], 36)
            self.assertEqual(by_id["r_us_1"]["actual_ga_days"], 5)
            self.assertEqual(by_id["r_us_1"]["ultrasound_edd"], "2027-01-14")
            self.assertEqual(by_id["r_us_1"]["thumb"], "data:image/jpeg;base64,BBBB")
            self.assertEqual(got["settings"], {"base_edd": "2027-01-10"})

            d = self.client.delete("/api/records?id=r_test_1", headers=self.auth())
            self.assertEqual(d.status_code, 200)
            self.assertEqual(d.get_json(), {"ok": True, "deleted": True, "id": "r_test_1"})
            d2 = self.client.delete("/api/records?id=r_test_1", headers=self.auth())
            self.assertEqual(d2.get_json()["deleted"], False)
            missing = self.client.delete("/api/records", headers=self.auth())
            self.assertEqual(missing.status_code, 400)
            self.assertEqual(missing.get_json()["code"], "missing_id")

    def test_bulk_migration_endpoint(self):
        recs = [
            sample_record("r_a"),
            sample_record("r_b", "diaper", feed_ml=None),
            sample_record("r_c", "sleep", feed_ml=None),
        ]
        with clean_env(APP_PASSCODE=TEST_PASSCODE, POSTGRES_URL=TEST_DB_URL), self.patch_db():
            r = self.client.post("/api/records/bulk", json={"records": recs}, headers=self.auth())
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.get_json(), {"ok": True, "upserted": 3, "ids": ["r_a", "r_b", "r_c"]})
            got = self.client.get("/api/records", headers=self.auth()).get_json()
            self.assertEqual(len(got["records"]), 3)
            # 기록이 섞여 잘못되면 400 이고 아무것도 저장되지 않는다
            bad = self.client.post(
                "/api/records/bulk",
                json={"records": [sample_record("r_ok"), {"id": "r_bad", "category": "nope"}]},
                headers=self.auth(),
            )
            self.assertEqual(bad.status_code, 400)
            self.assertNotIn("r_ok", self.conn.records)
            nb = self.client.post("/api/records/bulk", json={"records": "nope"}, headers=self.auth())
            self.assertEqual(nb.status_code, 400)
            empty = self.client.post("/api/records/bulk", json={"records": []}, headers=self.auth())
            self.assertEqual(empty.get_json(), {"ok": True, "upserted": 0, "ids": []})
            # 쿠키 로그인으로도 bulk 인증이 된다
            client2 = analyze.app.test_client()
            self.assertEqual(client2.post("/api/auth/login", json={"passcode": TEST_PASSCODE}).status_code, 200)
            ok = client2.post("/api/records/bulk", json={"records": [sample_record("r_cookie")]})
            self.assertEqual(ok.status_code, 200)
            self.assertIn("r_cookie", self.conn.records)

    def test_settings_validation(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE, POSTGRES_URL=TEST_DB_URL), self.patch_db():
            self.assertEqual(self.client.put("/api/settings", json={"base_edd": "2027-01-10"}).status_code, 401)
            bad = self.client.put("/api/settings", json={"base_edd": "2027-02-30"}, headers=self.auth())
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(bad.get_json()["code"], "invalid_base_edd")
            missing = self.client.put("/api/settings", json={"other": 1}, headers=self.auth())
            self.assertEqual(missing.status_code, 400)
            ok = self.client.put("/api/settings", json={"base_edd": "2027-01-10"}, headers=self.auth())
            self.assertEqual(ok.get_json()["settings"], {"base_edd": "2027-01-10"})
            cleared = self.client.put("/api/settings", json={"base_edd": ""}, headers=self.auth())
            self.assertEqual(cleared.get_json()["settings"], {})
            self.assertNotIn("base_edd", self.conn.settings)

    def test_db_not_configured_returns_503_code(self):
        with clean_env(APP_PASSCODE=TEST_PASSCODE), self.patch_db():
            for method, path, body in (
                ("get", "/api/records", None),
                ("post", "/api/records", sample_record()),
                ("post", "/api/records/bulk", {"records": [sample_record()]}),
                ("delete", "/api/records?id=r_test_1", None),
                ("put", "/api/settings", {"base_edd": "2027-01-10"}),
            ):
                fn = getattr(self.client, method)
                res = fn(path, json=body, headers=self.auth()) if body is not None else fn(path, headers=self.auth())
                self.assertEqual(res.status_code, 503, msg=path)
                self.assertEqual(res.get_json()["code"], "db_not_configured", msg=path)

    def test_errors_do_not_leak_connection_secrets(self):
        secret_url = "postgresql://bvuser:super-secret-pw@ep-x.neon.tech/neondb?sslmode=require"
        with clean_env(APP_PASSCODE=TEST_PASSCODE, POSTGRES_URL=secret_url):
            with mock.patch.object(
                analyze, "_connect_db",
                side_effect=analyze.ApiError(503, "db_unreachable", "데이터베이스에 연결하지 못했어요. 잠시 후 다시 시도해 주세요."),
            ):
                res = self.client.get("/api/records", headers=self.auth())
            self.assertEqual(res.status_code, 503)
            text = res.get_data(as_text=True)
            self.assertNotIn("super-secret-pw", text)
            self.assertNotIn("ep-x.neon.tech", text)
            with mock.patch.object(analyze, "_connect_db", return_value=self.conn):
                with mock.patch.object(analyze, "db_list_records", side_effect=RuntimeError("boom super-secret-pw")):
                    res = self.client.get("/api/records", headers=self.auth())
            self.assertEqual(res.status_code, 500)
            self.assertNotIn("super-secret-pw", res.get_data(as_text=True))


# ---------------------------------------------------------------------------
# 10. 잠금·동기화 UI 정적 검증 (public/index.html)
# ---------------------------------------------------------------------------


class StaticAuthAndCloudUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_text = HTML_PATH.read_text(encoding="utf-8")
        cls.tree = lxml_html.fromstring(cls.html_text)
        cls.script_text = "\n".join(s.text or "" for s in cls.tree.xpath("//script"))
        cls.ids = set(cls.tree.xpath("//*[@id]/@id"))

    def test_auth_screen_elements_exist(self):
        for eid in (
            "authScreen", "authLoading", "lockForm", "setupBox", "offlineBox", "passcodeInput", "lockError",
            "lockSubmit", "openEnvBtn", "envUrlText", "recheckAuth", "retryConnect",
            "syncPill", "lockBtn", "lockBtnFoot", "migrateBanner",
        ):
            self.assertEqual(len(self.tree.xpath("//*[@id='%s']" % eid)), 1, msg=eid)
        self.assertEqual(self.tree.xpath("//input[@id='passcodeInput']/@type"), ["password"])
        self.assertEqual(len(self.tree.xpath("//*[@id='lockForm']//button[@type='submit']")), 1)
        body = self.tree.xpath("//body")[0]
        self.assertIn("bv-locked", body.get("class") or "")
        for phrase in (
            "가족 비밀번호",
            "Vercel에서 가족 비밀번호(APP_PASSCODE)만 설정하면 바로 열려요!",
            "☁️ 클라우드 동기화",
            "가족 클라우드(Neon Postgres)",
        ):
            self.assertIn(phrase, self.html_text, msg=phrase)

    def test_script_auth_and_cloud_tokens(self):
        for token in (
            'fetch("api/auth/me"', 'fetch("api/auth/login"', 'fetch("api/auth/logout"',
            'apiFetch("api/records"', 'apiFetch("api/records/bulk"', 'apiFetch("api/records?id="',
            'apiFetch("api/settings"', 'apiFetch("api/records", { method: "POST", body: rec })',
            'LS_TOKEN_KEY = "bvweb.token"', "X-App-Token", 'credentials: "same-origin"',
            "☁️ 클라우드 동기화 중", "☁️ 클라우드 동기화됨", "이 기기에 남아 있는 기록 ", "개를 DB로 올리기",
            "setAuthMode", "refreshAuthState", "syncFromCloud", "migrateToCloud", "pushRecordToCloud",
            "renderMigrateBanner", "localOnlyRecords", "withAuth", "bv-locked",
        ):
            self.assertIn(token, self.script_text, msg=token)
        self.assertIn("이 기기 잠그기", self.html_text)
        # 비밀번호·연결 문자열을 프론트엔드에 하드코딩하지 않는다
        self.assertNotIn("APP_PASSCODE", self.script_text)
        self.assertNotIn("DATABASE_URL", self.script_text)
        self.assertNotIn("POSTGRES_URL", self.script_text)
        self.assertNotRegex(self.html_text, r"https?://")
        # 기존 이 기기 저장 구조(localStorage 캐시 · EDD · 내보내기)는 그대로 유지
        self.assertIn('LS_PREFIX = "bvweb.rec:"', self.script_text)
        self.assertIn('LS_EDD_KEY = "bvweb.edd"', self.script_text)
        # 인증 요청(analyze)에도 토큰 헤더를 붙인다
        self.assertIn('withAuth({ "Content-Type": "application/json" })', self.script_text)
        # 저장·삭제가 클라우드로 이어진다
        self.assertIn("pushRecordToCloud(rec)", self.script_text)
        self.assertIn('apiFetch("api/records?id="', self.script_text)

    def test_js_braces_balanced_after_auth_ui(self):
        ok, msg = balanced(self.script_text)
        self.assertTrue(ok, msg=msg)

    def test_all_dollar_ids_exist_after_auth_ui(self):
        refs = set(re.findall(r'\$\("([A-Za-z0-9_]+)"\)', self.script_text))
        missing = sorted(r for r in refs if r not in self.ids)
        self.assertEqual(missing, [])
        self.assertIn("migrateBtn", self.script_text)  # 배너 버튼은 innerHTML 로 생성


if __name__ == "__main__":
    unittest.main(verbosity=2)
