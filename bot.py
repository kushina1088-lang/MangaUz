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
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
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

MAX_PAGES = 50
MAX_PDF_BYTES = 20 * 1024 * 1024
CHAPTER_PAGE_SIZE = 20
MAX_SEARCH_CACHE = 500
MAX_CHAPTER_CACHE = 1000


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
        self.wfile.write(b"MangaUz v5.5 RAM-Safe 50-Page Bot is Live!")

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
    sz = max(8, size)
    if HAS_COMIC_FONT:
        try:
            return ImageFont.truetype(str(COMIC_FONT_PATH), size=sz)
        except Exception:
            pass
    for path in FALLBACK_FONTS:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=sz)
    return ImageFont.load_default()


# ===================== 4. GEMINI + MANGADEX =====================
MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
]
client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(timeout=25_000),
)

MANGADEX_API = "https://api.mangadex.org"
HTTP_HEADERS = {"User-Agent": "MangaUzBot/5.5"}

SEARCH_CACHE: OrderedDict[str, dict] = OrderedDict()
CHAPTER_CACHE: OrderedDict[str, dict] = OrderedDict()


def cache_put(cache: OrderedDict[str, dict], key: str, value: dict, limit: int) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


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


class TitleTranslation(BaseModel):
    id: str
    uz_title: str = Field(description="Asarning o'zbek tilidagi (lotin alifbosi) tabiiy nomi")


def _generate_with_fallback(contents, config=None):
    last_err = None
    for model_name in MODELS:
        try:
            return client.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            ), model_name
        except Exception as e:
            last_err = e
            err_s = str(e)
            logger.warning(f"Model {model_name} xato berdi: {err_s[:140]}")
            if any(code in err_s for code in ("429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND", "503")):
                continue
            time.sleep(0.25)
    raise last_err


def get_search_variants(user_query: str) -> list[str]:
    base = user_query.strip()
    uz_markers = ("o'", "g'", "o‘", "g‘", "daraja", "yolg", "ko'tar", "ko‘tar", "jang", "sehr", "qahramon")
    needs_ai = any(m in base.lower() for m in uz_markers)

    variants = [base]
    if needs_ai:
        try:
            resp, _ = _generate_with_fallback(
                contents=(
                    f"Manga/manhwa/manhua nomi: '{base}'. "
                    "Rasmiy inglizcha va ruscha nomlarini JSON array qilib ber (masalan: [\"Solo Leveling\", \"Поднятие уровня в одиночку\"])."
                ),
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=list[str],
                    temperature=0.0,
                ),
            )
            arr = json.loads((resp.text or "[]").strip())
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, str) and item.strip() and item.strip() not in variants:
                        variants.append(item.strip())
        except Exception as e:
            logger.warning(f"Qidiruv varianti xatosi: {e}")

    return variants[:3]


def _fetch_mangadex_query(q: str) -> list[dict]:
    try:
        r = requests.get(
            f"{MANGADEX_API}/manga",
            params={
                "title": q,
                "limit": 8,
                "includes[]": ["cover_art"],
                "contentRating[]": ["safe"],
                "order[relevance]": "desc",
            },
            headers=HTTP_HEADERS,
            timeout=6,
        )
        if r.status_code != 200:
            return []
        return r.json().get("data", [])
    except Exception as e:
        logger.warning(f"MangaDex so'rov xatosi ({q}): {e}")
        return []


def translate_titles_fast(items: list[dict]) -> None:
    if not items:
        return
    payload = [{"id": it["id"], "title": it["title"]} for it in items]
    prompt = (
        "Quyidagi manga/manhwa/manhua nomlarini o'zbek tiliga (lotin alifbosi, O' va G' bilan) tabiiy tarjima qil.\n"
        "Masalan: 'Solo Leveling' -> 'Yolg‘izlikda daraja ko‘tarish', "
        "'The Beginning After The End' -> 'Oxiridan keyingi boshlanish', "
        "'One Punch Man' -> 'Bir zarbali odam'.\n"
        f"{json.dumps(payload, ensure_ascii=False)}"
    )
    try:
        resp, _ = _generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=list[TitleTranslation],
                temperature=0.1,
            ),
        )
        translated = json.loads((resp.text or "[]").strip())
        by_id = {x["id"]: x["uz_title"] for x in translated if isinstance(x, dict) and x.get("id") and x.get("uz_title")}
        for it in items:
            if it["id"] in by_id:
                it["uz_title"] = by_id[it["id"]].strip()
                cache_put(SEARCH_CACHE, it["id"], it, MAX_SEARCH_CACHE)
    except Exception as e:
        logger.warning(f"Sarlavhalar tarjimasi xatosi: {e}")


