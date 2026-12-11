"""표시사항 이미지 버전 관리 + 변경 위치 감지 (프로토타입)

단계
  1) SHA-256      : 완전히 같은 파일 → 중복으로 건너뜀, 저장 키로도 사용
  2) pHash        : 전체적인 유사도 (너무 다르면 '다른 상품 아닌가?' 경고)
  3) 타일 해시     : 이미지를 격자로 나눠 칸별 해시를 캐싱 → 해시가 다른 칸만 후보
  4) 픽셀 확인     : 후보 칸만 실제 픽셀 차이로 확인 → 변경 영역 박스 + 리포트
  5) OCR 비교      : 페이지 OCR 결과를 SHA-256 키로 캐싱, 변경 박스에 걸친 줄을 글자 단위 비교

사용법은 README.md 참고.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import shutil
import sqlite3
import sys
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import ocr_engine

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "store"
INBOX = ROOT / "inbox"
DONE = INBOX / "_done"
REPORTS = ROOT / "reports"
DB_PATH = ROOT / "db.sqlite"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

# ---- 비교 파라미터 (필요하면 조정) ----
MAX_SIDE = 2000        # 비교할 때 긴 변 최대 크기(px)
TILE = 24              # 타일 크기(px, 정규화된 이미지 기준)
PIXEL_THRESH = 40      # 흑백 밝기 차이가 이 값보다 크면 '바뀐 픽셀'
TILE_MIN_PIXELS = 6    # 타일 안에 바뀐 픽셀이 이만큼 있어야 '바뀐 타일'
MERGE_GAP = 1          # 이 타일 수 이내로 붙어 있는 변경은 한 영역으로 묶음
PHASH_WARN = 22        # pHash 거리가 이 이상이면 '전혀 다른 이미지' 경고


# ---------------------------------------------------------------- DB
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS images (
            sha256 TEXT PRIMARY KEY,
            phash  TEXT NOT NULL,
            width  INTEGER NOT NULL,
            height INTEGER NOT NULL,
            ext    TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS versions (
            product     TEXT NOT NULL,
            version     INTEGER NOT NULL,
            sha256      TEXT NOT NULL REFERENCES images(sha256),
            source_name TEXT,
            note        TEXT,
            added_at    TEXT NOT NULL,
            PRIMARY KEY (product, version)
        );
        CREATE TABLE IF NOT EXISTS tile_cache (
            sha256 TEXT NOT NULL,
            norm_w INTEGER NOT NULL,
            norm_h INTEGER NOT NULL,
            tile   INTEGER NOT NULL,
            hashes TEXT NOT NULL,
            PRIMARY KEY (sha256, norm_w, norm_h, tile)
        );
        CREATE TABLE IF NOT EXISTS ocr_cache (
            sha256 TEXT NOT NULL,
            engine TEXT NOT NULL,
            lines  TEXT NOT NULL,
            PRIMARY KEY (sha256, engine)
        );
        """
    )
    return con


# ---------------------------------------------------------------- 해시
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_rgb(path: Path) -> Image.Image:
    im = Image.open(path)
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im)
    return im.convert("RGB")


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n)[:, None]
    i = np.arange(n)[None, :]
    m = np.cos(np.pi * (2 * i + 1) * k / (2 * n))
    m[0] *= 1 / np.sqrt(2)
    return m * np.sqrt(2 / n)


_DCT32 = _dct_matrix(32)


def phash(im: Image.Image) -> str:
    g = np.asarray(im.convert("L").resize((32, 32), Image.LANCZOS), dtype=np.float64)
    d = _DCT32 @ g @ _DCT32.T
    low = d[:8, :8].flatten()[1:]           # DC 성분 제외 63개
    bits = low > np.median(low)
    val = 0
    for b in bits:
        val = (val << 1) | int(b)
    return f"{val:016x}"


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


# ---------------------------------------------------------------- 저장
def store_path(sha: str, ext: str) -> Path:
    return STORE / sha[:2] / f"{sha}{ext}"


