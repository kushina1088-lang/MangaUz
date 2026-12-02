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

import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont
from google import genai
from google.genai import types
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


# ===================== 1. TOKEN VA MUHIT SOZLAMALARI =====================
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


# ===================== 2. RENDER HEALTH CHECK SERVER =====================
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


# ===================== 3. KOMIKS SHRIFTNI YUKLASH =====================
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
        logger.warning(f"Komiks shrift yuklanmadi, zaxira shrift ishlatiladi: {e}")
        return False


HAS_COMIC_FONT = ensure_comic_font()


def get_font(size: int) -> ImageFont.FreeTypeFont:
    sz = max(10, size)
    if HAS_COMIC_FONT:
        try:
            return ImageFont.truetype(str(COMIC_FONT_PATH), size=sz)
        except Exception:
            pass
    for path in FALLBACK_FONTS:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=sz)
    return ImageFont.load_default()


# ===================== 4. GEMINI VISION TARJIMA =====================
MODELS = ["gemini-2.5-flash", "gemini-2.0-flash"]
client = genai.Client(api_key=GEMINI_API_KEY)


def detect_and_translate_bubbles(img: Image.Image) -> tuple[list[dict], str | None]:
    prompt = """
Sen professional manga/manhwa tarjimonisan (tayper va tarjimon).
Rasmdagi FAQAT suhbat pufakchalari (speech bubbles) va matn qutilari ichidagi ruscha, inglizcha yoki yaponcha yozuvlarni top.
Tashqaridagi tovush effektlariga (SFX), suv belgilariga (@...) yoki personaj kiyimidagi yozuvlarga TEGMA.

Har bir topilgan pufakcha uchun:
1. "box_2d": [ymin, xmin, ymax, xmax] — faqat matn joylashgan ICHKI hudud (0 dan 1000 gacha masshtabda). Pufakchaning qora chizig'iga tegib ketmasin!
2. "uz": matnning tabiiy, jonli o'zbekcha (lotin alifbosida) tarjimasi. Barcha harflarni KATTA HARFLARDA (UPPERCASE) yoz (masalan: "SEN O'ZI KIMSAN?"). O'zbekcha o' va g' harflarini to'g'ri yoz (O', G').

Agar rasmda tarjima qilinadigan pufakcha bo'lmasa, bo'sh ro'yxat [] qaytar.
Faqat toza JSON array qaytar, boshqa hech narsa yozma.
"""
    last_err = None
    for model_name in MODELS:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[img, prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                raw = (response.text or "").strip()
                if raw.startswith("```"):
                    raw = raw.split("```")[1]
                    if raw.startswith("json"):
                        raw = raw[4:]
                data = json.loads(raw)
                if isinstance(data, list):
                    return data, None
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


# ===================== 5. BEZAKLARNI SAQLAGAN HOLDA TOZALASH =====================
def clean_bubble_safe(img: Image.Image, ix1: int, iy1: int, ix2: int, iy2: int) -> bool:
    """
    To'rtburchak chetiga tegib turgan qora chiziqlarni (pufakcha konturi va bezaklarini)
    Flood-Fill orqali aniqlab HIMOYA QILADI, faqat ichkarida turgan matn harflarini o'chiradi.
    """
    crop = img.crop((ix1, iy1, ix2, iy2))
    w, h = crop.size
    pixels = crop.load()

    border_lums = []
    for x in range(w):
        for y in (0, h - 1):
            r, g, b = pixels[x, y]
            border_lums.append((r + g + b) / 3)
    for y in range(h):
        for x in (0, w - 1):
            r, g, b = pixels[x, y]
            border_lums.append((r + g + b) / 3)

    avg_lum = sum(border_lums) / max(1, len(border_lums))
    is_dark = avg_lum < 110
    bg_color = (15, 15, 15) if is_dark else (255, 255, 255)

    protected = [[False] * w for _ in range(h)]
    q = deque()

    def is_ink(px_x: int, px_y: int) -> bool:
        r, g, b = pixels[px_x, px_y]
        lum = (r + g + b) / 3
        return (lum > 110) if is_dark else (lum < 135)

    for x in range(w):
        for y in (0, h - 1):
            if is_ink(x, y) and not protected[y][x]:
                protected[y][x] = True
                q.append((x, y))
    for y in range(h):
        for x in (0, w - 1):
            if is_ink(x, y) and not protected[y][x]:
                protected[y][x] = True
                q.append((x, y))

    while q:
        cx, cy = q.popleft()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, ny = cx + dx, cy + dy
            if 0 <= nx < w and 0 <= ny < h and not protected[ny][nx]:
                if is_ink(nx, ny):
                    protected[ny][nx] = True
                    q.append((nx, ny))

    for y in range(h):
        for x in range(w):
            if not protected[y][x] and is_ink(x, y):
                pixels[x, y] = bg_color

    img.paste(crop, (ix1, iy1))
    return is_dark


# ===================== 6. MATNNI PUFAKCHAGA MOSLAB JOYLASHTIRISH =====================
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
        return get_font(14), []

    start_size = max(12, min(42, int(max_h * 0.25)))
    for size in range(start_size, 9, -1):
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

    font = get_font(10)
    return font, [text]


def render_translated_page(img: Image.Image, bubbles: list[dict]) -> Image.Image:
    if not bubbles:
        return img

    out = img.copy().convert("RGB")
    draw = ImageDraw.Draw(out)
    W, H = out.size

    for item in bubbles:
        box = item.get("box_2d")
        uz_text = (item.get("uz") or "").strip().upper()
        if not box or len(box) != 4 or not uz_text:
            continue

        ymin, xmin, ymax, xmax = box
        x1 = int(xmin / 1000 * W)
        y1 = int(ymin / 1000 * H)
        x2 = int(xmax / 1000 * W)
        y2 = int(ymax / 1000 * H)

        bw = x2 - x1
        bh = y2 - y1
        if bw < 18 or bh < 14:
            continue

        pad_x = max(1, int(bw * 0.02))
        pad_y = max(1, int(bh * 0.02))
        ix1, iy1 = max(0, x1 + pad_x), max(0, y1 + pad_y)
        ix2, iy2 = min(W, x2 - pad_x), min(H, y2 - pad_y)
        if ix2 <= ix1 or iy2 <= iy1:
            continue

        is_dark = clean_bubble_safe(out, ix1, iy1, ix2, iy2)
        fg_color = (255, 255, 255) if is_dark else (15, 15, 15)

        inner_w = max(14, int((ix2 - ix1) * 0.92))
        inner_h = max(12, int((iy2 - iy1) * 0.92))
        font, lines = wrap_text_to_box(draw, uz_text, inner_w, inner_h)

        line_h = int(font.size * 1.18) if hasattr(font, "size") else 14
        total_h = len(lines) * line_h
        curr_y = iy1 + ((iy2 - iy1) - total_h) // 2

        for ln in lines:
            tb = draw.textbbox((0, 0), ln, font=font)
            lw = tb[2] - tb[0]
            curr_x = ix1 + ((ix2 - ix1) - lw) // 2
            draw.text((curr_x, curr_y), ln, fill=fg_color, font=font)
            curr_y += line_h

    return out


def translate_title_uz(filename: str) -> str:
    base = os.path.splitext(filename)[0]
    for model_name in MODELS:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=(
                    f"Quyidagi manga/manhwa fayl nomini chiroyli o'zbek tiliga tarjima qil "
                    f"(masalan: 'One Punch-Man 1-bob (Ozbekcha)'). Faqat tayyor nomni yoz: {base}"
                ),
            )
            clean = (resp.text or "").strip().replace("/", "-").replace("\\", "-")
            if clean:
                return clean[:90]
        except Exception as e:
            logger.error(f"Sarlavha tarjima xatosi ({model_name}): {e}")
    return f"{base} (Ozbekcha)"


