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


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


analyze = _load_module("bvweb_analyze", API_PATH)


@contextlib.contextmanager
def clean_env(**extra):
    """GEMINI_API_KEY·GEMINI_MODEL을 지운 환경을 만들고 필요하면 덮어쓴다."""
    env = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GEMINI_MODEL")}
    env.update(extra)
    with mock.patch.dict(os.environ, env, clear=True):
        yield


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
        "summary": "GA 36주 5일, EFW 2850g, BPD 91.2mm를 읽었어요.",
        "bars": [],
        "check_points": ["수치는 담당 산부인과 선생님 안내를 기준으로 해 주세요."],
        "suggested_memo": "초음파: 36주 5일 · EFW 2850g · BPD 91.2mm",
        "flags": [{"level": "info", "label": "수치를 읽었어요", "detail": ""}],
        "confidence": "high",
        "ga_weeks": 36,
        "ga_days": 5,
        "bpd_mm": 91.2,
        "ac_mm": 301,
        "fl_mm": 68,
        "efw_g": 2850,
        "fetal_hr_bpm": 159,
        "extracted_text": "GA 36w5d EFW 2850g BPD 91.2mm",
    }
    raw.update(over)
    return raw


def img2425_raw(**over):
    """실제 사용자 초음파 사진 IMG_2425(산본제일병원 2026-12-18)에서 확인된 필드 구조.

    BPD 9.49cm → 94.9mm, AC 30.66cm → 306.6mm, EFW1 2854g, FL 없음 → null,
    Fetal HR 159 bpm(아랫단 도플러 섹션), GA 36주 1일.
    """
    raw = {
        "summary": "GA 36주 1일, EFW 2854g, BPD 94.9mm, AC 306.6mm, Fetal HR 159bpm을 읽었어요. FL은 사진에 없어 비워 두었어요.",
        "bars": [],
        "check_points": ["수치는 담당 산부인과 선생님 안내를 기준으로 해 주세요."],
        "suggested_memo": "초음파: 36주 1일 · EFW 2854g · BPD 94.9mm · AC 306.6mm · FHR 159bpm",
        "flags": [{"level": "info", "label": "일부 수치를 읽었어요", "detail": "FL은 사진에 없어 비워 두었어요."}],
        "confidence": "high",
        "ga_weeks": 36,
        "ga_days": 1,
        "bpd_mm": 94.9,
        "ac_mm": 306.6,
        "fl_mm": None,
        "efw_g": 2854,
        "fetal_hr_bpm": 159,
        "extracted_text": "BPD 9.49cm AC 30.66cm EFW1 2854g Fetal HR 159 bpm",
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
                    "ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
            self.assertIn(key, props)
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
        self.assertEqual(out["extracted_text"], "GA 36w5d EFW 2850g BPD 91.2mm")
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
            "extracted_text": "should be dropped",
        }
        out = analyze.normalize_gemini_result("diaper", raw)
        for field in ("ga_weeks", "ga_days", "bpd_mm", "ac_mm", "fl_mm", "efw_g", "fetal_hr_bpm"):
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
        # IMG_2425 확인값: BPD 94.9, AC 306.6, FL null, EFW 2854, GA 36·1, Fetal HR 159
        self.assertEqual(out["ga_weeks"], 36)
        self.assertEqual(out["ga_days"], 1)
        self.assertEqual(out["bpd_mm"], 94.9)
        self.assertEqual(out["ac_mm"], 306.6)
        self.assertIsNone(out["fl_mm"])
        self.assertEqual(out["efw_g"], 2854)
        self.assertEqual(out["fetal_hr_bpm"], 159)
        self.assertIsInstance(out["fetal_hr_bpm"], int)
        self.assertEqual(out["bars"], [])
        # 요청 위생: 키는 헤더에만, 스키마·프롬프트에 fetal_hr_bpm 포함
        call = fake.calls[0]
        self.assertEqual(call["headers"]["x-goog-api-key"], "secret-img-key")
        self.assertNotIn("secret-img-key", call["url"])
        schema_props = call["json"]["generationConfig"]["responseSchema"]["properties"]
        self.assertEqual(schema_props["fetal_hr_bpm"], {"type": "INTEGER", "nullable": True})
        self.assertIn("Fetal HR", call["json"]["systemInstruction"]["parts"][0]["text"])
        self.assertNotIn("secret-img-key", json.dumps(out, ensure_ascii=False))

    def test_img2425_mock_roundtrip_via_analyze_payload_and_route(self):
        fake = FakePost(gemini_ok(json.dumps(img2425_raw(), ensure_ascii=False)))
        out = analyze.analyze_payload(
            {"category": "ultrasound", "image": data_url(TINY_JPEG)},
            api_key="img-key-555", http_post=fake,
        )
        self.assertEqual(
            (out["ga_weeks"], out["ga_days"], out["bpd_mm"], out["ac_mm"], out["fl_mm"], out["efw_g"], out["fetal_hr_bpm"]),
            (36, 1, 94.9, 306.6, None, 2854, 159),
        )
        self.assertNotIn("img-key-555", json.dumps(out, ensure_ascii=False))

        client = analyze.app.test_client()
        fake2 = FakePost(gemini_ok(json.dumps(img2425_raw(), ensure_ascii=False)))
        with clean_env(GEMINI_API_KEY="img-route-key-555"):
            with mock.patch.object(analyze.requests, "post", fake2):
                res = client.post("/api/analyze", json={"category": "ultrasound", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["fetal_hr_bpm"], 159)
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
        cls.client = analyze.app.test_client()

    def test_health_without_key(self):
        with clean_env():
            res = self.client.get("/api/health")
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertEqual(data, {"ok": True, "configured": False, "provider": "google_gemini", "model": "gemini-2.5-flash"})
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
        with clean_env():
            res = self.client.post("/api/analyze", json={"category": "ultrasound", "image": data_url(TINY_JPEG)})
            self.assertEqual(res.status_code, 503)
            data = res.get_json()
            self.assertFalse(data["ok"])
            self.assertEqual(data["code"], "key_not_configured")
            self.assertIn("기록은 직접 입력해 저장할 수 있어요", data["error"])

    def test_analyze_rejects_non_json_body(self):
        res = self.client.post("/api/analyze", data="not json", content_type="text/plain")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.get_json()["code"], "invalid_json")

    def test_analyze_invalid_category_route(self):
        res = self.client.post("/api/analyze", json={"category": "nope", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.get_json()["code"], "invalid_category")

    def test_analyze_oversized_image_route(self):
        big = TINY_JPEG + b"\x00" * (analyze.MAX_IMAGE_BYTES + 10)
        res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(big)})
        self.assertEqual(res.status_code, 413)
        self.assertEqual(res.get_json()["code"], "image_too_large")

    def test_request_entity_too_large_route(self):
        body = b"{" + b" " * (analyze.MAX_BODY_BYTES + 64)
        res = self.client.post("/api/analyze", data=body, content_type="application/json")
        self.assertEqual(res.status_code, 413)
        self.assertFalse(res.get_json()["ok"])

    def test_analyze_route_roundtrip_with_mock(self):
        fake = FakePost(gemini_ok(json.dumps(us_raw(), ensure_ascii=False)))
        with clean_env(GEMINI_API_KEY="route-test-key-999"):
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
        with clean_env(GEMINI_API_KEY="route-test-key"):
            with mock.patch.object(analyze.requests, "post", fake):
                res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 504)
        self.assertEqual(res.get_json()["code"], "timeout")

    def test_analyze_route_mock_429(self):
        fake = FakePost(FakeResp(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "quota"}}))
        with clean_env(GEMINI_API_KEY="route-test-key"):
            with mock.patch.object(analyze.requests, "post", fake):
                res = self.client.post("/api/analyze", json={"category": "feed", "image": data_url(TINY_JPEG)})
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.get_json()["code"], "rate_limited")

    def test_analyze_route_unexpected_exception_returns_500_json(self):
        with clean_env(GEMINI_API_KEY="route-test-key"):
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
        self.assertLess(HTML_PATH.stat().st_size, 125_000)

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
        self.assertNotRegex(VERCEL_PATH.read_text(encoding="utf-8"), "AI" + "za[0-9A-Za-z_-]{20,}")

    def test_requirements_and_readme(self):
        req = REQ_PATH.read_text(encoding="utf-8")
        self.assertRegex(req, r"(?im)^Flask")
        self.assertRegex(req, r"(?im)^requests")
        readme = README_PATH.read_text(encoding="utf-8")
        for token in ("Vercel", "GEMINI_API_KEY", "Environment Variables", "Redeploy", "api/health",
                      "python3 api/analyze.py", "test_gemini_web", "test_one_photo.py", "GEMINI_MODEL",
                      "fetal_hr_bpm", "Fetal HR", "심박수"):
            self.assertIn(token, readme, msg=token)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
