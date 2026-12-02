import asyncio
import concurrent.futures
import io
import json
import os
import re
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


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

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("XATO: BOT_TOKEN topilmadi!")
if not GEMINI_API_KEY:
    raise RuntimeError("XATO: GEMINI_API_KEY topilmadi!")

ai_client = genai.Client(api_key=GEMINI_API_KEY)

MANGADEX_API = "https://api.mangadex.org"
HTTP_HEADERS = {"User-Agent": "MangaUzBot/5.0 (Turbo 10s UZ Translator & HQ Search)"}

MANGA_CACHE: dict[str, dict] = {}
CHAPTER_CACHE: dict[str, dict] = {}

WELCOME_TEXT = (
    "✨⛩️ **MangaUz — Turbo Qidiruv va O‘zbekcha AI Tarjimon** ⛩️✨\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "📌 **Bot nima qiladi?**\n"
    "1️⃣ **Tezkor O‘zbekcha Tarjima (10–15 soniyada):**\n"
    "   Istalgan **Manga, Manhwa (koreys), Manhua (xitoy) yoki Komiks** faylini (**PDF, ZIP/CBZ yoki rasm**) shu chatga tashlang — barcha sahifalarni **faqat o‘zbek tiliga** soniyalar ichida tarjima qilib qaytaraman!\n"
    "2️⃣ **Nomi bilan qidirish (UZ / RU / EN):**\n"
    "   Asar nomini yozing — **o‘zbekcha va asl nomini**, qaysi tillarda chiqqanini va nechta bob borligini ko‘rsatib, eng sifatli PDF qilib beraman!\n\n"
    "⚡ **Foydalanish:**\n"
    "• 📄 **Tarjima qilish uchun:** Fayl yoki rasm tashlang\n"
    "• 🔎 **Topish uchun:** Manga / Manhwa / Komiks nomini yozing\n\n"
    "🌸 **Qani, tarjima qilmoqchi bo‘lgan faylingizni tashlang yoki nom yozing!**"
)


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip()
    return cleaned[:60] or "MangaUz_fayl"


def _get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