def translate_single_description(desc: str) -> str:
    if not desc.strip():
        return ""
    try:
        resp, _ = _generate_with_fallback(
            contents=f"Quyidagi qisqa manga tavsifini o'zbek tiliga (lotin alifbosi) tabiiy tarjima qil:\n{desc[:320]}",
            config=types.GenerateContentConfig(temperature=0.2),
        )
        return (resp.text or desc).strip()
    except Exception:
        return desc


def search_manga_unified(user_query: str) -> list[dict]:
    variants = get_search_variants(user_query)
    seen_ids = set()
    raw_items = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(_fetch_mangadex_query, q) for q in variants]
        for fut in as_completed(futures):
            for item in fut.result():
                mid = item["id"]
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                raw_items.append(item)

    raw_items.sort(
        key=lambda x: len(x.get("attributes", {}).get("availableTranslatedLanguages") or []),
        reverse=True,
    )

    results = []
    for item in raw_items[:8]:
        mid = item["id"]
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
            "uz_title": title,
            "desc": desc[:320],
            "uz_desc": "",
            "year": year,
            "cover": cover_url,
        }
        cache_put(SEARCH_CACHE, mid, entry, MAX_SEARCH_CACHE)
        results.append(entry)

    translate_titles_fast(results)
    return results


def get_manga_chapters(manga_id: str, offset: int = 0) -> tuple[list[dict], int]:
    for langs in (["ru", "en", "ja"], ["en", "ru"], ["ja"], None):
        try:
            params = {
                "order[chapter]": "desc",
                "limit": CHAPTER_PAGE_SIZE,
                "offset": offset,
                "contentRating[]": ["safe"],
                "includeExternalUrl": 0,
            }
            if langs:
                params["translatedLanguage[]"] = langs

            r = requests.get(
                f"{MANGADEX_API}/manga/{manga_id}/feed",
                params=params,
                headers=HTTP_HEADERS,
                timeout=7,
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
                if attrs.get("externalUrl"):
                    continue
                ch_num = attrs.get("chapter") or "0"
                lang = attrs.get("translatedLanguage") or "raw"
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
                    "manga_title": manga_info.get("uz_title") or manga_info.get("title", "Manga"),
                    "chapter": ch_num,
                    "lang": lang.upper(),
                    "pages": pages_cnt,
                }
                cache_put(CHAPTER_CACHE, cid, info, MAX_CHAPTER_CACHE)
                chapters.append(info)
                if len(chapters) >= CHAPTER_PAGE_SIZE:
                    break
            if chapters:
                return chapters, total
        except Exception as e:
            logger.error(f"Boblar ro'yxati xatosi: {e}")
    return [], 0


def get_chapter_page_urls(chapter_id: str) -> list[str]:
    r = requests.get(
        f"{MANGADEX_API}/at-home/server/{chapter_id}",
        headers=HTTP_HEADERS,
        timeout=10,
    )
    r.raise_for_status()
    data = r.json()
    base_url = data["baseUrl"]
    ch_hash = data["chapter"]["hash"]
    files = data["chapter"].get("dataSaver") or data["chapter"].get("data") or []
    folder = "data-saver" if data["chapter"].get("dataSaver") else "data"
    return [f"{base_url}/{folder}/{ch_hash}/{fname}" for fname in files]


# ===================== 5. TEZKOR 2-BOSQICHLI AI TAHLIL =====================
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


