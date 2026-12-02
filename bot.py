import os
import io
import gc
import json
import time
import asyncio
import logging
import threading
import urllib.request
from pathlib import Path
from collections import deque
from http.server import HTTPServer, BaseHTTPRequestHandler

import requests
import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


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


# ===================== 2. RENDER WEB SERVER =====================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"MangaUz Bot is Live!")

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
    sz = max(14, size)
    if HAS_COMIC_FONT:
        try:
            return ImageFont.truetype(str(COMIC_FONT_PATH), size=sz)
        except Exception:
            pass
    for path in FALLBACK_FONTS:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=sz)
    return ImageFont.load_default()


# ===================== 4. GEMINI + MANGADEX + ANILIST =====================
MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
client = genai.Client(api_key=GEMINI_API_KEY)

MANGADEX_API = "https://api.mangadex.org"
ANILIST_API = "https://graphql.anilist.co"
HTTP_HEADERS = {"User-Agent": "MangaUzBot/3.1"}

SEARCH_CACHE: dict[str, dict] = {}
CHAPTER_CACHE: dict[str, dict] = {}


class SpeechBubble(BaseModel):
    ymin: int = Field(description="Suhbat pufakchasining (bubble) yuqori ichki chegarasi (0..1000)")
    xmin: int = Field(description="Suhbat pufakchasining (bubble) chap ichki chegarasi (0..1000)")
    ymax: int = Field(description="Suhbat pufakchasining (bubble) pastki ichki chegarasi (0..1000)")
    xmax: int = Field(description="Suhbat pufakchasining (bubble) o'ng ichki chegarasi (0..1000)")
    uz: str = Field(description="O'zbek tilidagi (lotin alifbosi, KATTA HARFLARDA) tabiiy tarjima")


def expand_search_queries(user_query: str) -> list[str]:
    base = user_query.strip()
    queries = [base]

    for model_name in MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=(
                    f"Foydalanuvchi manga/manhwa/manhua/komiks qidirmoqda: '{base}'.\n"
                    "Shu asarning rasmiy inglizcha (English/Romaji) va ruscha nomlarini JSON ro'yxat qilib qaytar "
                    "(masalan: [\"Solo Leveling\", \"Поднятие уровня в одиночку\"]). Faqat JSON array yoz."
                ),
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=list[str],
                    temperature=0.1,
                ),
            )
            arr = json.loads((resp.text or "[]").strip())
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, str) and item.strip() and item.strip() not in queries:
                        queries.append(item.strip())
                break
        except Exception as e:
            logger.error(f"Gemini qidiruv tarjimasi xatosi: {e}")

    try:
        gql = """
        query ($search: String) {
          Page(page: 1, perPage: 3) {
            media(search: $search, type: MANGA) {
              title { romaji english }
            }
          }
        }
        """
        r = requests.post(
            ANILIST_API,
            json={"query": gql, "variables": {"search": queries[-1]}},
            headers=HTTP_HEADERS,
            timeout=8,
        )
        if r.status_code == 200:
            media_list = r.json().get("data", {}).get("Page", {}).get("media", [])
            for m in media_list:
                t = m.get("title", {})
                for key in ("english", "romaji"):
                    val = (t.get(key) or "").strip()
                    if val and val not in queries:
                        queries.append(val)
    except Exception as e:
        logger.warning(f"AniList qidiruv xatosi: {e}")

    return queries[:4]