FONT_HEADER = _get_font(26)
FONT_BODY = _get_font(23)


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    for raw_para in (text or "Matn topilmadi.").splitlines():
        para = raw_para.strip()
        if not para:
            lines.append("")
            continue
        words = para.split(" ")
        current = ""
        for w in words:
            test = f"{current} {w}".strip()
            bbox = draw.textbbox((0, 0), test, font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                current = test
            else:
                if current:
                    lines.append(current)
                current = w
        if current:
            lines.append(current)
    return lines


def _render_translation_page(page_num: int, total: int, translated_text: str) -> Image.Image:
    width, height = 960, 1360
    img = Image.new("RGB", (width, height), color=(250, 248, 242))
    draw = ImageDraw.Draw(img)

    draw.rectangle([0, 0, width, 76], fill=(25, 28, 40))
    draw.text(
        (36, 22),
        f"MangaUz  |  {page_num} / {total}-sahifa (O‘zbekcha)",
        fill=(255, 218, 110),
        font=FONT_HEADER,
    )

    margin_x = 42
    max_width = width - (margin_x * 2)
    wrapped = _wrap_text(draw, translated_text, FONT_BODY, max_width)

    y = 108
    for line in wrapped:
        if y > height - 65:
            draw.text((margin_x, height - 45), "... (davomi bor)", fill=(120, 120, 120), font=FONT_BODY)
            break
        if line == "":
            y += 16
            continue
        draw.text((margin_x, y), line, fill=(22, 24, 30), font=FONT_BODY)
        y += 34

    return img


def _build_pdf_chunks(images: list[Image.Image], base_name: str, max_bytes: int = 47 * 1024 * 1024) -> list[tuple[bytes, str]]:
    if not images:
        return []
    rgb_all = [im.convert("RGB") for im in images]
    full_buf = io.BytesIO()
    rgb_all[0].save(full_buf, format="PDF", save_all=True, append_images=rgb_all[1:])
    full_data = full_buf.getvalue()

    if len(full_data) <= max_bytes or len(rgb_all) <= 1:
        return [(full_data, f"{base_name}.pdf")]

    chunks: list[tuple[bytes, str]] = []
    step = 45
    part_num = 1
    for i in range(0, len(rgb_all), step):
        part_imgs = rgb_all[i : i + step]
        buf = io.BytesIO()
        part_imgs[0].save(buf, format="PDF", save_all=True, append_images=part_imgs[1:])
        chunks.append((buf.getvalue(), f"{base_name}_{part_num}-qism.pdf"))
        part_num += 1
    return chunks


def _compress_for_fast_ai(raw_bytes: bytes) -> tuple[bytes, str]:
    try:
        im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        w, h = im.size
        if w > 1100:
            new_h = int(h * (1100 / w))
            im = im.resize((1100, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return raw_bytes, "image/jpeg"


def _translate_single_page_sync(args: tuple[int, bytes, str]) -> tuple[int, str]:
    page_num, img_bytes, mime = args
    prompt = (
        f"Bu manga, koreys manhwasi, xitoy manhuasi yoki komiksning {page_num}-sahifasi. "
        "Sahifadagi barcha dialoglar, fikr bulutlari, sarlavhalar va tovush effektlarini "
        "o‘qish tartibida o‘qi va FAQAT tabiiy, ravon O‘ZBEK tiliga tarjima qil. "
        "Boshqa tilda izoh yoki kirish so‘zi yozma — faqat o‘zbekcha tarjima matnini chiqar. "
        "Matn bo‘lmasa: 'Matn yo‘q (rasmli sahifa).' deb yoz."
    )

    if mime == "text/plain":
        raw_text = img_bytes.decode("utf-8", errors="ignore").strip()
        contents = [f"Quyidagi sahifa matnini tabiiy o‘zbek tiliga tarjima qil:\n\n{raw_text}"]
    else:
        fast_bytes, fast_mime = _compress_for_fast_ai(img_bytes)
        contents = [types.Part.from_bytes(data=fast_bytes, mime_type=fast_mime), prompt]

    last_err = ""
    for attempt in range(4):
        try:
            response = ai_client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=types.GenerateContentConfig(temperature=0.3),
            )
            text = (response.text or "").strip()
            return page_num, (text if text else "Matn topilmadi.")
        except Exception as e:
            last_err = str(e)
            if "429" in last_err or "RESOURCE_EXHAUSTED" in last_err:
                time.sleep(3 * (attempt + 1))
                continue
            time.sleep(1)
    return page_num, f"Sahifani o‘qishda xatolik: {last_err[:100]}"


def _split_tall_webtoon_if_needed(raw_bytes: bytes, mime: str) -> list[tuple[bytes, str]]:
    if mime == "text/plain":
        return [(raw_bytes, mime)]
    try:
        im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        w, h = im.size
        if h <= w * 3.0:
            return [(raw_bytes, mime)]
        slice_h = max(int(w * 2.2), 1700)
        parts: list[tuple[bytes, str]] = []
        top = 0
        while top < h:
            bottom = min(top + slice_h, h)
            crop = im.crop((0, top, w, bottom))
            buf = io.BytesIO()
            crop.save(buf, format="JPEG", quality=82)
            parts.append((buf.getvalue(), "image/jpeg"))
            if bottom == h:
                break
            top = bottom - 120
        return parts
    except Exception:
        return [(raw_bytes, mime)]


def _extract_pages_sync(file_bytes: bytes, filename: str) -> list[tuple[bytes, str]]:
    name_low = (filename or "").lower()
    raw_pages: list[tuple[bytes, str]] = []

    if name_low.endswith(".pdf") or file_bytes[:4] == b"%PDF":
        reader = PdfReader(io.BytesIO(file_bytes))
        for page in reader.pages:
            page_images = list(page.images)
            if page_images:
                biggest = max(page_images, key=lambda im_file: len(im_file.data))
                raw_pages.append((biggest.data, "image/jpeg"))
            else:
                txt = (page.extract_text() or "").strip()
                if txt:
                    raw_pages.append((txt.encode("utf-8"), "text/plain"))
    elif name_low.endswith((".zip", ".cbz")) or file_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            names = sorted(
                n
                for n in zf.namelist()
                if not n.endswith("/") and n.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
            )
            for n in names:
                raw = zf.read(n)
                ext = Path(n).suffix.lower().lstrip(".")
                mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext or 'png'}"
                raw_pages.append((raw, mime))
    else:
        ext = Path(name_low).suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext or 'jpeg'}"
        raw_pages.append((file_bytes, mime))

    final_pages: list[tuple[bytes, str]] = []
    for p_bytes, p_mime in raw_pages:
        final_pages.extend(_split_tall_webtoon_if_needed(p_bytes, p_mime))
    return final_pages