def detect_and_translate_bubbles(img: Image.Image) -> tuple[list[dict], str | None]:
    prompt = (
        "Sen professional manga/manhwa/manhua tarjimonisan. Sahifadagi HAR BIR matn blokini chuqur tahlil qil.\n"
        "VAZIFA:\n"
        "1. Sahifadagi BARCHA tarjima qilinishi kerak bo'lgan yozuvlarni top: suhbat pufakchalari, fikr bulutlari, "
        "hikoyachi ramkalari, televizor/ekran yozuvlari, sarlavha va oxirgi kredit yozuvlari (ruscha, inglizcha, yaponcha, koreyscha, xitoycha).\n"
        "2. FAQAT kiyimdagi printlarga (masalan 'SCHOOL CHILD') va fonga chizilgan sof yaponcha tovush ierogliflariga tegma! "
        "Lekin ruscha/inglizcha qichqiriqlar ('ВУУХ', 'КШШШШ!', 'БУУМ!', 'ИПАААААТЬ!') bo'lsa ularni ham ALBATTA tarjima qil.\n"
        "3. Har bir pufakcha uchun 2 xil koordinata ber (0..1000):\n"
        "   - (ymin, xmin, ymax, xmax): butun pufakcha/ramkaning ichki chegarasi;\n"
        "   - (tymin, txmin, tymax, txmax): o'sha pufakcha ichidagi ESKI HARFLAR egallab turgan aniq to'rtburchak hudud (barcha qatorlarni to'liq qamrab olsin!).\n"
        "4. Bitta pufakcha ichidagi barcha qatorlarni BITTA yagona ob'ekt qilib ber (aslo bitta pufakchani 2 ga bo'lma!).\n"
        "5. 'uz' maydoniga o'zbek tilidagi jonli, adabiy va bexato tarjimani KATTA HARFLARDA (O' va G' bilan) yoz."
    )
    last_err = None
    for model_name in MODELS:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[img, prompt],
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
                    coords = [max(0, min(1000, value)) for value in
                              (ymin, xmin, ymax, xmax, tymin, txmin, tymax, txmax)]
                    ymin, xmin, ymax, xmax, tymin, txmin, tymax, txmax = coords
                    if ymin > ymax:
                        ymin, ymax = ymax, ymin
                    if xmin > xmax:
                        xmin, xmax = xmax, xmin
                    if tymin > tymax:
                        tymin, tymax = tymax, tymin
                    if txmin > txmax:
                        txmin, txmax = txmax, txmin
                    tymin = max(ymin, tymin)
                    txmin = max(xmin, txmin)
                    tymax = min(ymax, tymax)
                    txmax = min(xmax, txmax)
                    if uz and (ymax - ymin) >= 6 and (xmax - xmin) >= 6:
                        valid.append({
                            "ymin": ymin, "xmin": xmin, "ymax": ymax, "xmax": xmax,
                            "tymin": tymin, "txmin": txmin, "tymax": tymax, "txmax": txmax,
                            "uz": uz,
                        })
                return _merge_overlapping_bubbles(valid), None
        except Exception as e:
            last_err = str(e)
            logger.error(f"Gemini ({model_name}) xatosi: {e}")
            continue
    return [], last_err


# ===================== 6. TEZKOR TOZALASH VA PROPORSIONAL JOYLASH =====================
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

    for size in range(start_size, 7, -1):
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

    font = get_font(8)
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
        # Matn oynasini pufakcha chegarasidan chiqarmang.
        box = (
            max(bx1_r, min(bx2_r, box[0])),
            max(by1_r, min(by2_r, box[1])),
            max(bx1_r, min(bx2_r, box[2])),
            max(by1_r, min(by2_r, box[3])),
        )
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            continue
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

        # Shaffof qatlam matnni pufakcha tashqarisiga chizilishidan saqlaydi.
        bubble_w, bubble_h = max(1, bx2 - bx1), max(1, by2 - by1)
        text_layer = Image.new("RGBA", (bubble_w, bubble_h), (0, 0, 0, 0))
        layer_draw = ImageDraw.Draw(text_layer)
        local_y = (bubble_h - total_h) // 2
        for ln in lines:
            tb = layer_draw.textbbox((0, 0), ln, font=font)
            lw = tb[2] - tb[0]
            local_x = (bubble_w - lw) // 2
            layer_draw.text((local_x, local_y), ln, fill=fg_color + (255,), font=font)
            local_y += line_h
        img.paste(text_layer, (bx1, by1), text_layer)
        del text_layer

        drawn_count += 1

    return drawn_count


