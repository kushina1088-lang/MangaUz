import os
import io
import gc
import json
import time
import shutil
import asyncio
import logging
import tempfile
import threading
import urllib.request
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import HTTPServer, BaseHTTPRequestHandler

import cv2
import numpy as np
import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

MAX_PAGES = 50
PARALLEL_WORKERS = 3


# ===================== 1. TOKEN VA MUHIT =====================
def load_env() -> None:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

BOT_TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

if not BOT_TOKEN or not GEMINI_API_KEY:
    raise RuntimeError("BOT_TOKEN yoki GEMINI_API_KEY o'rnatilmagan!")


# ===================== 2. RENDER + UPTIMEROBOT WEB SERVER =====================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"MangaUz OCRTranslate Turbo Bot is Live!")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def run_web():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


# ===================== 3. KOMIKS SHRIFT =====================
FONT_DIR = Path("/tmp/mangauz_fonts")
COMIC_FONT_PATH = FONT_DIR / "ComicNeue-Bold.ttf"
COMIC_FONT_URL = (
    "https://github.com/google/fonts/raw/main/ofl/comicneue/ComicNeue-Bold.ttf"
)
FALLBACK_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def ensure_comic_font() -> bool:
    try:
        FONT_DIR.mkdir(parents=True, exist_ok=True)
        if not COMIC_FONT_PATH.exists() or COMIC_FONT_PATH.stat().st_size < 10_000:
            urllib.request.urlretrieve(COMIC_FONT_URL, COMIC_FONT_PATH)
        return COMIC_FONT_PATH.exists() and COMIC_FONT_PATH.stat().st_size > 10_000
    except Exception as e:
        logger.warning(f"Komiks shrift yuklanmadi: {e}")
        return False


HAS_COMIC_FONT = ensure_comic_font()


def get_font(size: int) -> ImageFont.FreeTypeFont:
    sz = max(11, size)
    if HAS_COMIC_FONT:
        try:
            return ImageFont.truetype(str(COMIC_FONT_PATH), size=sz)
        except Exception:
            pass
    for path in FALLBACK_FONTS:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=sz)
    return ImageFont.load_default()


# ===================== 4. GEMINI AI ENGINE =====================
MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
]
client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(timeout=30_000),
)


class SpeechBubble(BaseModel):
    ymin: int = Field(description="Pufakcha/ramkaning yuqori ichki chegarasi (0..1000)")
    xmin: int = Field(description="Pufakcha/ramkaning chap ichki chegarasi (0..1000)")
    ymax: int = Field(description="Pufakcha/ramkaning pastki ichki chegarasi (0..1000)")
    xmax: int = Field(description="Pufakcha/ramkaning o'ng ichki chegarasi (0..1000)")
    tymin: int = Field(description="Eski matn harflarining o'zi egallagan eng yuqori nuqta (0..1000)")
    txmin: int = Field(description="Eski matn harflarining o'zi egallagan eng chap nuqta (0..1000)")
    tymax: int = Field(description="Eski matn harflarining o'zi egallagan eng pastki nuqta (0..1000)")
    txmax: int = Field(description="Eski matn harflarining o'zi egallagan eng o'ng nuqta (0..1000)")
    uz: str = Field(description="O'zbek tilidagi (lotin alifbosi, KATTA HARFLARDA) tabiiy tarjima")