def search_manga_unified(user_query: str) -> list[dict]:
    queries = expand_search_queries(user_query)
    seen_ids = set()
    results = []

    for q in queries:
        try:
            r = requests.get(
                f"{MANGADEX_API}/manga",
                params={
                    "title": q,
                    "limit": 8,
                    "includes[]": ["cover_art"],
                    "contentRating[]": ["safe", "suggestive", "erotica"],
                    "order[relevance]": "desc",
                },
                headers=HTTP_HEADERS,
                timeout=12,
            )
            if r.status_code != 200:
                continue
            for item in r.json().get("data", []):
                mid = item["id"]
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                attrs = item.get("attributes", {})
                titles = attrs.get("title", {})
                title = (
                    titles.get("en")
                    or titles.get("ru")
                    or next(iter(titles.values()), "Nomsiz asar")
                )
                desc_map = attrs.get("description", {})
                desc = desc_map.get("ru") or desc_map.get("en") or ""
                year = attrs.get("year") or "—"

                cover_url = None
                for rel in item.get("relationships", []):
                    if rel.get("type") == "cover_art":
                        fname = rel.get("attributes", {}).get("fileName")
                        if fname:
                            cover_url = f"https://uploads.mangadex.org/covers/{mid}/{fname}.256.jpg"
                            break

                entry = {
                    "id": mid,
                    "title": title,
                    "desc": desc[:260],
                    "year": year,
                    "cover": cover_url,
                }
                SEARCH_CACHE[mid] = entry
                results.append(entry)
                if len(results) >= 8:
                    return results
        except Exception as e:
            logger.error(f"MangaDex qidiruv xatosi ({q}): {e}")
    return results


def get_manga_chapters(manga_id: str, offset: int = 0) -> tuple[list[dict], int]:
    for langs in (["ru", "en"], ["en"], ["ru"]):
        try:
            r = requests.get(
                f"{MANGADEX_API}/manga/{manga_id}/feed",
                params={
                    "translatedLanguage[]": langs,
                    "order[chapter]": "asc",
                    "limit": 12,
                    "offset": offset,
                    "contentRating[]": ["safe", "suggestive", "erotica"],
                },
                headers=HTTP_HEADERS,
                timeout=12,
            )
            if r.status_code != 200:
                continue
            payload = r.json()
            data = payload.get("data", [])
            total = payload.get("total", 0)
            if not data:
                continue

            chapters = []
            seen_ch = set()
            for ch in data:
                cid = ch["id"]
                attrs = ch.get("attributes", {})
                ch_num = attrs.get("chapter") or "0"
                lang = attrs.get("translatedLanguage") or ""
                pages_cnt = attrs.get("pages") or 0
                if pages_cnt == 0:
                    continue
                key = (ch_num, lang)
                if key in seen_ch:
                    continue
                seen_ch.add(key)

                manga_info = SEARCH_CACHE.get(manga_id, {})
                info = {
                    "id": cid,
                    "manga_id": manga_id,
                    "manga_title": manga_info.get("title", "Manga"),
                    "chapter": ch_num,
                    "lang": lang.upper(),
                    "pages": pages_cnt,
                }
                CHAPTER_CACHE[cid] = info
                chapters.append(info)
            if chapters:
                return chapters, total
        except Exception as e:
            logger.error(f"Boblar ro'yxati xatosi: {e}")
    return [], 0