def _resolve_search_variants_sync(user_query: str) -> dict:
    prompt = (
        f"Manga/manhwa/komiks qidiruvi: '{user_query}'. Faqat JSON qaytar:\n"
        '{"uz_title": "O‘zbekcha nomi", "en_query": "Inglizcha nomi", "ru_query": "Ruscha nomi"}'
    )
    try:
        resp = ai_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
        )
        raw = (resp.text or "").strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            return {
                "uz_title": (data.get("uz_title") or user_query).strip(),
                "en_query": (data.get("en_query") or user_query).strip(),
                "ru_query": (data.get("ru_query") or user_query).strip(),
            }
    except Exception:
        pass
    return {"uz_title": user_query, "en_query": user_query, "ru_query": user_query}


def _translate_titles_to_uz_sync(titles: list[str]) -> list[str]:
    if not titles:
        return []
    prompt = (
        "Quyidagi manga/manhwa/komiks nomlarini tabiiy o‘zbek tiliga o‘gir. "
        "Faqat har birini yangi qatorda, tartib raqamisiz yoz:\n" + "\n".join(titles)
    )
    try:
        resp = ai_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
        )
        lines = [ln.strip() for ln in (resp.text or "").splitlines() if ln.strip()]
        if len(lines) == len(titles):
            return lines
    except Exception:
        pass
    return titles


def _smart_search_titles_sync(user_query: str) -> list[dict]:
    variants = _resolve_search_variants_sync(user_query)
    search_terms = []
    for term in (user_query, variants["en_query"], variants["ru_query"]):
        if term and term.lower() not in [t.lower() for t in search_terms]:
            search_terms.append(term)

    seen_ids: set[str] = set()
    raw_items: list[dict] = []

    for term in search_terms:
        try:
            resp = requests.get(
                f"{MANGADEX_API}/manga",
                params={"title": term, "limit": 6, "order[relevance]": "desc"},
                headers=HTTP_HEADERS,
                timeout=12,
            )
            resp.raise_for_status()
            for item in resp.json().get("data", []):
                mid = item["id"]
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                attrs = item.get("attributes", {})
                titles = attrs.get("title", {})
                alt_titles = attrs.get("altTitles", [])

                en_name = (
                    titles.get("en")
                    or titles.get("ja-ro")
                    or titles.get("ko-ro")
                    or next(iter(titles.values()), "Nomsiz")
                )
                ru_name = titles.get("ru") or ""
                if not ru_name:
                    for alt in alt_titles:
                        if "ru" in alt:
                            ru_name = alt["ru"]
                            break

                langs = [lg.upper() for lg in (attrs.get("availableTranslatedLanguages") or []) if lg]
                orig_lang = (attrs.get("originalLanguage") or "").upper()
                kind = {
                    "JA": "Manga",
                    "KO": "Manhwa",
                    "ZH": "Manhua",
                    "ZH-HK": "Manhua",
                }.get(orig_lang, "Komiks")

                chap_count = 0
                try:
                    c_resp = requests.get(
                        f"{MANGADEX_API}/manga/{mid}/feed",
                        params={"limit": 1, "translatedLanguage[]": ["uz", "ru", "en", "ja", "ko", "zh"]},
                        headers=HTTP_HEADERS,
                        timeout=6,
                    )
                    if c_resp.ok:
                        chap_count = c_resp.json().get("total", 0)
                except Exception:
                    pass

                raw_items.append(
                    {
                        "full_id": mid,
                        "en_title": en_name,
                        "ru_title": ru_name,
                        "kind": kind,
                        "langs": langs,
                        "chap_count": chap_count,
                    }
                )
        except Exception:
            continue

    raw_items.sort(key=lambda x: x["chap_count"], reverse=True)
    top_items = raw_items[:8]
    uz_names = _translate_titles_to_uz_sync([it["en_title"] for it in top_items])

    final_results: list[dict] = []
    for it, uz_name in zip(top_items, uz_names):
        short_id = it["full_id"][:12]
        info = {
            "full_id": it["full_id"],
            "uz_title": uz_name,
            "en_title": it["en_title"],
            "ru_title": it["ru_title"],
            "kind": it["kind"],
            "langs": it["langs"],
            "chap_count": it["chap_count"],
        }
        MANGA_CACHE[short_id] = info
        final_results.append({"short_id": short_id, **info})
    return final_results