def _merge_overlapping_bubbles(bubbles: list[dict]) -> list[dict]:
    if len(bubbles) <= 1:
        return bubbles
    merged = []
    used = [False] * len(bubbles)
    for i, b1 in enumerate(bubbles):
        if used[i]:
            continue
        cur = dict(b1)
        used[i] = True
        changed = True
        while changed:
            changed = False
            for j, b2 in enumerate(bubbles):
                if used[j]:
                    continue
                ox1 = max(cur["xmin"], b2["xmin"])
                oy1 = max(cur["ymin"], b2["ymin"])
                ox2 = min(cur["xmax"], b2["xmax"])
                oy2 = min(cur["ymax"], b2["ymax"])
                if ox2 > ox1 and oy2 > oy1:
                    inter = (ox2 - ox1) * (oy2 - oy1)
                    a1 = max(1, (cur["xmax"] - cur["xmin"]) * (cur["ymax"] - cur["ymin"]))
                    a2 = max(1, (b2["xmax"] - b2["xmin"]) * (b2["ymax"] - b2["ymin"]))
                    if inter / min(a1, a2) > 0.35:
                        cur["ymin"] = min(cur["ymin"], b2["ymin"])
                        cur["xmin"] = min(cur["xmin"], b2["xmin"])
                        cur["ymax"] = max(cur["ymax"], b2["ymax"])
                        cur["xmax"] = max(cur["xmax"], b2["xmax"])
                        cur["tymin"] = min(cur["tymin"], b2["tymin"])
                        cur["txmin"] = min(cur["txmin"], b2["txmin"])
                        cur["tymax"] = max(cur["tymax"], b2["tymax"])
                        cur["txmax"] = max(cur["txmax"], b2["txmax"])
                        if b2["uz"] not in cur["uz"]:
                            cur["uz"] = f"{cur['uz']} {b2['uz']}".strip()
                        used[j] = True
                        changed = True
        merged.append(cur)
    return merged


SYSTEM_PROMPT = (
    "Sen professional manga/manhwa/manhua tarjimonisan. Sahifadagi HAR BIR matn blokini tahlil qil.\n"
    "VAZIFA:\n"
    "1. Sahifadagi BARCHA tarjima qilinishi kerak bo'lgan yozuvlarni top: suhbat pufakchalari, fikr bulutlari, "
    "hikoyachi ramkalari, tizim oynalari, sarlavha va kredit yozuvlari (ruscha, inglizcha, yaponcha, koreyscha, xitoycha).\n"
    "2. Kiyimdagi printlarga va fonga chizilgan sof yaponcha/koreyscha tovush effektlariga tegma. "
    "Lekin ruscha/inglizcha qichqiriqlar ('ВУУХ', 'БУУМ!', 'BOOM!') bo'lsa ularni tarjima qil.\n"
    "3. Har bir pufakcha uchun 2 xil koordinata ber (0..1000):\n"
    "   - (ymin, xmin, ymax, xmax): butun pufakcha/ramkaning ichki chegarasi;\n"
    "   - (tymin, txmin, tymax, txmax): o'sha pufakcha ichidagi ESKI HARFLAR egallab turgan aniq hudud.\n"
    "4. Bitta pufakcha ichidagi barcha qatorlarni BITTA ob'ekt qilib ber.\n"
    "5. 'uz' maydoniga o'zbek tilidagi jonli, adabiy va bexato tarjimani KATTA HARFLARDA (O' va G' bilan) yoz."
)


def detect_and_translate_bubbles(img: Image.Image) -> tuple[list[dict], str | None]:
    last_err = None
    for model_name in MODELS:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[img, SYSTEM_PROMPT],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=list[SpeechBubble],
                    temperature=0.05,
                ),
            )
            raw = (response.text or "[]").strip()
            data = json.loads(raw)
            if isinstance(data, list):
                valid = []
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    ymin = int(item.get("ymin", 0))
                    xmin = int(item.get("xmin", 0))
                    ymax = int(item.get("ymax", 0))
                    xmax = int(item.get("xmax", 0))
                    tymin = int(item.get("tymin", ymin))
                    txmin = int(item.get("txmin", xmin))
                    tymax = int(item.get("tymax", ymax))
                    txmax = int(item.get("txmax", xmax))
                    uz = str(item.get("uz", "")).strip().upper()
                    if ymin > ymax:
                        ymin, ymax = ymax, ymin
                    if xmin > xmax:
                        xmin, xmax = xmax, xmin
                    if tymin > tymax:
                        tymin, tymax = tymax, tymin
                    if txmin > txmax:
                        txmin, txmax = txmax, txmin
                    if uz and (ymax - ymin) >= 6 and (xmax - xmin) >= 6:
                        valid.append({
                            "ymin": ymin, "xmin": xmin, "ymax": ymax, "xmax": xmax,
                            "tymin": tymin, "txmin": txmin, "tymax": tymax, "txmax": txmax,
                            "uz": uz,
                        })
                return _merge_overlapping_bubbles(valid), None
        except Exception as e:
            last_err = str(e)
            logger.warning(f"Gemini ({model_name}) xatosi: {last_err[:140]}")
            continue
    return [], last_err


