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
VISION_MODEL = "gemini-3-flash"

MANGADEX_API = "https://api.mangadex.org"
HTTP_HEADERS = {"User-Agent": "MangaUzBot/7.0 (Full Uzbek Visual & Filename Translator)"}

MANGA_CACHE: dict[str, dict] = {}
CHAPTER_CACHE: dict[str, dict] = {}

WELCOME_TEXT = (
    "✨⛩️ **MangaUz — Butkul O‘zbekcha AI Manga Tarjimon** ⛩️✨\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "📌 **Bot nima qiladi?**\n"
    "1️⃣ **Rasm ichida va fayl nomida 100% o‘zbekcha tarjima:**\n"
    "   Manga, Manhwa yoki Komiks (**PDF, ZIP/CBZ yoki rasm**) tashlang — **rasmlari o‘z joyida qoladi**, barcha yozuvlar **o‘zbek tiliga** o‘giriladi va fayl nomi ham **butkul o‘zbekcha** qilib qaytariladi!\n"
    "2️⃣ **Nomi bilan qidirish (UZ / RU / EN):**\n"
    "   Asar nomini yozing — **o‘zbekcha va asl nomini**, qaysi tillarda chiqqanini ko‘rsatib, sifatli PDF qilib beraman!\n\n"
    "🌸 **Fayl tashlang yoki manga nomini yozing!**"
)


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip()
    return cleaned[:70] or "MangaUz_O‘zbekcha"


def _translate_filename_to_uz_sync(raw_stem: str) -> str:
    prompt = (
        f"Quyidagi manga/komiks fayl nomini butkul sof O‘ZBEK tiliga tarjima qil va chiroyli ko‘rinishga keltir "
        f"(masalan: 'One Punch-Man_1-bob_RU_HQ' -> 'Bir Zarbali Odam — 1-bob (O‘zbekcha)'). "
        f"Ichida RU, EN, HQ kabi xorijiy qisqartmalar qolmasin. Faqat tayyor o‘zbekcha fayl nomini yoz (kengaytmasiz):\n{raw_stem}"
    )
    try:
        resp = ai_client.models.generate_content(model=VISION_MODEL, contents=prompt)
        uz_name = (resp.text or "").strip().splitlines()[0].strip(" \"'`")
        if uz_name:
            return _safe_filename(uz_name)
    except Exception:
        pass
    cleaned = re.sub(r"_(RU|EN|JP|KO|ZH|HQ|LQ)", "", raw_stem, flags=re.IGNORECASE)
    return _safe_filename(f"{cleaned} (O‘zbekcha)")


def _get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=max(11, size))
            except Exception:
                pass
    return ImageFont.load_default()


def _build_pdf_chunks(images: list[Image.Image], base_name: str, max_bytes: int = 47 * 1024 * 1024) -> list[tuple[bytes, str]]:
    if not images:
        return []
    rgb_all = [im.convert("RGB") for im in images]
    full_buf = io.BytesIO()
    rgb_all[0].save(full_buf, format="PDF", save_all=True, append_images=rgb_all[1:], quality=85)
    full_data = full_buf.getvalue()

    if len(full_data) <= max_bytes or len(rgb_all) <= 1:
        return [(full_data, f"{base_name}.pdf")]

    chunks: list[tuple[bytes, str]] = []
    step = 40
    part_num = 1
    for i in range(0, len(rgb_all), step):
        part_imgs = rgb_all[i : i + step]
        buf = io.BytesIO()
        part_imgs[0].save(buf, format="PDF", save_all=True, append_images=part_imgs[1:], quality=85)
        chunks.append((buf.getvalue(), f"{base_name}_{part_num}-qism.pdf"))
        part_num += 1
    return chunks