# ===================== 7. TELEGRAM HANDLERLAR =====================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! Manga / Manhwa PDF faylini yuboring.\n"
        "Men har bir sahifadagi suhbat pufakchalarini o'zbek tiliga tarjima qilib, "
        "rasmlari va bezaklarini buzmasdan tayyor PDF qilib qaytaraman!\n\n"
        "Tizim holatini tekshirish uchun: /test"
    )


async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("Tekshirilmoqda...")
    try:
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=MODELS[0],
            contents="Faqat bitta so'z yoz: TAYYOR",
        )
        reply = (resp.text or "").strip()
        await msg.edit_text(
            f"✅ Gemini API: Ishlayapti ({MODELS[0]})\n"
            f"✅ Javob: {reply}\n"
            f"✅ Komiks shrift: {'Yuklangan' if HAS_COMIC_FONT else 'Zaxira shrift'}"
        )
    except Exception as e:
        await msg.edit_text(f"❌ Gemini API xatosi:\n{str(e)[:300]}")


def build_translated_pdf_sync(pdf_bytes: bytes, progress_cb) -> tuple[io.BytesIO, int, int, str | None]:
    src_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(src_doc)
    out_doc = fitz.open()
    total_bubbles = 0
    api_error = None

    for idx in range(total_pages):
        progress_cb(idx, total_pages)
        page = src_doc[idx]
        pix = page.get_pixmap(matrix=fitz.Matrix(1.4, 1.4), alpha=False)
        img = Image.open(io.BytesIO(pix.tobytes("png")))

        bubbles, err = detect_and_translate_bubbles(img)
        if err and not bubbles:
            api_error = err
        total_bubbles += len(bubbles)
        logger.info(f"{idx+1}-sahifa: {len(bubbles)} ta pufakcha topildi")

        translated_img = render_translated_page(img, bubbles)

        img_buf = io.BytesIO()
        translated_img.save(img_buf, format="JPEG", quality=88, optimize=True)
        img_bytes = img_buf.getvalue()

        new_page = out_doc.new_page(width=page.rect.width, height=page.rect.height)
        new_page.insert_image(new_page.rect, stream=img_bytes)

        del img, translated_img, img_buf, img_bytes
        gc.collect()
        time.sleep(0.5)

    out_buf = io.BytesIO()
    out_doc.save(out_buf, garbage=4, deflate=True)
    out_buf.seek(0)
    src_doc.close()
    out_doc.close()
    gc.collect()
    return out_buf, total_pages, total_bubbles, api_error


