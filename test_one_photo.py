#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""실제 초음파/육아 사진 1장으로 Gemini Vision 판독을 바로 확인하는 CLI 헬퍼.

사용법:
  # 키는 환경변수로만 넘깁니다 (파일·인자·셸 기록에 남기지 마세요)
  GEMINI_API_KEY=<키> python3 test_one_photo.py /경로/초음파.jpg ultrasound
  python3 test_one_photo.py /경로/기저귀.jpg diaper --raw
  python3 test_one_photo.py /경로/초음파.jpg ultrasound --save-json /tmp/result.json

- 키는 오직 os.environ["GEMINI_API_KEY"] 에서만 읽고, 어떤 경우에도 화면에 출력하지 않는다.
- 브라우저(public/index.html)와 같은 방식으로 긴 변 1024px · JPEG 품질 0.78로 줄여 보낸다(Pillow가 있을 때).
- 서버(api/analyze.py)의 analyze_payload를 그대로 호출하므로 배포본과 같은 정규화·검증을 거친다.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "api"))

import analyze  # noqa: E402  (api/analyze.py)

MAX_SIDE = 1024
JPEG_QUALITY = 0.78


def prepare_image(path: Path):
    """사진 → (base64, mime, meta). 긴 변 MAX_SIDE 이하 JPEG 품질 JPEG_QUALITY."""
    raw = path.read_bytes()
    if not raw:
        raise ValueError("빈 파일이에요")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        mime = analyze._sniff_mime(raw)
        if mime is None:
            raise ValueError("JPG·PNG·WEBP 사진이 아니에요")
        if len(raw) > analyze.MAX_IMAGE_BYTES:
            raise ValueError("Pillow 없이 보낼 수 있는 크기(2MB)를 넘었어요")
        return (
            base64.b64encode(raw).decode("ascii"),
            mime,
            {"original": None, "sent": None, "bytes": len(raw), "compressed": False},
        )

    img = Image.open(io.BytesIO(raw))
    img.load()
    original = img.size
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=int(round(JPEG_QUALITY * 100)), optimize=True)
    data = buf.getvalue()
    return (
        base64.b64encode(data).decode("ascii"),
        "image/jpeg",
        {"original": original, "sent": img.size, "bytes": len(data), "compressed": True},
    )


def _fmt_ga(r: dict) -> str:
    wk = r.get("ga_weeks")
    if wk is None:
        return ""
    s = "%d주" % wk
    if r.get("ga_days") is not None:
        s += " %d일" % r["ga_days"]
    return s


def _fmt_num(v) -> str:
    if v is None:
        return ""
    f = float(v)
    if f == int(f):
        return "{:,}".format(int(f))
    return "{:,.1f}".format(f)


