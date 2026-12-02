import os
import io
import json
import time
import asyncio
import logging
import threading
from pathlib import Path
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


# ===================== .ENV VA TOKENLARNI YUKLASH =====================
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


# ===================== RENDER HEALTH CHECK SERVER =====================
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


# ===================== GEMINI VISION SOZLAMALARI =====================
VISION_MODEL = "gemini-3.5-flash"
client = genai.Client(api_key=GEMINI_API_KEY)

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def get_font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=max(11, size))
    return ImageFont.load_default()


def detect_and_translate_bubbles(img: Image.Image) -> list[dict]:
    prompt = """
Sen professional manga/manhwa tarjimonisan (tayper va tarjimon).
Rasmdagi FAQAT oq suhbat pufakchalari (speech bubbles) va matn qutilari ichidagi yozuvlarni top.
Tashqaridagi mayda tovush effektlariga (SFX), suv belgilariga (@...) yoki personaj kiyimidagi yozuvlarga TEGMA.

Har bir topilgan pufakcha uchun:
1. "box_2d": [ymin, xmin, ymax, xmax] — faqat oq pufakchaning ICHKI matn maydoni (0 dan 1000 gacha masshtabda). Pufakcha qora chizig'iga tegib ketmasin!
2. "uz": matnning tabiiy, jonli o'zbekcha (lotin alifbosida) tarjimasi. Barcha harflarni KATTA HARFLARDA (UPPERCASE) yoz, xuddi professional o'zbek manga tarjimalaridek (masalan: "GENERAL ARTUR, BIZ HALI HAM TAYYOR EMASMIZ!").

Agar rasmda tarjima qilinadigan pufakcha bo'lmasa, bo'sh ro'yxat [] qaytar.
Faqat toza JSON array qaytar, boshqa hech narsa yozma.
"""
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model=VISION_MODEL,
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
                return data
        except Exception as e:
            logger.error(f"Gemini Vision xatosi (urinish {attempt + 1}): {e}")
            if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                time.sleep(6 * (attempt + 1))
            else:
                break
    return []


def wrap_text_to_box(draw: ImageDraw.ImageDraw, text: str, max_w: int, max_h: int):
    words = text.split()
    if not words:
        return get_font(14), []

    start_size = max(12, min(42, int(max_h * 0.24)))
    for size in range(start_size, 10, -1):
        font = get_font(size)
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

    font = get_font(11)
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
        if bw < 20 or bh < 15:
            continue

        pad_x = max(2, int(bw * 0.04))
        pad_y = max(2, int(bh * 0.04))
        ix1, iy1 = x1 + pad_x, y1 + pad_y
        ix2, iy2 = x2 - pad_x, y2 - pad_y
        if ix2 <= ix1 or iy2 <= iy1:
            continue

        crop = out.crop((ix1, iy1, ix2, iy2))
        pixels = list(crop.getdata())
        avg_brightness = sum((r + g + b) / 3 for r, g, b in pixels) / max(1, len(pixels))
        is_dark = avg_brightness < 110
        bg_color = (15, 15, 15) if is_dark else (255, 255, 255)
        fg_color = (255, 255, 255) if is_dark else (15, 15, 15)

        radius = min(18, (ix2 - ix1) // 4, (iy2 - iy1) // 4)
        draw.rounded_rectangle([ix1, iy1, ix2, iy2], radius=radius, fill=bg_color)

        inner_w = max(16, int((ix2 - ix1) * 0.90))
        inner_h = max(14, int((iy2 - iy1) * 0.90))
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
    try:
        resp = client.models.generate_content(
            model=VISION_MODEL,
            contents=(
                f"Quyidagi manga/manhwa fayl nomini chiroyli o'zbek tiliga tarjima qil "
                f"(masalan: 'One Punch-Man 1-bob (Ozbekcha)'). Faqat tayyor nomni yoz: {base}"
            ),
        )
        clean = (resp.text or "").strip().replace("/", "-").replace("\\", "-")
        if clean:
            return clean[:90]
    except Exception:
        pass
    return f"{base} (Ozbekcha)"


# ===================== TELEGRAM HANDLERLAR =====================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Assalomu alaykum! Manga / Manhwa PDF faylini yuboring.\n"
        "Men har bir sahifadagi suhbat pufakchalarini o'zbek tiliga tarjima qilib, "
        "rasmlarini buzmasdan tayyor PDF qilib qaytaraman!"
    )


async def handle_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".pdf"):
        await update.message.reply_text("Iltimos, faqat PDF formatidagi manga fayl yuboring.")
        return

    status_msg = await update.message.reply_text("PDF yuklab olinmoqda...")

    tg_file = await context.bot.get_file(doc.file_id)
    pdf_bytes = await tg_file.download_as_bytearray()

    src_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total_pages = len(src_doc)
    out_doc = fitz.open()

    uz_title = await asyncio.to_thread(translate_title_uz, doc.file_name)
    last_edit = 0.0

    for idx in range(total_pages):
        now = time.time()
        if idx == 0 or (now - last_edit) >= 3.0 or idx == total_pages - 1:
            try:
                await status_msg.edit_text(
                    f"Tarjima qilinmoqda...\nTayyor: {idx} / {total_pages} varoq"
                )
                last_edit = now
            except Exception:
                pass

        page = src_doc[idx]
        pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
        img = Image.open(io.BytesIO(pix.tobytes("png")))

        bubbles = await asyncio.to_thread(detect_and_translate_bubbles, img)
        logger.info(f"{idx+1}-sahifa: {len(bubbles)} ta pufakcha topildi")
        translated_img = await asyncio.to_thread(render_translated_page, img, bubbles)

        img_buf = io.BytesIO()
        translated_img.save(img_buf, format="JPEG", quality=88, optimize=True)
        img_bytes = img_buf.getvalue()

        new_page = out_doc.new_page(width=page.rect.width, height=page.rect.height)
        new_page.insert_image(new_page.rect, stream=img_bytes)

    out_buf = io.BytesIO()
    out_doc.save(out_buf, garbage=4, deflate=True)
    out_buf.seek(0)
    src_doc.close()
    out_doc.close()

    await status_msg.edit_text(f"Tayyor: {total_pages} / {total_pages} varoq! Fayl yuborilmoqda...")

    out_filename = f"{uz_title}.pdf"
    await update.message.reply_document(
        document=out_buf,
        filename=out_filename,
        caption=f"✅ {uz_title}\nJami: {total_pages} varoq",
    )
    try:
        await status_msg.delete()
    except Exception:
        pass


def main():
    threading.Thread(target=run_web, daemon=True).start()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.Document.PDF, handle_pdf))
    logger.info("MangaUz bot ishga tushdi!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