def download_chapter_images(chapter_id: str) -> list[Image.Image]:
    r = requests.get(
        f"{MANGADEX_API}/at-home/server/{chapter_id}",
        headers=HTTP_HEADERS,
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    base_url = data["baseUrl"]
    ch_hash = data["chapter"]["hash"]
    files = data["chapter"].get("dataSaver") or data["chapter"].get("data") or []
    folder = "data-saver" if data["chapter"].get("dataSaver") else "data"

    images = []
    for fname in files:
        url = f"{base_url}/{folder}/{ch_hash}/{fname}"
        ir = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        if ir.status_code == 200:
            images.append(Image.open(io.BytesIO(ir.content)).convert("RGB"))
    return images


# ===================== 5. SAHIFA PUFAKCHALARINI ANIQLASH VA TARJIMA =====================
def detect_and_translate_bubbles(img: Image.Image) -> tuple[list[dict], str | None]:
    prompt = (
        "Rasmdagi FAQAT suhbat pufakchalari (speech bubbles), fikr bulutlari va hikoyachi ramkalari ichidagi "
        "ruscha, inglizcha yoki yaponcha gaplarni top.\n"
        "QAT'IY QOIDALAR:\n"
        "1. Personajlarning kiyimidagi yozuvlarga (masalan futbolkadagi yozuvlarga), fon yozuvlariga va tovush effektlariga (SFX) UMUMAN TEGMA!\n"
        "2. Koordinatalar (ymin, xmin, ymax, xmax — 0..1000 oralig'ida) faqat bitta harf qatorini emas, "
        "BUTUN PUFAKCHANING ICHKI MAYDONINI qamrab olsin (lekin pufakchaning qora chizig'iga tegmasin).\n"
        "3. 'uz' maydoniga o'zbek tilidagi jonli, tabiiy tarjimani KATTA HARFLARDA (masalan: 'DADAJON!', 'OYIJON!') yoz."
    )
    last_err = None
    for model_name in MODELS:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[img, prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=list[SpeechBubble],
                        temperature=0.15,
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
                        uz = str(item.get("uz", "")).strip().upper()
                        if ymin > ymax:
                            ymin, ymax = ymax, ymin
                        if xmin > xmax:
                            xmin, xmax = xmax, xmin
                        if uz and (ymax - ymin) >= 8 and (xmax - xmin) >= 8:
                            valid.append({"ymin": ymin, "xmin": xmin, "ymax": ymax, "xmax": xmax, "uz": uz})
                    return valid, None
            except Exception as e:
                last_err = str(e)
                logger.error(f"Gemini ({model_name}, urinish {attempt + 1}) xatosi: {e}")
                if "429" in last_err or "RESOURCE_EXHAUSTED" in last_err:
                    time.sleep(8 * (attempt + 1))
                elif "404" in last_err or "NOT_FOUND" in last_err:
                    break
                else:
                    time.sleep(2)
    return [], last_err


# ===================== 6. PUFAKCHANI 100% TOZALASH VA KATTA SHRIFTDA YOZISH =====================
def clean_and_measure_bubble(img: Image.Image, x1: int, y1: int, x2: int, y2: int) -> tuple[bool, tuple[int, int, int, int]]:
    """
    1. Matn hududini biroz kengaytirib eski harflarni TO'LIQ o'chiradi (pufakcha devoriga tegmagan holda).
    2. Pufakchaning haqiqiy oq/qora bo'shlig'ini o'lchab, matn sig'adigan kattaroq maydonni qaytaradi.
    """
    W, H = img.size
    bw = x2 - x1
    bh = y2 - y1

    # Eski matn chetlarini kesib qolmaslik uchun qidiruv oynasini biroz kengaytiramiz
    pad_x = max(6, int(bw * 0.14))
    pad_y = max(6, int(bh * 0.18))
    wx1 = max(0, x1 - pad_x)
    wy1 = max(0, y1 - pad_y)
    wx2 = min(W, x2 + pad_x)
    wy2 = min(H, y2 + pad_y)

    crop = img.crop((wx1, wy1, wx2, wy2))
    cw, ch = crop.size
    pixels = crop.load()

    # Ichki qismning fon rangini aniqlaymiz (oq pufakchami yoki qora)
    inner_lums = []
    for py in range(max(0, y1 - wy1), min(ch, y2 - wy1)):
        for px in range(max(0, x1 - wx1), min(cw, x2 - wx1)):
            r, g, b = pixels[px, py]
            inner_lums.append((r + g + b) / 3)

    inner_lums.sort()
    median_lum = inner_lums[len(inner_lums) // 2] if inner_lums else 255
    is_dark = median_lum < 110
    bg_color = (15, 15, 15) if is_dark else (255, 255, 255)

    def is_ink(px: int, py: int) -> bool:
        r, g, b = pixels[px, py]
        lum = (r + g + b) / 3
        return (lum > 100) if is_dark else (lum < 155)

    # Faqat oynaning eng chetki 1 pikselli ramkasiga ulangan qora chiziqlarni (pufakcha devorini) himoyalaymiz
    protected = [[False] * cw for _ in range(ch)]
    q = deque()

    for px in range(cw):
        for py in (0, ch - 1):
            if is_ink(px, py) and not protected[py][px]:
                protected[py][px] = True
                q.append((px, py))
    for py in range(ch):
        for px in (0, cw - 1):
            if is_ink(px, py) and not protected[py][px]:
                protected[py][px] = True
                q.append((px, py))

    while q:
        cx, cy = q.popleft()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < cw and 0 <= ny < ch and not protected[ny][nx]:
                if is_ink(nx, ny):
                    protected[ny][nx] = True
                    q.append((nx, ny))

    # Himoyalanmagan barcha ichki siyohni (eski harflarni) 100% o'chiramiz
    for py in range(ch):
        for px in range(cw):
            if not protected[py][px] and is_ink(px, py):
                pixels[px, py] = bg_color

    img.paste(crop, (wx1, wy1))

    # Endi pufakcha markazidan yuqoriga va pastga qancha bo'sh joy borligini o'lchaymiz (katta shrift uchun)
    full_px = img.load()
    cx_abs = (x1 + x2) // 2
    cy_abs = (y1 + y2) // 2

    def is_bg_pixel(px: int, py: int) -> bool:
        r, g, b = full_px[px, py]
        lum = (r + g + b) / 3
        return (lum < 75) if is_dark else (lum > 185)

    top_y = y1
    while top_y > max(0, y1 - int(H * 0.12)) and is_bg_pixel(cx_abs, top_y - 1):
        top_y -= 1

    bot_y = y2
    while bot_y < min(H - 1, y2 + int(H * 0.12)) and is_bg_pixel(cx_abs, bot_y + 1):
        bot_y += 1

    left_x = x1
    while left_x > max(0, x1 - int(W * 0.06)) and is_bg_pixel(left_x - 1, cy_abs):
        left_x -= 1

    right_x = x2
    while right_x < min(W - 1, x2 + int(W * 0.06)) and is_bg_pixel(right_x + 1, cy_abs):
        right_x += 1

    # Devorga yopishib qolmasligi uchun 10% ichki chekinish beramiz
    mx = max(4, int((right_x - left_x) * 0.10))
    my = max(4, int((bot_y - top_y) * 0.12))
    final_box = (
        min(x1, left_x + mx),
        min(y1, top_y + my),
        max(x2, right_x - mx),
        max(y2, bot_y - my),
    )
    return is_dark, final_box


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


def wrap_text_to_box(draw: ImageDraw.ImageDraw, text: str, max_w: int, max_h: int):
    raw_words = text.split()
    if not raw_words:
        return get_font(18), []

    # Shriftni kattaroq diapazondan boshlab moslaymiz (16px dan 56px gacha)
    start_size = max(18, min(56, int(max_h * 0.36)))
    for size in range(start_size, 14, -1):
        font = get_font(size)
        words = []
        for w in raw_words:
            if draw.textbbox((0, 0), w, font=font)[2] > max_w:
                words.extend(break_long_word(draw, w, font, max_w))
            else:
                words.append(w)

        lines = []
        current = ""
        for w in words:
            test = f"{current} {w}".strip()
            bbox = draw.textbbox((0, 0), test, font=font)
            if (bbox[2] - bbox[0]) <= max_w:
                current = test
            else:
                if current:
                    lines.append(current)
                current = w
        if current:
            lines.append(current)

        line_h = int(size * 1.18)
        total_h = len(lines) * line_h
        widest = max(
            (draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0])
            for ln in lines
        )
        if total_h <= max_h and widest <= max_w:
            return font, lines

    return get_font(15), [text]


def render_translated_page(img: Image.Image, bubbles: list[dict]) -> int:
    if not bubbles:
        return 0

    draw = ImageDraw.Draw(img)
    W, H = img.size
    drawn_count = 0

    for item in bubbles:
        uz_text = item.get("uz", "").strip().upper()
        if not uz_text:
            continue

        x1 = int(item["xmin"] / 1000 * W)
        y1 = int(item["ymin"] / 1000 * H)
        x2 = int(item["xmax"] / 1000 * W)
        y2 = int(item["ymax"] / 1000 * H)

        if (x2 - x1) < 16 or (y2 - y1) < 12:
            continue

        is_dark, (bx1, by1, bx2, by2) = clean_and_measure_bubble(img, x1, y1, x2, y2)
        fg_color = (255, 255, 255) if is_dark else (12, 12, 12)

        inner_w = max(20, bx2 - bx1)
        inner_h = max(18, by2 - by1)
        font, lines = wrap_text_to_box(draw, uz_text, inner_w, inner_h)

        line_h = int(font.size * 1.18) if hasattr(font, "size") else 18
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


def images_to_translated_pdf(images: list[Image.Image], progress_cb) -> tuple[io.BytesIO, int, int, str | None]:
    total_pages = len(images)
    out_doc = fitz.open()
    total_drawn = 0
    api_error = None

    for idx, img in enumerate(images):
        progress_cb(idx, total_pages)
        bubbles, err = detect_and_translate_bubbles(img)
        if err and not bubbles:
            api_error = err

        drawn = render_translated_page(img, bubbles)
        total_drawn += drawn
        w, h = img.size

        img_buf = io.BytesIO()
        img.save(img_buf, format="JPEG", quality=90, optimize=True)
        img_bytes = img_buf.getvalue()

        new_page = out_doc.new_page(width=w, height=h)
        new_page.insert_image(new_page.rect, stream=img_bytes)

        del img_buf, img_bytes
        gc.collect()
        time.sleep(0.4)

    out_buf = io.BytesIO()
    out_doc.save(out_buf, garbage=4, deflate=True)
    out_buf.seek(0)
    out_doc.close()
    gc.collect()
    return out_buf, total_pages, total_drawn, api_error


def build_translated_pdf_from_bytes(pdf_bytes: bytes, progress_cb) -> tuple[io.BytesIO, int, int, str | None]:
    src_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(src_doc)
    out_doc = fitz.open()
    total_drawn = 0
    api_error = None

    for idx in range(total_pages):
        progress_cb(idx, total_pages)
        page = src_doc[idx]
        # Yozuvlar tiniq chiqishi uchun 1.8x kattalikda rasmga olamiz
        pix = page.get_pixmap(matrix=fitz.Matrix(1.8, 1.8), alpha=False)
        img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")

        bubbles, err = detect_and_translate_bubbles(img)
        if err and not bubbles:
            api_error = err

        drawn = render_translated_page(img, bubbles)
        total_drawn += drawn

        img_buf = io.BytesIO()
        img.save(img_buf, format="JPEG", quality=90, optimize=True)
        img_bytes = img_buf.getvalue()

        new_page = out_doc.new_page(width=page.rect.width, height=page.rect.height)
        new_page.insert_image(new_page.rect, stream=img_bytes)

        del img, img_buf, img_bytes
        gc.collect()
        time.sleep(0.4)

    out_buf = io.BytesIO()
    out_doc.save(out_buf, garbage=4, deflate=True)
    out_buf.seek(0)
    src_doc.close()
    out_doc.close()
    gc.collect()
    return out_buf, total_pages, total_drawn, api_error


# ===================== 7. TELEGRAM HANDLERLAR =====================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 **MangaUz v3.1** botiga xush kelibsiz!\n\n"
        "1️⃣ **Qidirish:** Istalgan manga, manhwa, manhua yoki komiks nomini yozing "
        "(o‘zbek, rus yoki ingliz tilida) — men topib, boblarni o‘zbekcha PDF qilib beraman.\n"
        "2️⃣ **PDF tarjima:** Tayyor manga PDF faylini yuboring — pufakchalarini o‘zbek tiliga o‘girib qaytaraman.\n\n"
        "Tekshirish uchun: /test",
        parse_mode="Markdown",
    )


async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("Tekshirilmoqda...")
    try:
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=MODELS[0],
            contents="Faqat bitta so'z yoz: TAYYOR",
        )
        await msg.edit_text(
            f"✅ Versiya: MangaUz v3.1 (To'liq tozalash + Katta komiks shrift)\n"
            f"✅ Gemini API: Ishlayapti ({MODELS[0]}) -> {(resp.text or '').strip()}\n"
            f"✅ Komiks shrift: {'Yuklangan' if HAS_COMIC_FONT else 'Zaxira shrift'}"
        )
    except Exception as e:
        await msg.edit_text(f"❌ Gemini API xatosi:\n{str(e)[:300]}")