def latest_version(con, product: str):
    return con.execute(
        "SELECT v.*, i.phash, i.width, i.height, i.ext FROM versions v "
        "JOIN images i USING(sha256) WHERE product=? ORDER BY version DESC LIMIT 1",
        (product,),
    ).fetchone()


def get_version(con, product: str, version: int):
    return con.execute(
        "SELECT v.*, i.phash, i.width, i.height, i.ext FROM versions v "
        "JOIN images i USING(sha256) WHERE product=? AND version=?",
        (product, version),
    ).fetchone()


# ---------------------------------------------------------------- 비교
def norm_size(w: int, h: int) -> tuple[int, int]:
    s = min(1.0, MAX_SIDE / max(w, h))
    return max(1, round(w * s)), max(1, round(h * s))


def normalized_gray(im: Image.Image, size: tuple[int, int]) -> np.ndarray:
    g = im.convert("L")
    if g.size != size:
        g = g.resize(size, Image.LANCZOS)
    g = g.filter(ImageFilter.GaussianBlur(1))   # JPEG 노이즈 완화
    return np.asarray(g, dtype=np.int16)


def tile_hashes(con, sha: str, gray: np.ndarray) -> list[str]:
    """칸별 해시. (sha, 크기, 타일) 기준으로 DB에 캐싱."""
    h, w = gray.shape
    row = con.execute(
        "SELECT hashes FROM tile_cache WHERE sha256=? AND norm_w=? AND norm_h=? AND tile=?",
        (sha, w, h, TILE),
    ).fetchone()
    if row:
        return json.loads(row["hashes"])
    q = (gray >> 3).astype(np.uint8)            # 미세 노이즈 일부 흡수
    out = []
    for ty in range(0, h, TILE):
        for tx in range(0, w, TILE):
            out.append(hashlib.blake2b(q[ty:ty + TILE, tx:tx + TILE].tobytes(), digest_size=8).hexdigest())
    con.execute(
        "INSERT OR REPLACE INTO tile_cache VALUES (?,?,?,?,?)",
        (sha, w, h, TILE, json.dumps(out)),
    )
    con.commit()
    return out