def print_summary(result: dict, elapsed: float, meta: dict, base_edd: str | None = None) -> None:
    cat = result.get("category", "")
    eng = result.get("engine") or {}
    print("== Gemini Vision 참고 판독 결과 ==")
    print("· 모델: %s · 카테고리: %s (%s) · %.1f초" % (eng.get("model", "-"), result.get("category_label", cat), cat, elapsed))
    if meta.get("sent") and meta.get("original"):
        print("· 보낸 사진: %d×%d · JPEG %dKB (원본 %d×%d)" % (
            meta["sent"][0], meta["sent"][1], max(1, round(meta["bytes"] / 1024)),
            meta["original"][0], meta["original"][1],
        ))
    elif meta.get("bytes"):
        print("· 보낸 사진: %dKB" % max(1, round(meta["bytes"] / 1024)))
    print("· 신뢰도: %s" % result.get("confidence", "low"))
    print("· 요약: %s" % (result.get("summary") or ""))
    print("· 메모 초안: %s" % (result.get("suggested_memo") or ""))
    if cat == "ultrasound":
        items = [
            ("촬영 날짜 (exam_date)", result.get("exam_date") or ""),
            ("BPD", (_fmt_num(result.get("bpd_mm")) + "mm") if result.get("bpd_mm") is not None else ""),
            ("AC", (_fmt_num(result.get("ac_mm")) + "mm") if result.get("ac_mm") is not None else ""),
            ("FL", (_fmt_num(result.get("fl_mm")) + "mm") if result.get("fl_mm") is not None else ""),
            ("EFW", (_fmt_num(result.get("efw_g")) + "g") if result.get("efw_g") is not None else ""),
            ("심박수 (Fetal HR)", (_fmt_num(result.get("fetal_hr_bpm")) + "bpm") if result.get("fetal_hr_bpm") is not None else ""),
        ]
        print("· 읽은 값:")
        for name, val in items:
            print("    - %s: %s" % (name, val if val else "못 읽음(null)"))
        print("· ② 초음파 사진에 표시된 예상값:")
        print("    - 예상 주수 (GA): %s" % (_fmt_ga(result) or "못 읽음(null)"))
        print("    - 예상 출산일 (EDD): %s" % (result.get("ultrasound_edd") or "못 읽음(null)"))
        print("· ① 촬영일 기준 실제 주수:")
        if base_edd:
            ga = analyze.compute_ga_from_exam(result.get("exam_date"), base_edd)
            if ga:
                print("    - %s째 촬영 (촬영일 %s · 기준 출산예정일 %s)" % (ga["label"], result.get("exam_date"), base_edd))
            else:
                print("    - 계산 불가 (촬영 날짜 또는 기준 출산예정일을 확인해 주세요: %s · %s)" % (result.get("exam_date") or "없음", base_edd))
        else:
            print("    - --base-edd YYYY-MM-DD 를 넣으면 계산해요 (예: --base-edd 2027-01-10)")
        if result.get("extracted_text"):
            print("· 화면에서 읽은 원문: %s" % result["extracted_text"])
    bars = result.get("bars") or []
    if bars:
        print("· 비율:")
        for b in bars:
            print("    - %s: %d%%" % (b.get("label", ""), round((b.get("share") or 0) * 100)))
    flags = result.get("flags") or []
    if flags:
        print("· 플래그:")
        for f in flags:
            print("    - [%s] %s%s" % (f.get("level", ""), f.get("label", ""), (" — " + f["detail"]) if f.get("detail") else ""))
    cps = result.get("check_points") or []
    if cps:
        print("· 확인 항목:")
        for i, c in enumerate(cps, 1):
            print("    %d. %s" % (i, c))
    print("· 안내: %s" % (result.get("disclaimer") or ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="사진 1장으로 Gemini Vision 판독(api/analyze.py)을 바로 확인합니다. 키는 환경변수 GEMINI_API_KEY에서만 읽습니다."
    )
    ap.add_argument("image", help="사진 파일 경로 (JPG/PNG/WEBP 등)")
    ap.add_argument("category", nargs="?", default="ultrasound", choices=list(analyze.CATEGORIES),
                    help="판독 카테고리 (기본: ultrasound)")
    ap.add_argument("--model", default=None, help="기본 gemini-2.5-flash (환경변수 GEMINI_MODEL로도 지정)")
    ap.add_argument("--base-edd", default=None, metavar="YYYY-MM-DD",
                    help="기준 출산예정일(예: 2027-01-10). 넣으면 촬영일 기준 실제 주수를 계산해 출력")
    ap.add_argument("--timeout", type=int, default=30, help="요청 제한 시간(초), 기본 30")
    ap.add_argument("--raw", action="store_true", help="요약 대신 정규화된 전체 JSON을 출력")
    ap.add_argument("--save-json", default=None, metavar="PATH", help="결과 JSON을 파일로 저장")
    args = ap.parse_args(argv)

    key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key:
        print("GEMINI_API_KEY 환경변수가 아직 없어요. 키 값은 여기에 적지 말고 터미널에서만 지정해 주세요:", file=sys.stderr)
        print("  GEMINI_API_KEY=<키> python3 test_one_photo.py <사진경로> ultrasound", file=sys.stderr)
        return 2

    path = Path(args.image)
    if not path.is_file():
        print("사진 파일을 찾지 못했어요: %s" % args.image, file=sys.stderr)
        return 2
    try:
        b64, mime, meta = prepare_image(path)
    except Exception as e:  # noqa: BLE001
        print("사진을 읽지 못했어요: %s" % e, file=sys.stderr)
        return 2

    try:
        model = analyze.resolve_model(args.model)
    except analyze.ApiError as err:
        print("[오류 %d · %s] %s" % (err.status, err.code, err.message), file=sys.stderr)
        return 1

    payload = {"category": args.category, "image": "data:%s;base64,%s" % (mime, b64)}
    t0 = time.time()
    try:
        result = analyze.analyze_payload(payload, api_key=key, model=model, timeout=args.timeout)
    except analyze.ApiError as err:
        print("[오류 %d · %s] %s" % (err.status, err.code, err.message), file=sys.stderr)
        return 1
    elapsed = time.time() - t0

    if args.save_json:
        try:
            Path(args.save_json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as e:
            print("결과 JSON을 저장하지 못했어요: %s" % e, file=sys.stderr)

    if args.raw:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_summary(result, elapsed, meta, base_edd=args.base_edd)
        if args.save_json:
            print("· 결과 JSON 저장: %s" % args.save_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