async def handle_search_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = (update.message.text or "").strip()
    if not query or query.startswith("/"):
        return

    status = await update.message.reply_text(f"🔎 «{query}» qidirilmoqda...")
    results = await asyncio.to_thread(search_manga_unified, query)

    if not results:
        await status.edit_text(
            f"😔 «{query}» bo‘yicha natija topilmadi.\n"
            "Boshqa nom bilan yozib ko‘ring (masalan: `Solo Leveling` yoki `One Punch Man`).",
            parse_mode="Markdown",
        )
        return

    buttons = []
    for item in results:
        label = f"📖 {item['title']} ({item['year']})"
        buttons.append([InlineKeyboardButton(label[:58], callback_data=f"manga:{item['id']}")])

    await status.edit_text(
        f"✅ «{query}» bo‘yicha {len(results)} ta natija topildi. Tanlang:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cq = update.callback_query
    await cq.answer()
    data = cq.data or ""

    if data.startswith("manga:"):
        manga_id = data.split(":", 1)[1]
        info = SEARCH_CACHE.get(manga_id, {"title": "Manga", "desc": "", "year": "—"})
        chapters, total = await asyncio.to_thread(get_manga_chapters, manga_id, 0)

        if not chapters:
            await cq.message.reply_text("😔 Bu asarning ochiq boblari topilmadi.")
            return

        buttons = []
        row = []
        for ch in chapters:
            btn_text = f"{ch['chapter']}-bob ({ch['lang']})"
            row.append(InlineKeyboardButton(btn_text, callback_data=f"ch:{ch['id']}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        if total > 12:
            buttons.append([InlineKeyboardButton("Keyingi boblar ➡️", callback_data=f"page:{manga_id}:12")])

        caption = (
            f"📖 **{info['title']}** ({info['year']})\n\n"
            f"{info['desc']}\n\n"
            "👇 Tarjima qilib PDF olish uchun bobni tanlang:"
        )
        if info.get("cover"):
            try:
                await cq.message.reply_photo(
                    photo=info["cover"],
                    caption=caption[:1000],
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup(buttons),
                )
                return
            except Exception:
                pass
        await cq.message.reply_text(
            caption[:4000],
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )

    elif data.startswith("page:"):
        _, manga_id, offset_str = data.split(":")
        offset = int(offset_str)
        chapters, total = await asyncio.to_thread(get_manga_chapters, manga_id, offset)
        if not chapters:
            await cq.answer("Boshqa boblar yo‘q", show_alert=True)
            return

        buttons = []
        row = []
        for ch in chapters:
            btn_text = f"{ch['chapter']}-bob ({ch['lang']})"
            row.append(InlineKeyboardButton(btn_text, callback_data=f"ch:{ch['id']}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        nav = []
        if offset >= 12:
            nav.append(InlineKeyboardButton("⬅️ Oldingi", callback_data=f"page:{manga_id}:{offset - 12}"))
        if offset + 12 < total:
            nav.append(InlineKeyboardButton("Keyingi ➡️", callback_data=f"page:{manga_id}:{offset + 12}"))
        if nav:
            buttons.append(nav)

        await cq.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(buttons))

    elif data.startswith("ch:"):
        chapter_id = data.split(":", 1)[1]
        ch_info = CHAPTER_CACHE.get(chapter_id)
        if not ch_info:
            await cq.message.reply_text("Sessiya eskirgan, asar nomini qayta qidiring.")
            return

        title_full = f"{ch_info['manga_title']} - {ch_info['chapter']}-bob (Ozbekcha)"
        status_msg = await cq.message.reply_text(f"📥 **{title_full}** sahifalari yuklanmoqda...", parse_mode="Markdown")

        try:
            images = await asyncio.to_thread(download_chapter_images, chapter_id)
        except Exception as e:
            await status_msg.edit_text(f"❌ Bob rasmlarini yuklashda xato: {e}")
            return

        if not images:
            await status_msg.edit_text("❌ Sahifalar topilmadi.")
            return

        loop = asyncio.get_running_loop()
        last_edit = [0.0]

        async def safe_edit(text: str):
            try:
                await status_msg.edit_text(text)
            except Exception:
                pass

        def on_progress(idx: int, total: int):
            now = time.time()
            if idx == 0 or (now - last_edit[0]) >= 3.5 or idx == total - 1:
                last_edit[0] = now
                asyncio.run_coroutine_threadsafe(
                    safe_edit(f"🎨 O‘zbek tiliga tarjima qilinmoqda...\nTayyor: {idx} / {total} varoq"),
                    loop,
                )

        out_buf, total_pages, total_drawn, api_error = await asyncio.to_thread(
            images_to_translated_pdf, images, on_progress
        )
        del images
        gc.collect()

        if total_drawn == 0 and api_error:
            await safe_edit(f"⚠️ Gemini API xatosi:\n{api_error[:300]}")
            return

        await safe_edit(f"✅ Tayyor: {total_pages} / {total_pages} varoq! PDF yuborilmoqda...")
        safe_name = title_full.replace("/", "-").replace("\\", "-")[:90]
        await cq.message.reply_document(
            document=out_buf,
            filename=f"{safe_name}.pdf",
            caption=f"✅ {title_full}\nJami: {total_pages} varoq | Chizilgan pufakchalar: {total_drawn} ta",
        )
        try:
            await status_msg.delete()
        except Exception:
            pass


async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("Iltimos, PDF fayl yoki manga nomini yuboring.")
        return

    status_msg = await update.message.reply_text("📥 PDF yuklab olinmoqda...")
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        pdf_bytes = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        await status_msg.edit_text(f"Faylni yuklab olishda xato: {e}")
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

    def on_progress(idx: int, total: int):
        now = time.time()
        if idx == 0 or (now - last_edit[0]) >= 3.5 or idx == total - 1:
            last_edit[0] = now
            asyncio.run_coroutine_threadsafe(
                safe_edit(f"🎨 Tarjima qilinmoqda...\nTayyor: {idx} / {total} varoq"),
                loop,
            )

    out_buf, total_pages, total_drawn, api_error = await asyncio.to_thread(
        build_translated_pdf_from_bytes, pdf_bytes, on_progress
    )

    if total_drawn == 0 and api_error:
        await safe_edit(f"⚠️ Gemini API xatosi:\n{api_error[:300]}")
        return

    await safe_edit(f"✅ Tayyor: {total_pages} / {total_pages} varoq! Fayl yuborilmoqda...")
    await update.message.reply_document(
        document=out_buf,
        filename=f"{uz_title[:90]}.pdf",
        caption=f"✅ {uz_title}\nJami: {total_pages} varoq | Chizilgan pufakchalar: {total_drawn} ta",
    )
    try:
        await status_msg.delete()
    except Exception:
        pass


def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("test", cmd_test))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_search_text))
    logger.info("MangaUz v3.1 ishga tushdi!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
