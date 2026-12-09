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
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import HTTPServer, BaseHTTPRequestHandler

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
PARALLEL_WORKERS = 3  # Bir vaqtda 3 ta sahifani parallel tarjima qilish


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


# ===================== 5. OCRTRANSLATE TOZALASH VA TYPESETTING =====================
def clean_and_measure_bubble(
    img: Image.Image,
    bx1_raw: int, by1_raw: int, bx2_raw: int, by2_raw: int,
    tx1_raw: int, ty1_raw: int, tx2_raw: int, ty2_raw: int,
) -> tuple[bool, tuple[int, int, int, int], tuple[int, int]]:
    W, H = img.size

    tw = max(12, tx2_raw - tx1_raw)
    th = max(12, ty2_raw - ty1_raw)
    ex1 = max(0, min(bx1_raw, tx1_raw - max(5, int(tw * 0.10))))
    ey1 = max(0, min(by1_raw, ty1_raw - max(5, int(th * 0.10))))
    ex2 = min(W, max(bx2_raw, tx2_raw + max(5, int(tw * 0.10))))
    ey2 = min(H, max(by2_raw, ty2_raw + max(5, int(th * 0.10))))

    px_all = img.load()
    border_lums = []
    step_x = max(1, (ex2 - ex1) // 25)
    step_y = max(1, (ey2 - ey1) // 25)
    for px in range(ex1, ex2, step_x):
        for py in (ey1, max(ey1, ey2 - 1)):
            r, g, b = px_all[px, py]
            border_lums.append(r + g + b)
    for py in range(ey1, ey2, step_y):
        for px in (ex1, max(ex1, ex2 - 1)):
            r, g, b = px_all[px, py]
            border_lums.append(r + g + b)

    border_lums.sort()
    median_sum = border_lums[len(border_lums) // 2] if border_lums else 765
    is_dark = median_sum < 345
    bg_color = (14, 14, 14) if is_dark else (255, 255, 255)

    clean_x1 = max(0, tx1_raw - max(4, int(tw * 0.08)))
    clean_y1 = max(0, ty1_raw - max(4, int(th * 0.08)))
    clean_x2 = min(W, tx2_raw + max(4, int(tw * 0.08)))
    clean_y2 = min(H, ty2_raw + max(4, int(th * 0.08)))

    ImageDraw.Draw(img).rectangle([clean_x1, clean_y1, clean_x2, clean_y2], fill=bg_color)

    crop = img.crop((ex1, ey1, ex2, ey2))
    cw, ch = crop.size
    pixels = crop.load()

    ink_thresh = 180 if is_dark else 645
    protected = bytearray(cw * ch)
    q = deque()

    for px in range(cw):
        for py in (0, ch - 1):
            r, g, b = pixels[px, py]
            if ((r + g + b) > ink_thresh if is_dark else (r + g + b) < ink_thresh):
                idx = py * cw + px
                if not protected[idx]:
                    protected[idx] = 1
                    q.append((px, py))
    for py in range(ch):
        for px in (0, cw - 1):
            r, g, b = pixels[px, py]
            if ((r + g + b) > ink_thresh if is_dark else (r + g + b) < ink_thresh):
                idx = py * cw + px
                if not protected[idx]:
                    protected[idx] = 1
                    q.append((px, py))

    while q:
        cx, cy = q.popleft()
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if 0 <= nx < cw and 0 <= ny < ch:
                idx = ny * cw + nx
                if not protected[idx]:
                    r, g, b = pixels[nx, ny]
                    if ((r + g + b) > ink_thresh if is_dark else (r + g + b) < ink_thresh):
                        protected[idx] = 1
                        q.append((nx, ny))

    for py in range(ch):
        row_off = py * cw
        for px in range(cw):
            if not protected[row_off + px]:
                r, g, b = pixels[px, py]
                if ((r + g + b) > ink_thresh if is_dark else (r + g + b) < ink_thresh):
                    pixels[px, py] = bg_color

    img.paste(crop, (ex1, ey1))
    del crop

    full_px = img.load()
    cx_abs = (clean_x1 + clean_x2) // 2
    cy_abs = (clean_y1 + clean_y2) // 2

    def is_clean_bg(px: int, py: int) -> bool:
        r, g, b = full_px[px, py]
        s = r + g + b
        return (s < 165) if is_dark else (s > 660)

    top_y = cy_abs
    while top_y > max(0, by1_raw - int(H * 0.05)) and is_clean_bg(cx_abs, top_y - 1):
        top_y -= 1

    bot_y = cy_abs
    while bot_y < min(H - 1, by2_raw + int(H * 0.05)) and is_clean_bg(cx_abs, bot_y + 1):
        bot_y += 1

    left_x = cx_abs
    while left_x > max(0, bx1_raw - int(W * 0.04)) and is_clean_bg(left_x - 1, cy_abs):
        left_x -= 1

    right_x = cx_abs
    while right_x < min(W - 1, bx2_raw + int(W * 0.04)) and is_clean_bg(right_x + 1, cy_abs):
        right_x += 1

    span_w = max(24, right_x - left_x)
    span_h = max(20, bot_y - top_y)
    mx = max(4, int(span_w * 0.08))
    my = max(4, int(span_h * 0.08))

    bx1 = left_x + mx
    by1 = top_y + my
    bx2 = right_x - mx
    by2 = bot_y - my

    if bx2 - bx1 < 24:
        bx1 = clean_x1
        bx2 = max(clean_x1 + 24, clean_x2)
    if by2 - by1 < 18:
        by1 = clean_y1
        by2 = max(clean_y1 + 18, clean_y2)

    return is_dark, (bx1, by1, bx2, by2), (tw, th)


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


def render_translated_page(img: Image.Image, bubbles: list[dict]) -> int:
    if not bubbles:
        return 0

    W, H = img.size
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

        is_dark, box, orig_size = clean_and_measure_bubble(
            img, bx1_r, by1_r, bx2_r, by2_r, tx1_r, ty1_r, tx2_r, ty2_r
        )
        prepared.append((uz_text, is_dark, box, orig_size))

    draw = ImageDraw.Draw(img)
    drawn_count = 0
    for uz_text, is_dark, (bx1, by1, bx2, by2), (orig_tw, orig_th) in prepared:
        fg_color = (255, 255, 255) if is_dark else (12, 12, 12)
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
            draw.text((curr_x, curr_y), ln, fill=fg_color, font=font)
            curr_y += line_h

        drawn_count += 1

    return drawn_count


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
    """Bitta sahifani mustaqil qayta ishlovchi worker (parallel ishlash uchun)."""
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    del png_bytes
    im = normalize_image_memory_safe(im, max_w=720)

    bubbles, err = detect_and_translate_bubbles(im)
    drawn = render_translated_page(im, bubbles)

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
        # Sahifalarni PARALLEL_WORKERS tadan guruhlab parallel tarjima qilamiz (RAM tejash uchun)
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

            # Natijalarni tartib bilan PDF ga joylaymiz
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
    drawn = render_translated_page(im, bubbles)
    out_buf = io.BytesIO()
    im.save(out_buf, format="JPEG", quality=90)
    del im, bubbles
    gc.collect()
    return out_buf.getvalue(), drawn, err


# ===================== 6. TELEGRAM HANDLERLAR =====================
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
            f"✅ Tezlik rejimi: {PARALLEL_WORKERS}x Parallel AI ⚡\n"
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