def _get_chapters_sync(full_manga_id: str, mg_info: dict, offset: int = 0) -> tuple[list[dict], int]:
    limit = 10
    resp = requests.get(
        f"{MANGADEX_API}/manga/{full_manga_id}/feed",
        params={
            "limit": limit,
            "offset": offset,
            "order[chapter]": "asc",
            "translatedLanguage[]": ["uz", "ru", "en", "ja", "ko", "zh"],
        },
        headers=HTTP_HEADERS,
        timeout=12,
    )
    resp.raise_for_status()
    payload = resp.json()
    total = payload.get("total", 0)

    chapters = []
    for ch in payload.get("data", []):
        attrs = ch.get("attributes", {})
        if attrs.get("externalUrl"):
            continue
        chap_num = attrs.get("chapter") or "?"
        lang = (attrs.get("translatedLanguage") or "").upper()
        pages_cnt = attrs.get("pages") or 0
        ch_title = attrs.get("title") or ""
        label = f"{chap_num}-bob [{lang}] ({pages_cnt} varoq) {ch_title}".strip()

        short_ch = ch["id"][:12]
        CHAPTER_CACHE[short_ch] = {
            "full_id": ch["id"],
            "uz_title": mg_info["uz_title"],
            "orig_title": mg_info["ru_title"] or mg_info["en_title"],
            "chap_num": chap_num,
            "lang": lang,
        }
        chapters.append({"short_id": short_ch, "label": label[:48]})
    return chapters, total


def _download_chapter_hq_chunks_sync(ch_info: dict) -> tuple[list[tuple[bytes, str]], int]:
    full_ch_id = ch_info["full_id"]
    meta = requests.get(
        f"{MANGADEX_API}/at-home/server/{full_ch_id}",
        headers=HTTP_HEADERS,
        timeout=12,
    )
    meta.raise_for_status()
    data = meta.json()
    base_url = data["baseUrl"]
    ch_hash = data["chapter"]["hash"]
    files = data["chapter"].get("data") or data["chapter"].get("dataSaver") or []
    folder = "data" if data["chapter"].get("data") else "data-saver"

    if not files:
        raise RuntimeError("Bu bobda yuklab olinadigan sahifalar topilmadi.")

    def _fetch_img(fname: str) -> Image.Image:
        url = f"{base_url}/{folder}/{ch_hash}/{fname}"
        r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        return Image.open(io.BytesIO(r.content)).convert("RGB")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        imgs = list(pool.map(_fetch_img, files))

    clean_title = _safe_filename(ch_info["uz_title"])
    base_name = f"{clean_title}_{ch_info['chap_num']}-bob_{ch_info['lang']}_HQ"
    chunks = _build_pdf_chunks(imgs, base_name)
    return chunks, len(imgs)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(WELCOME_TEXT, parse_mode="Markdown")