# ===================== 5. MANGATRANSLATOR USLUBIDA OPENCV TOZALASH =====================
def clean_bubble_opencv(
    img_bgr: np.ndarray,
    bx1: int, by1: int, bx2: int, by2: int,
    tx1: int, ty1: int, tx2: int, ty2: int,
) -> tuple[bool, tuple[int, int, int, int], tuple[int, int]]:
    H, W = img_bgr.shape[:2]
    tw = max(12, tx2 - tx1)
    th = max(12, ty2 - ty1)

    ex1 = max(0, min(bx1, tx1 - max(6, int(tw * 0.12))))
    ey1 = max(0, min(by1, ty1 - max(6, int(th * 0.12))))
    ex2 = min(W, max(bx2, tx2 + max(6, int(tw * 0.12))))
    ey2 = min(H, max(by2, ty2 + max(6, int(th * 0.12))))

    crop_bgr = img_bgr[ey1:ey2, ex1:ex2]
    ch, cw = crop_bgr.shape[:2]
    if ch < 8 or cw < 8:
        return False, (bx1, by1, bx2, by2), (tw, th)

    crop_gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)

    # 1. Pufakcha ichidagi fon rangi va qora/oq ekanligini aniqlash (MangaTranslator usuli)
    rel_tx1 = max(0, tx1 - ex1)
    rel_ty1 = max(0, ty1 - ey1)
    rel_tx2 = min(cw, tx2 - ex1)
    rel_ty2 = min(ch, ty2 - ey1)

    text_zone_gray = crop_gray[rel_ty1:rel_ty2, rel_tx1:rel_tx2]
    if text_zone_gray.size == 0:
        text_zone_gray = crop_gray

    # Otsu threshold bilan fon va harflarni ajratish
    _, otsu_bin = cv2.threshold(text_zone_gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    white_ratio = np.count_nonzero(otsu_bin == 255) / max(1, otsu_bin.size)
    is_dark = white_ratio < 0.45

    if is_dark:
        bg_pixels = crop_bgr[crop_gray < 90]
        fill_bgr = tuple(int(c) for c in np.median(bg_pixels, axis=0)) if bg_pixels.size > 0 else (14, 14, 14)
        _, text_mask = cv2.threshold(crop_gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    else:
        bg_pixels = crop_bgr[crop_gray > 170]
        fill_bgr = tuple(int(c) for c in np.median(bg_pixels, axis=0)) if bg_pixels.size > 0 else (255, 255, 255)
        _, text_mask = cv2.threshold(crop_gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    # 2. Pufakcha chegarasini (ramkasini) himoya qilish: chetga ulangan chiziqlarni o'chirmaslik
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(text_mask, connectivity=8)
    clean_mask = np.zeros_like(text_mask)

    pad_x = max(3, int(tw * 0.06))
    pad_y = max(3, int(th * 0.06))
    safe_x1 = max(0, rel_tx1 - pad_x)
    safe_y1 = max(0, rel_ty1 - pad_y)
    safe_x2 = min(cw, rel_tx2 + pad_x)
    safe_y2 = min(ch, rel_ty2 + pad_y)

    for lbl in range(1, num_labels):
        lx, ly, lw, lh, area = stats[lbl]
        if area < 4:
            continue
        touches_border = (lx <= 1 or ly <= 1 or (lx + lw) >= cw - 1 or (ly + lh) >= ch - 1)
        inside_text_box = (
            (lx + lw // 2) >= safe_x1 and (lx + lw // 2) <= safe_x2 and
            (ly + lh // 2) >= safe_y1 and (ly + lh // 2) <= safe_y2
        )
        if not touches_border and inside_text_box:
            clean_mask[labels == lbl] = 255

    # Harflar chetini silliq tozalash uchun maskani biroz kengaytirish
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    clean_mask = cv2.dilate(clean_mask, kernel, iterations=1)

    # Rangli/gradient fonli pufakcha bo'lsa OpenCV Telea inpaint, oq/qora bo'lsa tekis to'ldirish
    bg_std = float(np.std(bg_pixels)) if bg_pixels.size > 0 else 0.0
    if bg_std > 18.0:
        inpainted = cv2.inpaint(crop_bgr, clean_mask, 3, cv2.INPAINT_TELEA)
        img_bgr[ey1:ey2, ex1:ex2] = inpainted
    else:
        crop_bgr[clean_mask == 255] = fill_bgr
        img_bgr[ey1:ey2, ex1:ex2] = crop_bgr

    # 3. Distance Transform bilan pufakcha ichidagi eng xavfsiz to'rtburchakni topish (MangaTranslator usuli)
    updated_gray = cv2.cvtColor(img_bgr[ey1:ey2, ex1:ex2], cv2.COLOR_BGR2GRAY)
    free_space = ((updated_gray < 110) if is_dark else (updated_gray > 180)).astype(np.uint8) * 255
    dist_map = cv2.distanceTransform(free_space, cv2.DIST_L2, 5)

    cx = min(cw - 1, max(0, (rel_tx1 + rel_tx2) // 2))
    cy = min(ch - 1, max(0, (rel_ty1 + rel_ty2) // 2))

    # Markazdan 4 tomonga xavfsiz masofani o'lchash
    min_wall = 4.0
    left_x = cx
    while left_x > 2 and dist_map[cy, left_x - 1] > min_wall:
        left_x -= 1
    right_x = cx
    while right_x < cw - 3 and dist_map[cy, right_x + 1] > min_wall:
        right_x += 1
    top_y = cy
    while top_y > 2 and dist_map[top_y - 1, cx] > min_wall:
        top_y -= 1
    bot_y = cy
    while bot_y < ch - 3 and dist_map[bot_y + 1, cx] > min_wall:
        bot_y += 1

    final_bx1 = ex1 + left_x
    final_by1 = ey1 + top_y
    final_bx2 = ex1 + right_x
    final_by2 = ey1 + bot_y

    if final_bx2 - final_bx1 < 24:
        final_bx1, final_bx2 = tx1, max(tx1 + 24, tx2)
    if final_by2 - final_by1 < 18:
        final_by1, final_by2 = ty1, max(ty1 + 18, ty2)

    return is_dark, (final_bx1, final_by1, final_bx2, final_by2), (tw, th)


# ===================== 6. MATN JOYLASHTIRISH (TYPESETTING) =====================
def break_long_word(draw: ImageDraw.ImageDraw, word: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    parts = []
    cur = ""
    for ch in word:
        test = cur + ch
        if (draw.textbbox((0, 0), test, font=font)[2]) <= max_w or not cur:
            cur = test
        else:
            parts.append(cur)
            cur = ch
    if cur:
        parts.append(cur)
    return parts


def wrap_text_proportional(
    draw: ImageDraw.ImageDraw,
    text: str,
    box_w: int,
    box_h: int,
    orig_tw: int,
    orig_th: int,
):
    raw_words = text.split()
    if not raw_words:
        return get_font(16), []

    target_area = max(box_w * box_h * 0.72, orig_tw * orig_th * 0.95)
    target_area = min(target_area, box_w * box_h * 0.88)
    char_count = max(1, len(text))
    est_size = int((target_area / (char_count * 0.62)) ** 0.5)
    start_size = max(13, min(52, est_size, int(box_h * 0.55)))

    for size in range(start_size, 11, -1):
        font = get_font(size)
        if any(draw.textbbox((0, 0), w, font=font)[2] > box_w for w in raw_words):
            continue

        lines = []
        current = ""
        for w in raw_words:
            test = f"{current} {w}".strip()
            bbox = draw.textbbox((0, 0), test, font=font)
            if (bbox[2] - bbox[0]) <= box_w:
                current = test
            else:
                if current:
                    lines.append(current)
                current = w
        if current:
            lines.append(current)

        line_h = int(size * 1.15)
        total_h = len(lines) * line_h
        if total_h <= box_h:
            return font, lines

    font = get_font(12)
    words = []
    for w in raw_words:
        if draw.textbbox((0, 0), w, font=font)[2] > box_w:
            words.extend(break_long_word(draw, w, font, box_w))
        else:
            words.append(w)

    lines = []
    current = ""
    for w in words:
        test = f"{current} {w}".strip()
        if (draw.textbbox((0, 0), test, font=font)[2]) <= box_w:
            current = test
        else:
            if current:
                lines.append(current)
            current = w
    if current:
        lines.append(current)
    return font, lines


def render_translated_page(img: Image.Image, bubbles: list[dict]) -> tuple[Image.Image, int]:
    if not bubbles:
        return img, 0

    W, H = img.size
    img_bgr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    prepared = []

    for item in bubbles:
        uz_text = item.get("uz", "").strip().upper()
        if not uz_text:
            continue

        bx1_r = int(item["xmin"] / 1000 * W)
        by1_r = int(item["ymin"] / 1000 * H)
        bx2_r = int(item["xmax"] / 1000 * W)
        by2_r = int(item["ymax"] / 1000 * H)

        tx1_r = int(item.get("txmin", item["xmin"]) / 1000 * W)
        ty1_r = int(item.get("tymin", item["ymin"]) / 1000 * H)
        tx2_r = int(item.get("txmax", item["xmax"]) / 1000 * W)
        ty2_r = int(item.get("tymax", item["ymax"]) / 1000 * H)

        if (bx2_r - bx1_r) < 12 or (by2_r - by1_r) < 10:
            continue

        is_dark, box, orig_size = clean_bubble_opencv(
            img_bgr, bx1_r, by1_r, bx2_r, by2_r, tx1_r, ty1_r, tx2_r, ty2_r
        )
        prepared.append((uz_text, is_dark, box, orig_size))

    cleaned_pil = Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB))
    del img_bgr

    draw = ImageDraw.Draw(cleaned_pil)
    drawn_count = 0
    for uz_text, is_dark, (bx1, by1, bx2, by2), (orig_tw, orig_th) in prepared:
        fg_color = (255, 255, 255) if is_dark else (12, 12, 12)
        outline_color = (12, 12, 12) if is_dark else (255, 255, 255)
        inner_w = max(20, bx2 - bx1)
        inner_h = max(16, by2 - by1)

        font, lines = wrap_text_proportional(draw, uz_text, inner_w, inner_h, orig_tw, orig_th)
        line_h = int(font.size * 1.15) if hasattr(font, "size") else 16
        total_h = len(lines) * line_h
        curr_y = by1 + ((by2 - by1) - total_h) // 2

        for ln in lines:
            tb = draw.textbbox((0, 0), ln, font=font)
            lw = tb[2] - tb[0]
            curr_x = bx1 + ((bx2 - bx1) - lw) // 2
            draw.text(
                (curr_x, curr_y),
                ln,
                fill=fg_color,
                font=font,
                stroke_width=1,
                stroke_fill=outline_color,
            )
            curr_y += line_h

        drawn_count += 1

    return cleaned_pil, drawn_count


def normalize_image_memory_safe(img: Image.Image, max_w: int = 720, max_h: int = 2600) -> Image.Image:
    w, h = img.size
    scale = 1.0
    if w > max_w:
        scale = min(scale, max_w / float(w))
    if h > max_h:
        scale = min(scale, max_h / float(h))
    if scale < 1.0:
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)
    return img


def process_single_page_worker(idx: int, png_bytes: bytes, pw: float, ph: float):
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    del png_bytes
    im = normalize_image_memory_safe(im, max_w=720)

    bubbles, err = detect_and_translate_bubbles(im)
    im, drawn = render_translated_page(im, bubbles)

    img_buf = io.BytesIO()
    im.save(img_buf, format="JPEG", quality=84)
    jpg_bytes = img_buf.getvalue()

    del im, img_buf, bubbles
    gc.collect()
    return idx, jpg_bytes, pw, ph, drawn, err


def build_translated_pdf_from_bytes(pdf_bytes: bytes, progress_cb) -> tuple[str | None, int, int, str | None]:
    src_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    raw_total = len(src_doc)
    if raw_total > MAX_PAGES:
        src_doc.close()
        return None, raw_total, 0, f"PDF juda katta ({raw_total} varoq). Maksimal ruxsat etilgan hajm: {MAX_PAGES} varoq!"

    total_pages = raw_total
    work_dir = tempfile.mkdtemp(prefix="mangauz_pdf_")
    pdf_path = os.path.join(work_dir, "result.pdf")
    out_doc = fitz.open()
    total_drawn = 0
    api_error = None
    completed_count = 0

    try:
        for batch_start in range(0, total_pages, PARALLEL_WORKERS):
            batch_end = min(total_pages, batch_start + PARALLEL_WORKERS)
            tasks = []
            for i in range(batch_start, batch_end):
                page = src_doc[i]
                pw, ph = page.rect.width, page.rect.height
                zoom = min(1.0, 720.0 / max(1.0, pw))
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                tasks.append((i, pix.tobytes("png"), pw, ph))
                del pix

            batch_results = {}
            with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
                futures = {
                    pool.submit(process_single_page_worker, idx, png_b, pw, ph): idx
                    for idx, png_b, pw, ph in tasks
                }
                del tasks
                for fut in as_completed(futures):
                    idx, jpg_bytes, pw, ph, drawn, err = fut.result()
                    batch_results[idx] = (jpg_bytes, pw, ph)
                    total_drawn += drawn
                    if err and not drawn:
                        api_error = err
                    completed_count += 1
                    progress_cb(completed_count, total_pages)

            for idx in range(batch_start, batch_end):
                jpg_bytes, pw, ph = batch_results[idx]
                new_page = out_doc.new_page(width=pw, height=ph)
                new_page.insert_image(new_page.rect, stream=jpg_bytes)

            del batch_results
            gc.collect()

        out_doc.save(pdf_path, garbage=3, deflate=True)
        out_doc.close()
        src_doc.close()
        gc.collect()
        return pdf_path, total_pages, total_drawn, api_error
    except Exception as e:
        try:
            out_doc.close()
            src_doc.close()
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)
        raise e


def translate_single_image_bytes(img_bytes: bytes) -> tuple[bytes, int, str | None]:
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    im = normalize_image_memory_safe(im, max_w=900)
    bubbles, err = detect_and_translate_bubbles(im)
    im, drawn = render_translated_page(im, bubbles)
    out_buf = io.BytesIO()
    im.save(out_buf, format="JPEG", quality=90)
    del im, bubbles
    gc.collect()
    return out_buf.getvalue(), drawn, err


# ===================== 7. TELEGRAM HANDLERLAR =====================
WELCOME_TEXT = (
    "👋✨ **MangaUz — Tezkor AI Manga/Manhwa Tarjimon Botiga xush kelibsiz!** 🚀📚\n\n"
    "🤖 **Qanday ishlaydi?**\n"
    f"1️⃣ 📂 Menga istalgan ruscha, inglizcha, yaponcha, koreyscha yoki xitoycha **PDF fayl** yuboring ({MAX_PAGES} varoqgacha).\n"
    "2️⃣ 🖼️ Yoki shunchaki **bitta manga sahifasi (rasm)** tashlang.\n"
    "3️⃣ ⚡ Men barcha pufakchalarni parallel rejimda tezkor tozalab, o‘rniga komiks shriftda **🇺🇿 O‘zbekcha tarjimasini** yozib qaytaraman!\n\n"
    "⚙️ Tizim holatini tekshirish: /test"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(WELCOME_TEXT, parse_mode="Markdown")


async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Tizim tekshirilmoqda...")
    try:
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=MODELS[0],
            contents="Faqat bitta so'z yoz: TAYYOR",
        )
        await msg.edit_text(
            f"✅ Holat: MangaUz OCRTranslate Turbo ({MAX_PAGES} varoqgacha)\n"
            f"✅ Tezlik rejimi: {PARALLEL_WORKERS}x Parallel AI + OpenCV Otsu ⚡\n"
            f"✅ Model ({MODELS[0]}): {(resp.text or '').strip()} 🚀\n"
            f"✅ Komiks shrift: {'Yuklangan 🎨' if HAS_COMIC_FONT else 'Zaxira shrift'}"
        )
    except Exception as e:
        await msg.edit_text(f"❌ API xatosi: {str(e)[:220]}")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photo = update.message.photo[-1]
    status_msg = await update.message.reply_text("🎨 Rasm tarjima qilinmoqda... ⚡")
    try:
        tg_file = await context.bot.get_file(photo.file_id)
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        out_bytes, drawn, err = await asyncio.to_thread(translate_single_image_bytes, raw_bytes)
        if drawn == 0 and err:
            await status_msg.edit_text(f"⚠️ Xatolik: {err[:250]}")
            return
        await update.message.reply_photo(
            photo=io.BytesIO(out_bytes),
            caption=f"✅ Tarjima tayyor! ({drawn} ta pufakcha o‘girildi) 🇺🇿",
        )
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"❌ Xato yuz berdi: {str(e)[:200]}")


async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("📎 Iltimos, tarjima qilish uchun **PDF fayl** yoki **rasm** yuboring.", parse_mode="Markdown")
        return

    status_msg = await update.message.reply_text("📥 PDF fayl yuklab olinmoqda... ⚡")
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        pdf_bytes = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        await status_msg.edit_text(f"❌ Faylni yuklab olishda xato: {e}")
        return

    base_name = os.path.splitext(doc.file_name)[0]
    uz_title = f"{base_name} (Ozbekcha)"
    loop = asyncio.get_running_loop()
    last_edit = [0.0]

    async def safe_edit(text: str):
        try:
            await status_msg.edit_text(text)
        except Exception:
            pass

    def on_progress(done_cnt: int, total: int):
        now = time.time()
        if done_cnt == 1 or (now - last_edit[0]) >= 2.0 or done_cnt == total:
            last_edit[0] = now
            asyncio.run_coroutine_threadsafe(
                safe_edit(f"⚡ Parallel tarjima ketmoqda...\n📊 Tayyor: {done_cnt} / {total} varoq"),
                loop,
            )

    pdf_path = None
    try:
        pdf_path, total_pages, total_drawn, api_error = await asyncio.to_thread(
            build_translated_pdf_from_bytes, pdf_bytes, on_progress
        )
        del pdf_bytes
        gc.collect()

        if not pdf_path or (total_drawn == 0 and api_error):
            await safe_edit(f"⚠️ Xatolik:\n{(api_error or 'Noma’lum xato')[:300]}")
            return

        await safe_edit(f"✅ Tayyor: {total_pages} / {total_pages} varoq! PDF yuborilmoqda... 📤")
        with open(pdf_path, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"{uz_title[:90]}.pdf",
                caption=f"✅ {uz_title}\n📄 Jami: {total_pages} varoq | 💬 Tarjima: {total_drawn} ta pufakcha",
            )
        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        logger.error(f"PDF tarjima xatosi: {e}")
        await safe_edit(f"❌ Jarayonda xato yuz berdi: {str(e)[:250]}")
    finally:
        if pdf_path:
            shutil.rmtree(os.path.dirname(pdf_path), ignore_errors=True)


async def handle_other(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📎 Menga tarjima qilish uchun **PDF fayl** (50 varoqgacha) yoki **manga sahifasi rasmini** yuboring!",
        parse_mode="Markdown",
    )


def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("test", cmd_test))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_other))
    logger.info("MangaUz OCRTranslate Turbo ishga tushdi!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