async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("Iltimos, faqat PDF formatidagi manga fayl yuboring.")
        return

    status_msg = await update.message.reply_text("PDF yuklab olinmoqda...")

    try:
        tg_file = await context.bot.get_file(doc.file_id)
        pdf_bytes = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        await status_msg.edit_text(f"Faylni yuklab olishda xato: {e}")
        return

    uz_title = await asyncio.to_thread(translate_title_uz, doc.file_name)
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
                safe_edit(f"Tarjima qilinmoqda...\nTayyor: {idx} / {total} varoq"),
                loop,
            )

    out_buf, total_pages, total_bubbles, api_error = await asyncio.to_thread(
        build_translated_pdf_sync, pdf_bytes, on_progress
    )

    if total_bubbles == 0 and api_error:
        await safe_edit(
            f"⚠️ Gemini API xatosi tufayli tarjima amalga oshmadi:\n{api_error[:300]}"
        )
        return

    await safe_edit(f"Tayyor: {total_pages} / {total_pages} varoq! Fayl yuborilmoqda...")

    out_filename = f"{uz_title}.pdf"
    await update.message.reply_document(
        document=out_buf,
        filename=out_filename,
        caption=(
            f"✅ {uz_title}\n"
            f"Jami: {total_pages} varoq | Tarjima qilingan pufakchalar: {total_bubbles} ta"
        ),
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
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf))
    logger.info("MangaUz bot ishga tushdi!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