async def handle_search_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.text:
        return
    query = msg.text.strip()
    if len(query) < 2:
        await msg.reply_text("🔎 Qidirish uchun kamida 2 ta harf yozing.")
        return

    wait_msg = await msg.reply_text(
        f"🔎 **{query}** bo‘yicha qidirilmoqda...",
        parse_mode="Markdown",
    )
    try:
        items = await asyncio.to_thread(_smart_search_titles_sync, query)
        if not items:
            await wait_msg.edit_text("❌ Hech narsa topilmadi. Boshqa nom yozib ko‘ring.")
            return

        lines = ["📚 **Topilgan eng sifatli natijalar:**\n"]
        buttons = []
        for idx, it in enumerate(items, start=1):
            langs_str = ", ".join(it["langs"][:6]) if it["langs"] else "Noma'lum"
            orig_display = it["ru_title"] if it["ru_title"] else it["en_title"]
            lines.append(
                f"{idx}. 🇺🇿 **{it['uz_title']}** ({it['kind']})\n"
                f"   🌐 Asl/Rus nomi: *{orig_display}*\n"
                f"   📖 Mavjud tillar: `{langs_str}` | Jami bob: **{it['chap_count']} ta**\n"
            )
            btn_label = f"{idx}. [{it['kind']}] {it['uz_title'][:28]} ({it['chap_count']} bob)"
            buttons.append([InlineKeyboardButton(btn_label, callback_data=f"mg:{it['short_id']}:0")])

        await wait_msg.edit_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown",
        )
    except Exception as e:
        await wait_msg.edit_text(f"❌ Qidiruvda xatolik yuz berdi: {e}")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()

    parts = query.data.split(":")
    action = parts[0]

    if action == "mg":
        short_mg_id = parts[1]
        offset = int(parts[2]) if len(parts) > 2 else 0
        mg_info = MANGA_CACHE.get(short_mg_id)
        if not mg_info:
            await query.edit_message_text("⚠️ Eski qidiruv ma’lumoti eskirgan. Nomini qayta yozib qidiring.")
            return

        await query.edit_message_text(f"📖 **{mg_info['uz_title']}** boblari yuklanmoqda...", parse_mode="Markdown")
        try:
            chapters, total = await asyncio.to_thread(_get_chapters_sync, mg_info["full_id"], mg_info, offset)
            if not chapters:
                await query.edit_message_text("❌ Bu asarning ochiq boblari topilmadi. Boshqa variantni tanlang.")
                return

            buttons = [
                [InlineKeyboardButton(f"📥 {ch['label']}", callback_data=f"ch:{ch['short_id']}")]
                for ch in chapters
            ]
            nav_row = []
            if offset >= 10:
                nav_row.append(InlineKeyboardButton("⬅️ Oldingi", callback_data=f"mg:{short_mg_id}:{offset - 10}"))
            if offset + 10 < total:
                nav_row.append(InlineKeyboardButton("Keyingi ➡️", callback_data=f"mg:{short_mg_id}:{offset + 10}"))
            if nav_row:
                buttons.append(nav_row)

            orig_display = mg_info["ru_title"] or mg_info["en_title"]
            await query.edit_message_text(
                f"📑 🇺🇿 **{mg_info['uz_title']}** ({mg_info['kind']})\n"
                f"🌐 Asl/Rus nomi: *{orig_display}*\n"
                f"📊 Jami mavjud boblar: **{total} ta**\n\n"
                "Yuqori sifatda yuklash uchun bobni tanlang:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="Markdown",
            )
        except Exception as e:
            await query.edit_message_text(f"❌ Boblarni yuklashda xatolik: {e}")

    elif action == "ch":
        short_ch_id = parts[1]
        ch_info = CHAPTER_CACHE.get(short_ch_id)
        if not ch_info:
            await query.edit_message_text("⚠️ Bob havolasi eskirgan. Qaytadan bobni tanlang.")
            return

        await query.edit_message_text("⚡ Sahifalar tezkor yuklanib PDF qilinmoqda...")
        try:
            chunks, page_count = await asyncio.to_thread(_download_chapter_hq_chunks_sync, ch_info)
            if query.message:
                for idx, (pdf_bytes, fname) in enumerate(chunks, start=1):
                    cap = (
                        f"✅ 🇺🇿 **{ch_info['uz_title']}** ({ch_info['orig_title']})\n"
                        f"📖 **{ch_info['chap_num']}-bob** [{ch_info['lang']}] — **{page_count} varoq**\n"
                        "🌸 Endi shu PDF faylni botga qayta tashlang — **o‘zbek tiliga** tarjima qilib beraman!"
                        if idx == len(chunks)
                        else f"📄 {idx}/{len(chunks)}-qism yuklandi..."
                    )
                    await query.message.reply_document(
                        document=io.BytesIO(pdf_bytes),
                        filename=fname,
                        caption=cap,
                        parse_mode="Markdown",
                    )
            await query.delete_message()
        except Exception as e:
            await query.edit_message_text(f"❌ Yuklab olishda xatolik: {e}")