def normalize_image_memory_safe(img: Image.Image, max_w: int = 680, max_h: int = 2400) -> Image.Image:
    w, h = img.size
    scale = 1.0
    if w > max_w:
        scale = min(scale, max_w / float(w))
    if h > max_h:
        scale = min(scale, max_h / float(h))
    if scale < 1.0:
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.BILINEAR)
    return img


def _download_one_url(url: str) -> bytes | None:
    try:
        ir = requests.get(url, headers=HTTP_HEADERS, timeout=12)
        if ir.status_code == 200:
            return ir.content
    except Exception:
        pass
    return None


def urls_to_translated_pdf_disk(urls: list[str], progress_cb) -> tuple[str | None, int, int, str | None]:
    total_pages = len(urls)
    work_dir = tempfile.mkdtemp(prefix="mangauz_ch_")
    pdf_path = os.path.join(work_dir, "result.pdf")
    out_doc = fitz.open()
    total_drawn = 0
    api_error = None
    processed = 0

    try:
        for i, url in enumerate(urls):
            progress_cb(i, total_pages)
            raw_bytes = _download_one_url(url)
            if not raw_bytes:
                raise RuntimeError(f"{i + 1}/{total_pages}-sahifa yuklanmadi; to‘liq PDF tayyorlab bo‘lmadi.")

            im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            del raw_bytes
            im = normalize_image_memory_safe(im, max_w=680)

            bubbles, err = detect_and_translate_bubbles(im)
            if err and not bubbles:
                api_error = err

            drawn = render_translated_page(im, bubbles)
            total_drawn += drawn
            w, h = im.size

            img_buf = io.BytesIO()
            im.save(img_buf, format="JPEG", quality=82)
            img_bytes = img_buf.getvalue()

            new_page = out_doc.new_page(width=w, height=h)
            new_page.insert_image(new_page.rect, stream=img_bytes)
            processed += 1

            del im, img_buf, img_bytes, bubbles
            gc.collect()

        if processed == 0:
            out_doc.close()
            shutil.rmtree(work_dir, ignore_errors=True)
            return None, 0, 0, api_error or "Sahifalarni yuklab bo'lmadi."

        out_doc.save(pdf_path, garbage=3, deflate=True)
        out_doc.close()
        gc.collect()
        return pdf_path, processed, total_drawn, api_error
    except Exception as e:
        try:
            out_doc.close()
        except Exception:
            pass
        shutil.rmtree(work_dir, ignore_errors=True)
        raise e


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

    try:
        for i in range(total_pages):
            progress_cb(i, total_pages)
            page = src_doc[i]
            pw, ph = page.rect.width, page.rect.height
            zoom = min(1.0, 680.0 / max(1.0, pw))
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            im = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
            del pix
            im = normalize_image_memory_safe(im, max_w=680)

            bubbles, err = detect_and_translate_bubbles(im)
            if err and not bubbles:
                api_error = err

            drawn = render_translated_page(im, bubbles)
            total_drawn += drawn

            img_buf = io.BytesIO()
            im.save(img_buf, format="JPEG", quality=82)
            img_bytes = img_buf.getvalue()

            new_page = out_doc.new_page(width=pw, height=ph)
            new_page.insert_image(new_page.rect, stream=img_bytes)

            del im, img_buf, img_bytes, bubbles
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