def find_regions(con, old_row, new_row):
    old_im = load_rgb(store_path(old_row["sha256"], old_row["ext"]))
    new_im = load_rgb(store_path(new_row["sha256"], new_row["ext"]))
    size = norm_size(*old_im.size)
    g_old = normalized_gray(old_im, size)
    g_new = normalized_gray(new_im, size)
    h, w = g_old.shape
    gh, gw = -(-h // TILE), -(-w // TILE)

    th_old = tile_hashes(con, old_row["sha256"], g_old)
    th_new = tile_hashes(con, new_row["sha256"], g_new)
    candidates = [i for i, (a, b) in enumerate(zip(th_old, th_new)) if a != b]

    # 후보 타일만 픽셀 확인
    mask = np.zeros((h, w), dtype=bool)
    changed = np.zeros((gh, gw), dtype=bool)
    for i in candidates:
        ty, tx = divmod(i, gw)
        ys, xs = slice(ty * TILE, (ty + 1) * TILE), slice(tx * TILE, (tx + 1) * TILE)
        m = np.abs(g_old[ys, xs] - g_new[ys, xs]) > PIXEL_THRESH
        if m.sum() >= TILE_MIN_PIXELS:
            changed[ty, tx] = True
            mask[ys, xs] = m

    # 가까운 변경 타일을 하나의 영역으로 묶기 (연결 요소)
    seen = np.zeros_like(changed)
    regions = []
    for sy, sx in zip(*np.nonzero(changed)):
        if seen[sy, sx]:
            continue
        comp, dq = [], deque([(sy, sx)])
        seen[sy, sx] = True
        while dq:
            y, x = dq.popleft()
            comp.append((y, x))
            for dy in range(-1 - MERGE_GAP, 2 + MERGE_GAP):
                for dx in range(-1 - MERGE_GAP, 2 + MERGE_GAP):
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < gh and 0 <= nx < gw and changed[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        dq.append((ny, nx))
        sub = np.zeros_like(mask)
        for y, x in comp:
            ys, xs = slice(y * TILE, (y + 1) * TILE), slice(x * TILE, (x + 1) * TILE)
            sub[ys, xs] = mask[ys, xs]
        yy, xx = np.nonzero(sub)
        regions.append({
            "box": [int(xx.min()), int(yy.min()), int(xx.max()) + 1, int(yy.max()) + 1],
            "changed_pixels": int(sub.sum()),
        })

    # 위→아래, 왼→오 순서로 번호
    regions.sort(key=lambda r: (r["box"][1] // (TILE * 2), r["box"][0]))
    scale = old_im.size[0] / w
    for n, r in enumerate(regions, 1):
        r["id"] = n
        r["box_orig"] = [round(v * scale) for v in r["box"]]
    stats = {
        "tiles_total": gh * gw,
        "tiles_hash_diff": len(candidates),
        "tiles_changed": int(changed.sum()),
        "changed_ratio": float(mask.sum() / mask.size),
        "resized": new_im.size != old_im.size,
        "old_size": list(old_im.size),
        "new_size": list(new_im.size),
    }
    return regions, stats, old_im.resize(size), new_im.resize(size), mask


# ---------------------------------------------------------------- OCR
def ocr_lines(con, row) -> list[dict] | None:
    """페이지 전체 OCR (원본 좌표). (sha256, 엔진) 기준으로 캐싱."""
    eng = ocr_engine.get_engine()
    if eng is None:
        return None
    key = ocr_engine.engines_key()             # 엔진 구성·전처리 방식이 바뀌면 다시 읽음
    hit = con.execute("SELECT lines FROM ocr_cache WHERE sha256=? AND engine=?",
                      (row["sha256"], key)).fetchone()
    if hit:
        return json.loads(hit["lines"])
    lines = ocr_engine.read_page(eng, load_rgb(store_path(row["sha256"], row["ext"])))
    con.execute("INSERT OR REPLACE INTO ocr_cache VALUES (?,?,?)",
                (row["sha256"], key, json.dumps(lines, ensure_ascii=False)))
    con.commit()
    return lines


def _lines_in_box(lines, box, sx, sy, pad):
    """box(정규화 좌표)와 세로로 충분히 겹치는 줄들의 텍스트."""
    bx0, by0, bx1, by1 = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
    hits = []
    for ln in lines:
        x0, y0, x1, y1 = ln["box"]
        x0, x1, y0, y1 = x0 * sx, x1 * sx, y0 * sy, y1 * sy
        ov_y = min(y1, by1) - max(y0, by0)
        if x1 < bx0 or x0 > bx1 or ov_y < 0.4 * max(1, y1 - y0):
            continue
        hits.append((round(y0 / (TILE * 1.5)), x0, ln["text"]))
    hits.sort()
    return " / ".join(t for _, _, t in hits)


def _char_diff_html(a: str, b: str) -> tuple[str, str]:
    e = html.escape
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    ha, hb = [], []
    for op, i0, i1, j0, j1 in sm.get_opcodes():
        if op == "equal":
            ha.append(e(a[i0:i1])); hb.append(e(b[j0:j1]))
        else:
            if i1 > i0: ha.append(f"<del>{e(a[i0:i1])}</del>")
            if j1 > j0: hb.append(f"<ins>{e(b[j0:j1])}</ins>")
    return "".join(ha), "".join(hb)


def _ocr_crop(im: Image.Image, box, scale: int) -> str:
    """페이지 OCR이 놓친 짧은 글자용: 영역만 잘라 확대해서 다시 읽기 (캐싱 안 함)."""
    x0, y0, x1, y1 = box
    w, h = im.size
    c = im.crop((max(0, x0 - TILE * 2), max(0, y0 - TILE // 2), min(w, x1 + TILE * 2), min(h, y1 + TILE // 2)))
    c = c.resize((c.width * scale, c.height * scale), Image.LANCZOS)
    canvas = Image.new("RGB", (c.width + 80, c.height + 80), "white")
    canvas.paste(c, (40, 40))
    lines = ocr_engine.get_engine().recognize(canvas)
    lines.sort(key=lambda l: (l["box"][1] // 60, l["box"][0]))
    return " / ".join(l["text"] for l in lines)


def attach_text_changes(con, old_row, new_row, regions, stats, norm_size_, old_im=None, new_im=None) -> str | None:
    """각 영역에 text_old / text_new 추가. OCR을 못 쓰면 이유를 돌려줌.
    text_status: changed | same | unread (OCR이 글자를 못 찾음)"""
    old_lines = ocr_lines(con, old_row)
    if old_lines is None:
        return ocr_engine.engine_error()
    new_lines = ocr_lines(con, new_row)
    nw, nh = norm_size_
    (ow, oh), (ww, wh) = stats["old_size"], stats["new_size"]
    for r in regions:
        r["text_old"] = _lines_in_box(old_lines, r["box"], nw / ow, nh / oh, TILE // 2)
        r["text_new"] = _lines_in_box(new_lines, r["box"], nw / ww, nh / wh, TILE // 2)
        if not r["text_old"] and not r["text_new"] and old_im is not None:
            for scale in (2, 3, 1):   # 엔진마다 잘 읽는 크기가 달라서 몇 가지 시도 (양쪽 같은 배율)
                r["text_old"] = _ocr_crop(old_im, r["box"], scale)
                r["text_new"] = _ocr_crop(new_im, r["box"], scale)
                if r["text_old"] or r["text_new"]:
                    r["text_source"] = f"crop x{scale}"
                    break
        r["text_changed"] = r["text_old"] != r["text_new"]
        r["text_status"] = ("changed" if r["text_changed"]
                            else "unread" if not r["text_old"] else "same")
    return None


# ---------------------------------------------------------------- 리포트
def _font(size: int):
    for name in ("malgunbd.ttf", "malgun.ttf",                       # Windows
                 "/System/Library/Fonts/AppleSDGothicNeo.ttc",         # macOS
                 "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
                 "arial.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def make_report(product, old_row, new_row, regions, stats, old_im, new_im, mask, phash_dist, ocr_note=None) -> Path:
    out_dir = REPORTS / product / f"v{old_row['version']}_to_v{new_row['version']}"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "crops").mkdir(parents=True)

    w, h = old_im.size
    lw = max(2, w // 400)
    font = _font(max(14, w // 40))

    # 차이 오버레이: 새 이미지를 흐리게 + 바뀐 픽셀 빨강
    faded = Image.blend(new_im, Image.new("RGB", new_im.size, "white"), 0.65)
    arr = np.asarray(faded).copy()
    arr[mask] = [230, 30, 30]
    overlay = Image.fromarray(arr)

    panels = []
    for title, im in (("이전 v%d" % old_row["version"], old_im),
                      ("새 버전 v%d" % new_row["version"], new_im),
                      ("차이", overlay)):
        p = im.copy()
        d = ImageDraw.Draw(p)
        for r in regions:
            x0, y0, x1, y1 = r["box"]
            pad = TILE // 3
            d.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], outline=(230, 30, 30), width=lw)
            d.text((x0 - pad, max(0, y0 - pad - font.size - 2)), str(r["id"]), fill=(230, 30, 30), font=font)
        panels.append((title, p))

    head = font.size + 16
    gap = 20
    sheet = Image.new("RGB", (w * 3 + gap * 2, h + head), "white")
    sd = ImageDraw.Draw(sheet)
    for i, (title, p) in enumerate(panels):
        x = i * (w + gap)
        sheet.paste(p, (x, head))
        sd.text((x, 4), title, fill="black", font=font)
    sheet.save(out_dir / "compare.png")

    for r in regions:
        x0, y0, x1, y1 = r["box"]
        pad = TILE
        box = (max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad))
        old_im.crop(box).save(out_dir / "crops" / f"{r['id']}_old.png")
        new_im.crop(box).save(out_dir / "crops" / f"{r['id']}_new.png")

    summary = {
        "product": product,
        "from": {"version": old_row["version"], "sha256": old_row["sha256"], "source": old_row["source_name"]},
        "to": {"version": new_row["version"], "sha256": new_row["sha256"], "source": new_row["source_name"]},
        "phash_distance": phash_dist,
        "ocr": ocr_note or (ocr_engine.get_engine().name if ocr_engine.get_engine() else None),
        "stats": stats,
        "regions": regions,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    e = html.escape
    def text_cell(r):
        if "text_old" not in r:
            return "<td class=muted>OCR 없음</td>"
        if r.get("text_status") == "unread":
            return "<td class=muted>글자를 읽지 못함<br>(글자가 아니거나 OCR이 놓침 — 이미지로 확인)</td>"
        if not r["text_changed"]:
            return "<td class=muted>글자 변화 없음<br>(그림·선·색 등 글자 외 변경일 수 있음)</td>"
        a, b = _char_diff_html(r["text_old"], r["text_new"])
        return f"<td class=txt><div class=t>이전: {a or '<i>(없음)</i>'}</div><div class=t>새것: {b or '<i>(없음)</i>'}</div></td>"

    rows = "".join(
        f"<tr><td>{r['id']}</td>{text_cell(r)}"
        f"<td class=img><img src='crops/{r['id']}_old.png'></td><td class=img><img src='crops/{r['id']}_new.png'></td>"
        f"<td class=muted>{r['box_orig']}<br>{r['changed_pixels']}px</td></tr>"
        for r in regions
    ) or "<tr><td colspan=5>변경 영역 없음</td></tr>"
    warn = ""
    if ocr_note:
        warn += f"<p class=warn>OCR 비교를 건너뜀: {e(ocr_note)}</p>"
    if phash_dist >= PHASH_WARN:
        warn += f"<p class=warn>⚠ pHash 거리 {phash_dist}: 전체 모양이 크게 다릅니다. 다른 상품 이미지가 아닌지 확인하세요.</p>"
    if stats["resized"]:
        warn += f"<p class=warn>⚠ 크기가 달라서 맞춰 비교했습니다 ({stats['old_size']} → {stats['new_size']}).</p>"
    (out_dir / "report.html").write_text(f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>{e(product)} v{old_row['version']}→v{new_row['version']}</title>
<style>
body{{font-family:'Malgun Gothic','Apple SD Gothic Neo',sans-serif;margin:24px;color:#222}}
table{{border-collapse:collapse;margin:12px 0}} td,th{{border:1px solid #ccc;padding:6px 10px;vertical-align:top}}
th{{background:#f4f4f4;white-space:nowrap}} td img{{width:100%;max-width:420px;min-width:120px;border:1px solid #ddd}}
td.txt{{min-width:240px}} td.img{{width:30%}}
.sheet{{max-width:100%;border:1px solid #ddd}} .warn{{color:#b45309;font-weight:bold}}
.muted{{color:#888;font-size:13px}} .t{{margin:4px 0;font-size:15px}}
del{{background:#fde2e2;color:#b91c1c}} ins{{background:#dcfce7;color:#15803d;text-decoration:none;font-weight:bold}}
</style></head><body>
<h1>{e(product)} — v{old_row['version']} → v{new_row['version']}</h1>
{warn}
<table>
<tr><th>이전</th><td>v{old_row['version']} · {e(old_row['source_name'] or '')} · {old_row['added_at']}</td></tr>
<tr><th>새 버전</th><td>v{new_row['version']} · {e(new_row['source_name'] or '')} · {new_row['added_at']}</td></tr>
<tr><th>변경 영역</th><td>{len(regions)}곳 (변경 픽셀 {stats['changed_ratio']*100:.2f}%)</td></tr>
<tr><th>타일</th><td>전체 {stats['tiles_total']} · 해시 다름 {stats['tiles_hash_diff']} · 실제 변경 {stats['tiles_changed']}</td></tr>
<tr><th>pHash 거리</th><td>{phash_dist} / 64</td></tr>
</table>
<img class="sheet" src="compare.png">
<h2>변경 영역</h2>
<table><tr><th>#</th><th>글자 변경 (OCR)</th><th>이전</th><th>새 버전</th><th>위치 / 변경 픽셀</th></tr>{rows}</table>
<p class=muted>OCR은 참고용입니다. 쉼표·작은 글자는 잘못 읽을 수 있으니 확대 이미지로 확인하세요.</p>
</body></html>""", encoding="utf-8")
    return out_dir / "report.html"


def compare(con, product, old_row, new_row) -> tuple[list, Path]:
    regions, stats, old_im, new_im, mask = find_regions(con, old_row, new_row)
    dist = hamming(old_row["phash"], new_row["phash"])
    ocr_note = None
    if regions:
        try:
            ocr_note = attach_text_changes(con, old_row, new_row, regions, stats, old_im.size, old_im, new_im)
        except Exception as ex:  # OCR 실패해도 위치 비교 결과는 살림
            ocr_note = f"OCR 오류: {ex}"
    report = make_report(product, old_row, new_row, regions, stats, old_im, new_im, mask, dist, ocr_note)
    return regions, report, dist


# ---------------------------------------------------------------- 명령
def add_image_detail(con, path: Path, product: str, note: str | None = None, force: bool = False) -> dict:
    """새 이미지 등록. 결과를 dict 로 돌려줌 (화면/CLI 공용).
    status: duplicate | first | no_change | added"""
    path = Path(path)
    sha = sha256_file(path)
    ext = path.suffix.lower()
    prev = latest_version(con, product)
    res = {"product": product, "file": path.name, "version": None, "regions": [], "report": None, "warning": None}

    if prev and prev["sha256"] == sha:
        res.update(status="duplicate", version=prev["version"],
                   message=f"[{product}] {path.name}: 최신 버전(v{prev['version']})과 완전히 같은 파일 → 건너뜀")
        return res

    known = con.execute("SELECT * FROM images WHERE sha256=?", (sha,)).fetchone()
    if not known:
        im = load_rgb(path)
        dst = store_path(sha, ext)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dst)
        con.execute("INSERT INTO images VALUES (?,?,?,?,?)", (sha, phash(im), im.width, im.height, ext))

    version = (prev["version"] + 1) if prev else 1
    con.execute(
        "INSERT INTO versions VALUES (?,?,?,?,?,?)",
        (product, version, sha, path.name, note, datetime.now().isoformat(timespec="seconds")),
    )
    new_row = get_version(con, product, version)

    if not prev:
        con.commit()
        res.update(status="first", version=1, message=f"[{product}] {path.name}: 첫 버전 v1 등록")
        return res

    regions, report, dist = compare(con, product, prev, new_row)
    if not regions and not force:
        con.execute("DELETE FROM versions WHERE product=? AND version=?", (product, version))
        if not known:  # 이번에 처음 복사한 원본이면 되돌림 (건너뛴 이미지는 저장하지 않음)
            con.execute("DELETE FROM images WHERE sha256=?", (sha,))
            con.execute("DELETE FROM tile_cache WHERE sha256=?", (sha,))
            con.execute("DELETE FROM ocr_cache WHERE sha256=?", (sha,))
            store_path(sha, ext).unlink(missing_ok=True)
        con.commit()
        shutil.rmtree(report.parent, ignore_errors=True)
        res.update(status="no_change", version=prev["version"],
                   message=(f"[{product}] {path.name}: 다시 저장만 된 것으로 보임(눈에 띄는 변경 없음, pHash 거리 {dist}) → 건너뜀"
                            f"  (그래도 등록하려면 --force)"))
        return res
    con.commit()
    msg = f"[{product}] {path.name}: v{version} 등록 · v{prev['version']} 대비 변경 {len(regions)}곳 · 리포트 {report.relative_to(ROOT)}"
    msg += "".join("\n  " + describe_region(r) for r in regions)
    if dist >= PHASH_WARN:
        res["warning"] = f"pHash 거리 {dist}: 전체 모양이 크게 다릅니다. 다른 상품이 아닌지 확인하세요."
        msg += "\n  ⚠ " + res["warning"]
    res.update(status="added", version=version, regions=regions, message=msg,
               report=report.relative_to(REPORTS).as_posix(), from_version=prev["version"])
    return res


def add_image(con, path: Path, product: str, note: str | None = None, force: bool = False) -> str:
    return add_image_detail(con, path, product, note, force)["message"]


def ingest_inbox(con) -> list[dict]:
    """inbox/ 처리. inbox/<상품ID>/파일 이면 폴더명이, inbox/파일 이면 파일명(확장자 제외)이 상품ID."""
    INBOX.mkdir(exist_ok=True)
    files = sorted(
        (p for p in INBOX.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS and DONE not in p.parents),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []
    for p in files:
        product = p.parent.name if p.parent != INBOX else p.stem
        try:
            results.append(add_image_detail(con, p, product))
        except Exception as ex:  # 한 파일 실패해도 계속
            results.append({"status": "error", "product": product, "file": p.name,
                            "message": f"[{product}] {p.name}: 실패 - {ex}"})
            continue
        dst = DONE / stamp / p.relative_to(INBOX)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), dst)
    return results


def describe_region(r) -> str:
    s = f"#{r['id']} 위치 {r['box_orig']}"
    if "text_old" not in r:
        return s
    if r.get("text_status") == "unread":
        return s + "  (글자를 읽지 못함 — 이미지로 확인)"
    if not r["text_changed"]:
        return s + "  (글자 변화 없음)"
    return s + f"  「{r['text_old']}」 → 「{r['text_new']}」"


def cmd_add(a):
    con = db()
    print(add_image(con, Path(a.image), a.product, a.note, a.force))


def cmd_ingest(a):
    results = ingest_inbox(db())
    if not results:
        print("inbox에 처리할 이미지가 없습니다.")
    for r in results:
        print(r["message"])


def cmd_list(a):
    con = db()
    if a.product:
        rows = con.execute("SELECT * FROM versions WHERE product=? ORDER BY version", (a.product,)).fetchall()
        if not rows:
            print("해당 상품이 없습니다.")
        for r in rows:
            print(f"v{r['version']:<3} {r['added_at']}  {r['sha256'][:12]}  {r['source_name'] or ''}  {r['note'] or ''}")
    else:
        rows = con.execute(
            "SELECT product, MAX(version) v, MAX(added_at) t FROM versions GROUP BY product ORDER BY product"
        ).fetchall()
        if not rows:
            print("등록된 상품이 없습니다.")
        for r in rows:
            print(f"{r['product']:<30} 최신 v{r['v']}  ({r['t']})")


def cmd_diff(a):
    con = db()
    last = latest_version(con, a.product)
    if not last:
        sys.exit("해당 상품이 없습니다.")
    to_v = a.to or last["version"]
    from_v = getattr(a, "from") or to_v - 1
    old_row, new_row = get_version(con, a.product, from_v), get_version(con, a.product, to_v)
    if not old_row or not new_row:
        sys.exit(f"버전을 찾을 수 없습니다: v{from_v}, v{to_v}")
    regions, report, dist = compare(con, a.product, old_row, new_row)
    print(f"v{from_v} → v{to_v}: 변경 {len(regions)}곳, pHash 거리 {dist}")
    for r in regions:
        print("  " + describe_region(r))
    print(f"리포트: {report}")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="표시사항 이미지 버전 관리 / 변경 감지")
    sub = ap.add_subparsers(required=True)

    p = sub.add_parser("ingest", help="inbox/ 의 새 이미지를 모두 등록·비교")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("add", help="이미지 하나를 상품의 새 버전으로 등록")
    p.add_argument("image")
    p.add_argument("--product", "-p", required=True, help="상품ID (예: SKU, 바코드)")
    p.add_argument("--note", "-n")
    p.add_argument("--force", action="store_true", help="변경이 없어 보여도 새 버전으로 등록")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("list", help="상품 목록 / 상품의 버전 이력")
    p.add_argument("product", nargs="?")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("diff", help="두 버전 비교 (기본: 최신과 그 직전)")
    p.add_argument("product")
    p.add_argument("--from", type=int)
    p.add_argument("--to", type=int)
    p.set_defaults(func=cmd_diff)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