async def _translate_with_progress(pages: list[tuple[bytes, str]], status_msg) -> list[str]:
    total = len(pages)
    results_map: dict[int, str] = {}
    completed = 0
    last_edit = 0.0
    loop = asyncio.get_running_loop()

    await status_msg.edit_text(
        f"⚡ **O‘zbekcha tarjima boshlandi!**\n"
        f"📊 Tayyor: **0 / {total}** varoq (0%)",
        parse_mode="Markdown",
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        future_to_idx = {
            loop.run_in_executor(pool, _translate_single_page_sync, (idx, p_bytes, p_mime)): idx
            for idx, (p_bytes, p_mime) in enumerate(pages, start=1)
        }
        for coro in asyncio.as_completed(future_to_idx):
            page_num, translated_text = await coro
            results_map[page_num] = translated_text
            completed += 1
            now = time.time()
            if completed == total or (now - last_edit) >= 1.5:
                last_edit = now
                pct = int((completed / total) * 100)
                try:
                    await status_msg.edit_text(
                        f"⚡ **O‘zbek tiliga tarjima qilinmoqda...**\n"
                        f"📊 Tayyor: **{completed} / {total}** varoq (**{pct}%**)",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass

    return [results_map[i] for i in range(1, total + 1)]


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return

    t0 = time.time()
    file_bytes: bytes | None = None
    filename = "sahifa.jpg"

    if msg.photo:
        photo = msg.photo[-1]
        tg_file = await photo.get_file()
        file_bytes = bytes(await tg_file.download_as_bytearray())
        filename = f"{photo.file_unique_id}.jpg"
    elif msg.document:
        doc = msg.document
        if doc.file_size and doc.file_size > 50 * 1024 * 1024:
            await msg.reply_text("⚠️ 50 MB gacha fayl qabul qilinadi. Kichikroq qism tashlang.")
            return
        tg_file = await doc.get_file()
        file_bytes = bytes(await tg_file.download_as_bytearray())
        filename = doc.file_name or f"{doc.file_unique_id}.bin"

    if not file_bytes:
        await msg.reply_text("📎 Iltimos, Manga, Manhwa, Manhua yoki Komiks faylini (PDF, ZIP/CBZ yoki rasm) tashlang.")
        return

    status_msg = await msg.reply_text("📂 Fayl o‘qilmoqda, sahifalar ajratilyapti...")
    try:
        pages = await asyncio.to_thread(_extract_pages_sync, file_bytes, filename)
        if not pages:
            await status_msg.edit_text("❌ Fayl ichidan sahifa topilmadi.")
            return

        total = len(pages)
        translated_list = await _translate_with_progress(pages, status_msg)

        await status_msg.edit_text(
            f"📄 **{total} / {total}** varoq tarjima qilindi!\n"
            f"📦 Endi o‘zbekcha PDF fayl yig‘ilmoqda...",
            parse_mode="Markdown",
        )

        rendered_images = [
            _render_translation_page(idx, total, txt)
            for idx, txt in enumerate(translated_list, start=1)
        ]

        base_out = f"{_safe_filename(Path(filename).stem)}_UZ"
        pdf_chunks = await asyncio.to_thread(_build_pdf_chunks, rendered_images, base_out)
        elapsed = round(time.time() - t0, 1)

        for idx, (pdf_bytes, out_name) in enumerate(pdf_chunks, start=1):
            cap = (
                f"✅ **O‘zbekcha tarjima tayyor!**\n"
                f"📄 Jami: **{total}** varoq | ⚡ Vaqt: **{elapsed} soniya**"
                if idx == len(pdf_chunks)
                else f"📖 Tarjima PDF ({idx}/{len(pdf_chunks)}-qism)"
            )
            await msg.reply_document(
                document=io.BytesIO(pdf_bytes),
                filename=out_name,
                caption=cap,
                parse_mode="Markdown",
            )

        if total <= 5:
            for idx, im in enumerate(rendered_images, start=1):
                img_buf = io.BytesIO()
                im.save(img_buf, format="PNG")
                img_buf.seek(0)
                await msg.reply_photo(photo=img_buf, caption=f"📖 {idx}-sahifa (O‘zbekcha)")

        try:
            await status_msg.delete()
        except Exception:
            pass
    except Exception as e:
        await status_msg.edit_text(f"❌ Tarjima jarayonida xatolik yuz berdi: {e}")


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"MangaUz Bot is alive!")

    def log_message(self, format, *args):
        return


def _start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main() -> None:
    _start_health_server()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, handle_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_search_text))
    print("✅ MangaUz Turbo Bot (10-15s UZ Tarjima + UZ/RU/EN Qidiruv) ishga tushdi!")
    app.run_polling()


if __name__ == "__main__":
    main()