# ===================== 7. TELEGRAM HANDLERLAR =====================
WELCOME_TEXT = (
    "👋✨ **Assalomu alaykum! MangaUz v5.5 AI tarjimon botiga xush kelibsiz!** 🚀📚\n\n"
    "🤖 **Men nima qila olaman?**\n\n"
    "1️⃣ 🔎 **Istalgan Manga, Manhwa va Manhua qidirish:**\n"
    "   • Botga asar nomini yozing (🇺🇿 o‘zbekcha, 🇷🇺 ruscha yoki 🇬🇧 inglizcha — farqi yo‘q!).\n"
    "   • Men sizga asarning **asl nomi** bilan birga **🇺🇿 O‘zbekcha nomini** va mazmunini ko‘rsataman.\n"
    "   • Kerakli bobni tanlasangiz, barcha pufakchalarni o‘zbek tiliga o‘girib, tayyor **📄 PDF kitob** qilib beraman!\n\n"
    f"2️⃣ 📂 **Tayyor PDF fayllarni o‘zbekchaga tarjima qilish ({MAX_PAGES} varoqgacha):**\n"
    "   • Qo‘lingizda ruscha, inglizcha, yaponcha, koreyscha yoki xitoycha manga/manhwa **PDF fayli** bormi?\n"
    "   • Shunchaki shu chatga PDF faylni tashlang — men har bir varoqdagi eski yozuvlarni izsiz tozalab, o‘rniga komiks shriftda **🇺🇿 O‘zbekcha tarjimasini** yozib qaytaraman! 🎨✨\n\n"
    "3️⃣ 🌍 **Barcha tillarni qo‘llab-quvvatlash:**\n"
    "   • 🇯🇵 Yapon (Manga) • 🇰🇷 Koreys (Manhwa) • 🇨🇳 Xitoy (Manhua) • 🇷🇺 Rus • 🇬🇧 Ingliz\n\n"
    "⚙️ Tizim holatini tekshirish uchun: /test\n"
    "❓ Batafsil qo‘llanma uchun: /help"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(WELCOME_TEXT, parse_mode="Markdown")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"📘 **MangaUz v5.5 — Foydalanish bo‘yicha qo‘llanma ({MAX_PAGES} varoqgacha)** 🧭\n\n"
        "🔹 **1-usul: Nom bo‘yicha qidirish** 🔍\n"
        "Chatga istagan asar nomini yozing. Bot ro‘yxat chiqaradi ➡️ asarni bosing ➡️ bobni tanlang ➡️ o‘zbekcha PDF tayyor bo‘ladi! ⏳📥\n\n"
        "🔹 **2-usul: PDF fayl yuborish** 📎\n"
        f"Agar tarjima qilishga ruxsatingiz bor PDF bo‘lsa ({MAX_PAGES} varoqgacha), botga yuboring — "
        "u mavjud sahifalarni o‘zbekchaga tarjima qiladi. Natijani tekshirib chiqing. 🔄📄\n\n"
        "✨ **Xususiyatlar:**\n"
        "• Eski matnlar pufakcha ichidan 100% izsiz o‘chiriladi 🧹\n"
        "• Kiyim va fon yozuvlariga tegilmaydi 👕🚫\n"
        "• Eski matn o‘lchamiga proporsional chiroyli komiks shrift ishlatiladi 🔠",
        parse_mode="Markdown",
    )


async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⏳ Tizim tekshirilmoqda...")
    try:
        resp, active_model = await asyncio.to_thread(
            _generate_with_fallback,
            "Faqat bitta so'z yoz: TAYYOR",
            None,
        )
        await msg.edit_text(
            f"✅ Versiya: MangaUz v5.5 (RAM-Safe + {MAX_PAGES} varoqgacha)\n"
            f"✅ Faol Gemini model: {active_model} -> {(resp.text or '').strip()} 🚀\n"
            f"✅ Komiks shrift: {'Yuklangan 🎨' if HAS_COMIC_FONT else 'Zaxira shrift'}"
        )
    except Exception as e:
        await msg.edit_text(
            f"❌ Gemini API so‘rovi bajarilmadi.\n"
            f"Xato: {str(e)[:220]}"
        )