def _wrap_in_box(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = ""
    for w in words:
        test = f"{cur} {w}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if (bbox[2] - bbox[0]) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _draw_uzbek_bubbles(orig_im: Image.Image, bubbles: list[dict]) -> Image.Image:
    im = orig_im.convert("RGB").copy()
    w, h = im.size
    draw = ImageDraw.Draw(im)

    for b in bubbles:
        uz = (b.get("uz") or "").strip()
        box = b.get("box")
        if not uz or not isinstance(box, list) or len(box) != 4:
            continue
        try:
            ymin, xmin, ymax, xmax = [float(v) for v in box]
        except Exception:
            continue

        x1 = max(0, int((xmin / 1000.0) * w))
        y1 = max(0, int((ymin / 1000.0) * h))
        x2 = min(w, int((xmax / 1000.0) * w))
        y2 = min(h, int((ymax / 1000.0) * h))

        bw = x2 - x1
        bh = y2 - y1
        if bw < 20 or bh < 14:
            continue

        pad_x = max(2, int(bw * 0.04))
        pad_y = max(2, int(bh * 0.04))
        draw.rounded_rectangle(
            [x1 - pad_x, y1 - pad_y, x2 + pad_x, y2 + pad_y],
            radius=min(18, bw // 4, bh // 4),
            fill=(255, 255, 255),
        )

        chosen_font = _get_font(12)
        chosen_lines = [uz]
        for fsize in range(min(30, max(12, bh // 3)), 10, -2):
            fnt = _get_font(fsize)
            lines = _wrap_in_box(draw, uz, fnt, max(20, bw - 6))
            line_h = fsize + 3
            if len(lines) * line_h <= bh + 4:
                chosen_font = fnt
                chosen_lines = lines
                break
        else:
            chosen_font = _get_font(11)
            chosen_lines = _wrap_in_box(draw, uz, chosen_font, max(20, bw - 4))

        line_h = getattr(chosen_font, "size", 12) + 3
        total_text_h = len(chosen_lines) * line_h
        cur_y = y1 + max(0, (bh - total_text_h) // 2)

        for ln in chosen_lines:
            if cur_y + line_h > y2 + 6:
                break
            lb = draw.textbbox((0, 0), ln, font=chosen_font)
            lw = lb[2] - lb[0]
            cur_x = x1 + max(0, (bw - lw) // 2)
            draw.text((cur_x, cur_y), ln, fill=(15, 15, 18), font=chosen_font)
            cur_y += line_h

    return im


def _translate_image_in_place_sync(args: tuple[int, bytes, str]) -> tuple[int, Image.Image]:
    page_num, img_bytes, mime = args

    if mime == "text/plain":
        raw_text = img_bytes.decode("utf-8", errors="ignore").strip()
        im = Image.new("RGB", (900, 1280), color=(252, 250, 245))
        draw = ImageDraw.Draw(im)
        fnt = _get_font(22)
        y = 50
        for ln in _wrap_in_box(draw, raw_text, fnt, 800):
            draw.text((50, y), ln, fill=(20, 20, 20), font=fnt)
            y += 30
        return page_num, im

    orig_im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = orig_im.size
    send_im = orig_im
    if w > 1200:
        send_im = orig_im.resize((1200, int(h * (1200 / w))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    send_im.save(buf, format="JPEG", quality=85)
    fast_bytes = buf.getvalue()

    prompt = (
        "Sen professional manga/manhwa tarjimonisan. Rasmdagi BARCHA dialog pufakchalari, "
        "fikr bulutlari, muqova sarlavhalari va yozuvlarni top. Har bir yozuvning 0 dan 1000 gacha "
        "koordinatasini [ymin, xmin, ymax, xmax] ko'rinishida aniq belgilab, ichidagi matnni "
        "TABIIY va TO'LIQ O'ZBEK TILIGA tarjima qil (ruscha yoki inglizcha so'z umuman qolmasin!). "
        "Faqat quyidagi JSON ro'yxatni qaytar, boshqa hech narsa yozma:\n"
        '[{"box": [ymin, xmin, ymax, xmax], "uz": "O\'zbekcha tarjima"}]'
    )

    for attempt in range(4):
        try:
            response = ai_client.models.generate_content(
                model=VISION_MODEL,
                contents=[types.Part.from_bytes(data=fast_bytes, mime_type="image/jpeg"), prompt],
                config=types.GenerateContentConfig(temperature=0.2),
            )
            raw = (response.text or "").strip()
            match = re.search(r"\[.*\]", raw, re.DOTALL)
            if match:
                bubbles = json.loads(match.group(0))
                if isinstance(bubbles, list) and bubbles:
                    return page_num, _draw_uzbek_bubbles(orig_im, bubbles)
            return page_num, orig_im
        except Exception as e:
            err = str(e)
            if "429" in err or "RESOURCE_EXHAUSTED" in err:
                time.sleep(6 * (attempt + 1))
                continue
            time.sleep(2)

    return page_num, orig_im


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
                raw_pages.append((raw, "image/jpeg"))
    else:
        raw_pages.append((file_bytes, "image/jpeg"))

    return raw_pages


def _resolve_search_variants_sync(user_query: str) -> dict:
    prompt = (
        f"Manga/manhwa/komiks qidiruvi: '{user_query}'. Faqat JSON qaytar:\n"
        '{"uz_title": "O‘zbekcha nomi", "en_query": "Inglizcha nomi", "ru_query": "Ruscha nomi"}'
    )
    try:
        resp = ai_client.models.generate_content(model=VISION_MODEL, contents=prompt)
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
        resp = ai_client.models.generate_content(model=VISION_MODEL, contents=prompt)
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

    wait_msg = await msg.reply_text(f"🔎 **{query}** bo‘yicha qidirilmoqda...", parse_mode="Markdown")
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
                        "🌸 Endi shu PDF faylni botga qayta tashlang — **rasmlarning o‘ziga o‘zbekcha yozib** beraman!"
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


async def _translate_visual_with_progress(pages: list[tuple[bytes, str]], status_msg) -> list[Image.Image]:
    total = len(pages)
    results_map: dict[int, Image.Image] = {}
    completed = 0
    last_edit = 0.0
    loop = asyncio.get_running_loop()

    await status_msg.edit_text(
        f"🎨 **Rasmlarning o‘ziga o‘zbekcha yozish boshlandi!**\n"
        f"📊 Tayyor: **0 / {total}** varoq (0%)",
        parse_mode="Markdown",
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        future_to_idx = {
            loop.run_in_executor(pool, _translate_image_in_place_sync, (idx, p_bytes, p_mime)): idx
            for idx, (p_bytes, p_mime) in enumerate(pages, start=1)
        }
        for coro in asyncio.as_completed(future_to_idx):
            page_num, edited_img = await coro
            results_map[page_num] = edited_img
            completed += 1
            now = time.time()
            if completed == total or (now - last_edit) >= 2.0:
                last_edit = now
                pct = int((completed / total) * 100)
                try:
                    await status_msg.edit_text(
                        f"🎨 **Rasmlar ichidagi matn o‘zbekchaga o‘girilmoqda...**\n"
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
        filename = "Manga_Sahifa.jpg"
    elif msg.document:
        doc = msg.document
        if doc.file_size and doc.file_size > 50 * 1024 * 1024:
            await msg.reply_text("⚠️ 50 MB gacha fayl qabul qilinadi. Kichikroq qism tashlang.")
            return
        tg_file = await doc.get_file()
        file_bytes = bytes(await tg_file.download_as_bytearray())
        filename = doc.file_name or "Manga_Fayl.bin"

    if not file_bytes:
        await msg.reply_text("📎 Manga, Manhwa yoki Komiks faylini (PDF, ZIP/CBZ yoki rasm) tashlang.")
        return

    status_msg = await msg.reply_text("📂 Fayl o‘qilmoqda, rasmlar ajratilyapti...")
    try:
        pages = await asyncio.to_thread(_extract_pages_sync, file_bytes, filename)
        if not pages:
            await status_msg.edit_text("❌ Fayl ichidan sahifa topilmadi.")
            return

        total = len(pages)
        uz_base_name = await asyncio.to_thread(_translate_filename_to_uz_sync, Path(filename).stem)
        edited_images = await _translate_visual_with_progress(pages, status_msg)

        await status_msg.edit_text(
            f"📄 **{total} / {total}** varoq tayyor bo‘ldi!\n"
            f"📦 **{uz_base_name}.pdf** yig‘ilmoqda...",
            parse_mode="Markdown",
        )

        pdf_chunks = await asyncio.to_thread(_build_pdf_chunks, edited_images, uz_base_name)
        elapsed = round(time.time() - t0, 1)

        for idx, (pdf_bytes, out_name) in enumerate(pdf_chunks, start=1):
            cap = (
                f"✅ **Butkul o‘zbekcha manga tayyor!**\n"
                f"📚 **{uz_base_name}**\n"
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

        if total <= 3:
            for idx, im in enumerate(edited_images, start=1):
                img_buf = io.BytesIO()
                im.save(img_buf, format="JPEG", quality=90)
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
    print("✅ MangaUz Full Uzbek Visual Bot ishga tushdi!")
    app.run_polling()


if __name__ == "__main__":
    main()