async def handle_search_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = (update.message.text or "").strip()
    if not query or query.startswith("/"):
        return

    status = await update.message.reply_text(f"🔎 «{query}» bo‘yicha qidirilmoqda... ⚡")
    try:
        results = await asyncio.to_thread(search_manga_unified, query)
    except Exception as e:
        await status.edit_text(f"❌ Qidiruvda xato yuz berdi: {str(e)[:200]}")
        return

    if not results:
        await status.edit_text(
            f"😔 «{query}» bo‘yicha natija topilmadi.\n"
            "💡 Boshqa nom bilan yozib ko‘ring yoki tayyor PDF faylini yuboring! 📄"
        )
        return

    buttons = []
    for item in results:
        orig = item["title"]
        uz = item.get("uz_title") or orig
        if uz.lower() != orig.lower():
            label = f"📖 {orig} — {uz} ({item['year']})"
        else:
            label = f"📖 {orig} ({item['year']})"
        buttons.append([InlineKeyboardButton(label[:60], callback_data=f"manga:{item['id']}")])

    await status.edit_text(
        f"✅ «{query}» bo‘yicha {len(results)} ta natija topildi! Keraklisini tanlang 👇:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cq = update.callback_query
    await cq.answer()
    data = cq.data or ""

    if data.startswith("manga:"):
        manga_id = data.split(":", 1)[1]
        info = SEARCH_CACHE.get(manga_id, {"title": "Manga", "uz_title": "Manga", "desc": "", "uz_desc": "", "year": "—"})

        chapters, total = await asyncio.to_thread(get_manga_chapters, manga_id, 0)
        orig_title = info.get("title", "Manga")
        uz_title = info.get("uz_title") or orig_title

        if not info.get("uz_desc") and info.get("desc"):
            info["uz_desc"] = await asyncio.to_thread(translate_single_description, info["desc"])
            cache_put(SEARCH_CACHE, manga_id, info, MAX_SEARCH_CACHE)
        uz_desc = info.get("uz_desc") or info.get("desc") or ""

        if not chapters:
            await cq.message.reply_text(
                f"😔 {orig_title} (🇺🇿 {uz_title}) uchun bazada ochiq boblar yo‘q (mualliflik huquqi sababli yopilgan).\n\n"
                "💡 Ro‘yxatdagi boshqa variantini tanlang yoki ushbu bobning PDF faylini shu yerga tashlang — "
                "men uni darrov o‘zbekchaga o‘girib beraman! 📄✨"
            )
            return

        buttons = []
        row = []
        for ch in chapters:
            btn_text = f"📄 {ch['chapter']}-bob ({ch['lang']})"
            row.append(InlineKeyboardButton(btn_text, callback_data=f"ch:{ch['id']}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        if total > CHAPTER_PAGE_SIZE:
            buttons.append([InlineKeyboardButton("Keyingi boblar ➡️", callback_data=f"page:{manga_id}:{CHAPTER_PAGE_SIZE}")])

        caption = (
            f"📖 Asl nomi: {orig_title} ({info['year']})\n"
            f"🇺🇿 O‘zbekcha nomi: {uz_title}\n\n"
            f"📝 {uz_desc}\n\n"
            "👇 Tarjima qilib PDF olish uchun bobni tanlang:"
        )
        if info.get("cover"):
            try:
                await cq.message.reply_photo(
                    photo=info["cover"],
                    caption=caption[:1000],
                    reply_markup=InlineKeyboardMarkup(buttons),
                )
                return
            except Exception:
                pass
        await cq.message.reply_text(
            caption[:4000],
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
            btn_text = f"📄 {ch['chapter']}-bob ({ch['lang']})"
            row.append(InlineKeyboardButton(btn_text, callback_data=f"ch:{ch['id']}"))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        nav = []
        if offset >= CHAPTER_PAGE_SIZE:
            nav.append(InlineKeyboardButton("⬅️ Oldingi", callback_data=f"page:{manga_id}:{offset - CHAPTER_PAGE_SIZE}"))
        if offset + CHAPTER_PAGE_SIZE < total:
            nav.append(InlineKeyboardButton("Keyingi ➡️", callback_data=f"page:{manga_id}:{offset + CHAPTER_PAGE_SIZE}"))
        if nav:
            buttons.append(nav)

        await cq.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(buttons))

    elif data.startswith("ch:"):
        chapter_id = data.split(":", 1)[1]
        ch_info = CHAPTER_CACHE.get(chapter_id)
        if not ch_info:
            await cq.message.reply_text("⏳ Sessiya eskirgan, asar nomini qayta qidiring.")
            return

        title_full = f"{ch_info['manga_title']} - {ch_info['chapter']}-bob (Ozbekcha)"
        status_msg = await cq.message.reply_text(f"📥 {title_full} sahifalari tayyorlanmoqda... ⚡")

        try:
            urls = await asyncio.to_thread(get_chapter_page_urls, chapter_id)
        except Exception as e:
            await status_msg.edit_text(f"❌ Sahifalar ro'yxatini olishda xato: {e}")
            return

        if not urls:
            await status_msg.edit_text("❌ Sahifalar topilmadi.")
            return
        if len(urls) > MAX_PAGES:
            await status_msg.edit_text(
                f"❌ Bobda {len(urls)} sahifa bor. Hozirgi limit {MAX_PAGES} sahifa; bob to‘liq tarjima qilinmaydi."
            )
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
            if idx == 0 or (now - last_edit[0]) >= 2.0 or idx == total - 1:
                last_edit[0] = now
                asyncio.run_coroutine_threadsafe(
                    safe_edit(f"🎨 O‘zbek tiliga tarjima qilinmoqda...\n📊 Tayyor: {idx + 1} / {total} varoq"),
                    loop,
                )

        pdf_path = None
        try:
            pdf_path, total_pages, total_drawn, api_error = await asyncio.to_thread(
                urls_to_translated_pdf_disk, urls, on_progress
            )
            if not pdf_path or api_error or total_drawn == 0:
                error_text = api_error or "Bob sahifalarida tarjima qilinadigan matn topilmadi."
                await safe_edit(f"⚠️ Tarjima yakunlanmadi:\n{error_text[:300]}")
                return

            await safe_edit(f"✅ Tayyor: {total_pages} / {total_pages} varoq! PDF yuborilmoqda... 📤")
            safe_name = title_full.replace("/", "-").replace("\\", "-")[:90]
            with open(pdf_path, "rb") as f:
                await cq.message.reply_document(
                    document=f,
                    filename=f"{safe_name}.pdf",
                    caption=f"✅ {title_full}\n📄 Jami: {total_pages} varoq | 💬 Tarjima qilingan pufakchalar: {total_drawn} ta",
                )
            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Bob tarjima jarayonida xato: {e}")
            await safe_edit(f"❌ Jarayonda xato yuz berdi: {str(e)[:250]}")
        finally:
            if pdf_path:
                shutil.rmtree(os.path.dirname(pdf_path), ignore_errors=True)


async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("📎 Iltimos, PDF fayl yoki manga/manhwa nomini yuboring.")
        return
    if doc.file_size is not None and doc.file_size > MAX_PDF_BYTES:
        await update.message.reply_text(
            f"❌ PDF hajmi katta. Hozirgi limit {MAX_PDF_BYTES // (1024 * 1024)} MB."
        )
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

    def on_progress(idx: int, total: int):
        now = time.time()
        if idx == 0 or (now - last_edit[0]) >= 2.0 or idx == total - 1:
            last_edit[0] = now
            asyncio.run_coroutine_threadsafe(
                safe_edit(f"🎨 O‘zbek tiliga tarjima qilinmoqda...\n📊 Tayyor: {idx + 1} / {total} varoq"),
                loop,
            )

    pdf_path = None
    try:
        pdf_path, total_pages, total_drawn, api_error = await asyncio.to_thread(
            build_translated_pdf_from_bytes, pdf_bytes, on_progress
        )
        del pdf_bytes
        gc.collect()

        if not pdf_path or api_error or total_drawn == 0:
            error_text = api_error or "PDF sahifalarida tarjima qilinadigan matn topilmadi."
            await safe_edit(f"⚠️ Tarjima yakunlanmadi:\n{error_text[:300]}")
            return

        await safe_edit(f"✅ Tayyor: {total_pages} / {total_pages} varoq! Fayl yuborilmoqda... 📤")
        with open(pdf_path, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"{uz_title[:90]}.pdf",
                caption=f"✅ {uz_title}\n📄 Jami: {total_pages} varoq | 💬 Tarjima qilingan pufakchalar: {total_drawn} ta",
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


def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("test", cmd_test))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_search_text))
    logger.info("MangaUz v5.5 ishga tushdi!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
