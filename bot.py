"""
Tezkor OAK e'lonlar — oak.uz saytidagi dissertatsiya himoyasi e'lonlarini
avtomatik ravishda Telegram kanalga joylovchi bot.

Muhit o'zgaruvchilari (environment variables):
  BOT_TOKEN       — @BotFather bergan token (majburiy)
  CHANNEL_ID      — kanal: "@tezkoroakelonlar" yoki "-100..." (majburiy)
  STATE_FILE      — yuborilgan e'lonlar ro'yxati saqlanadigan fayl (default: state.json)
  FIRST_RUN_POST  — birinchi ishga tushganda nechta oxirgi e'lonni yuborish (default: 3)
  LOOP_INTERVAL   — 0 bo'lsa bir marta ishlaydi (GitHub Actions uchun),
                    masalan 600 bo'lsa har 10 daqiqada tekshiradi (VPS uchun)
"""

import copy
import html
import json
import logging
import os
import re
import subprocess
import hashlib
import socket
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
FIRST_RUN_POST = int(os.environ.get("FIRST_RUN_POST", "3"))
LOOP_INTERVAL = int(os.environ.get("LOOP_INTERVAL", "0"))
# Imzo (post oxiri, rasm, PDF): kanal manzilidan olinadi — kanal nomi o'zgarsa, imzo ham o'zi o'zgaradi
_sig = re.search(r"@\w+", os.environ.get("CHANNEL_SIGNATURE", ""))
CHANNEL_SIGNATURE = CHANNEL_ID.strip() if CHANNEL_ID.strip().startswith("@") else (_sig.group(0) if _sig else "")

BASE = "https://oak.uz"
SOURCES = {
    "/page/8": "Himoya haqidagi e’lonlar",
    "/page/31": "Mustaqil ilmiy kengash",
}
MAX_PAGES = 3          # oddiy tekshiruvda har bir bo'limdan nechta sahifa ko'riladi
START_DATE = os.environ.get("START_DATE", "01.09.2026")   # OAK: shu sanadan boshlab barcha e'lonlar chiqadi
UZA_START_DATE = os.environ.get("UZA_START_DATE", "01.10.2026")   # UzA: shu sanadan boshlab
# QAT'IY QOIDA: e'lon sanasi bugundan MAX_AGE_DAYS kundan eski bo'lsa, kanalga hech qachon chiqmaydi
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "2"))


def age_start(base: date | None) -> date:
    """E'lon chiqishi mumkin bo'lgan eng eski sana: boshlanish sanasi va "MAX_AGE_DAYS kun" qoidasidan kechrog'i."""
    return max(base or date(2000, 1, 1), today_uz() - timedelta(days=MAX_AGE_DAYS))
DEEP_DAYS = int(os.environ.get("DEEP_DAYS", "14"))        # soatlik chuqur tekshiruv necha kun orqaga qaraydi
DEEP_MAX_PAGES = 200                                       # chuqur tekshiruvda sahifalar chegarasi
FULL_MAX_PAGES = 600                                       # to'liq tekshiruvda (/tekshir) sahifalar chegarasi
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "40"))
SILENT_AFTER_DAYS = 3  # shundan eski e'lonlar ovozsiz (bildirishnomasiz) yuboriladi
# Xotira: chiqarilgan e'lonlar "raqam → sana" ko'rinishida saqlanadi. Sanasi chegaradan (bugun − KEEP_DAYS) eski
# yozuvlar har safar avtomatik o'chiriladi — chegara har kuni o'zi suriladi va xotira hech qachon to'lib qolmaydi.
# KEEP_DAYS = MAX_AGE_DAYS: xotiradan o'chgan e'lon e'lon qilinish muddatidan ham o'tgan bo'ladi — qayta chiqa olmaydi
# (xotiradagi sana e'lon sanasidan hech qachon kichik emas, shu sabab muddati tugamagan e'lon xotiradan o'chmaydi).
KEEP_DAYS = MAX_AGE_DAYS
MEM_CAP = 20000        # favqulodda himoya: bir saytga shundan ortiq yozuv bo'lmaydi (odatda ~600 ta bo'ladi)

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; TezkorOAKBot/1.0)"}
DATE_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4})\b")
ID_RE = re.compile(r"/pages/(\d+)")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("oak")


# ---------------- Sayt bilan ishlash ----------------

SITE_LOCALE = os.environ.get("SITE_LOCALE", "uz")   # uz = O'zbekcha (lotin), uzc = kirill, ru, en
_session = requests.Session()
_session.headers.update(HEADERS)
_locale_ready = False


def _ensure_locale() -> None:
    """Saytni O'zb (lotin) tiliga o'tkazadi — xuddi yuqoridagi "Til → O'zb" tugmasi kabi."""
    global _locale_ready
    if _locale_ready:
        return
    _locale_ready = True
    try:
        _session.get(f"{BASE}/setlocale/{SITE_LOCALE}", timeout=40)
        log.info("Sayt tili: %s", SITE_LOCALE)
    except requests.RequestException as e:
        log.warning("Sayt tilini o'zgartirib bo'lmadi: %s", e)


_page_cache: dict = {}


def fetch(url: str, tries: int = 3) -> str:
    if url in _page_cache:
        return _page_cache[url]
    html_text = _fetch(url, tries)
    if "/pages/" in url:                 # e'lon sahifasi: matn va PDF uchun bir marta yuklaymiz
        _page_cache[url] = html_text
    return html_text


def _fetch(url: str, tries: int = 3) -> str:
    _ensure_locale()
    for i in range(tries):
        try:
            r = _session.get(url, timeout=40)
            r.raise_for_status()
            r.encoding = "utf-8"
            return r.text
        except requests.RequestException as e:
            log.warning("Yuklab bo'lmadi (%s/%s) %s: %s", i + 1, tries, url, e)
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"Sahifa ochilmadi: {url}")


# Sayt kodidan matnga ilashib qolgan texnik yozuvlar ("Post Item Start" va h.k.)
JUNK_RE = re.compile(
    r"(?:<|&lt;)!--.*?--(?:>|&gt;)"                      # matn sifatida yozilgan izoh: <!-- ... -->
    r"|\b(?:post|page|news|content|article)[\s_-]*item[\s_-]*(?:start|end|begin)\b"
    r"|\b(?:start|end)[\s_-]*(?:of[\s_-]*)?post[\s_-]*item\b",
    re.IGNORECASE | re.DOTALL)


def scrub(text: str) -> str:
    text = JUNK_RE.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def clean_text(el) -> str:
    """HTML elementdan qatorlari saqlangan toza matn oladi."""
    for br in el.find_all("br"):
        br.replace_with("\n")
    for blk in el.find_all(["p", "div", "li"]):
        blk.append("\n")
    text = el.get_text()
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return scrub(text)


def _drop_comments(soup) -> None:
    """Sayt kodidagi yashirin izohlarni (masalan "Post Item Start") olib tashlaydi."""
    from bs4 import Comment, Declaration, Doctype, ProcessingInstruction
    for c in soup.find_all(string=lambda t: isinstance(t, (Comment, Declaration, Doctype, ProcessingInstruction))):
        c.extract()
    # Ko'rinmaydigan (yashirin) elementlar
    for el in soup.find_all(style=re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)):
        el.decompose()
    for el in soup.find_all(class_=re.compile(r"^(hidden|d-none|sr-only|visually-hidden)$")):
        el.decompose()


def parse_list(page_html: str) -> list[dict]:
    soup = BeautifulSoup(page_html, "html.parser")
    _drop_comments(soup)
    items, seen = [], set()

    for h in soup.find_all(["h2", "h3", "h4"]):
        a = h.find("a", href=ID_RE)
        if not a:
            continue
        pid = int(ID_RE.search(a["href"]).group(1))
        if pid in seen:
            continue
        seen.add(pid)
        title = scrub(a.get_text(" ", strip=True))

        # E'lon blokini topish: sarlavhadan yuqoriga, matni yetarli bo'lgan ota-element
        container = h.parent
        for _ in range(4):
            if container is None or container.name in ("ul", "body"):
                break
            if len(container.get_text(strip=True)) > len(title) + 40:
                break
            container = container.parent
        if container is None:
            continue

        block = copy.copy(container)
        raw = block.get_text(" ", strip=True)
        dm = DATE_RE.search(raw)
        date = dm.group(1) if dm else ""

        # Sarlavha, sana va "Batafsil" havolalarini olib tashlaymiz
        for tag in block.find_all(["h2", "h3", "h4"]):
            tag.decompose()
        for link in block.find_all("a"):
            t = link.get_text(strip=True)
            if t == "Batafsil" or DATE_RE.fullmatch(t or "") or link.get("href") == "#":
                link.decompose()
        for img in block.find_all("img"):
            img.decompose()

        summary = clean_text(block)
        summary = "\n".join(l for l in summary.split("\n") if l and not DATE_RE.fullmatch(l))

        items.append({
            "id": pid,
            "title": title,
            "date": date,
            "summary": summary,
            "url": f"{BASE}/pages/{pid}",
        })
    return items


# ---------------- Telegram ----------------

# ---------- Kirill -> lotin (o'zbek alifbosi) ----------

_CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "ё": "yo", "ж": "j",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "x", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "’", "ь": "",
    "ы": "i", "э": "e", "ю": "yu", "я": "ya", "ў": "o‘", "қ": "q", "ғ": "g‘",
    "ҳ": "h",
}
_VOWELS = set("аеёиоуэюяўaeiou")


# Yangi o'zbek lotin alifbosi (ş, ç, ö, ğ, ñ) → kanaldagi odatiy yozuv (sh, ch, o‘, g‘, ng)
# (2018 va 2021 loyihalaridagi barcha shakllar: ş/ș, ç, ö/ō/ŏ, ğ/ḡ/ǵ, ñ/ŋ; rus ilmiy transliteratsiyasi: š, č, ž)
_NEW_LAT = {"ş": "sh", "ș": "sh", "š": "sh", "ç": "ch", "č": "ch", "ö": "o‘", "ō": "o‘", "ŏ": "o‘",
            "ğ": "g‘", "ḡ": "g‘", "ǵ": "g‘", "ñ": "ng", "ŋ": "ng", "ı": "i", "ž": "j"}


def to_latin(text: str) -> str:
    """Kirill va yangi lotin alifbosidagi matnni odatiy o'zbek lotin yozuviga o'giradi."""
    text = unicodedata.normalize("NFC", text or "")      # "s + ̧" kabi ikki belgili yozuv → "ş"
    out = []
    for i, ch in enumerate(text):
        low = ch.lower()
        prev = text[i - 1].lower() if i > 0 else " "
        if low in _NEW_LAT:
            lat = _NEW_LAT[low]
            if ch.isupper():
                nxt = text[i + 1] if i + 1 < len(text) else ""
                lat = lat.upper() if (nxt.isupper() and len(lat) > 1 and lat[1].isalpha()) else lat[0].upper() + lat[1:]
            out.append(lat)
            continue
        if low == "е":
            lat = "ye" if (not prev.isalpha() or prev in _VOWELS or prev in "ъь") else "e"
        elif low in _CYR:
            lat = _CYR[low]
        else:
            out.append(ch)
            continue
        if ch.isupper() and lat:
            nxt = text[i + 1] if i + 1 < len(text) else ""
            lat = lat.upper() if (nxt.isupper() and len(lat) > 1) else lat[0].upper() + lat[1:]
        out.append(lat)
    return "".join(out)


_RU_WORDS = re.compile(r"(?<![а-яё])(и|в|на|по|для|от|при|или|что|не|к|с|из|о)(?![а-яё])")
_RU_ENDINGS = re.compile(r"[а-я](ого|ому|ыми|ией|ость|ости|ский|ская|ских|ный|ная|ных)(?![а-яё])")


def is_ruso(text: str) -> int:
    t = text.lower()
    return (sum(1 for ch in t if ch in "ыщ") + len(_RU_WORDS.findall(t)) + len(_RU_ENDINGS.findall(t)))


def is_russian(text: str) -> bool:
    """Ruscha matnmi? Ruschaga xos harflar (ы, щ), qo'shimchalar (-ого, -ость, -ский)
    va kichik so'zlar (и, в, на, для) bo'yicha aniqlanadi. O'zbekcha harflar (ў қ ғ ҳ) bo'lsa — ruscha emas."""
    if any(ch in "ўқғҳЎҚҒҲ" for ch in text):
        return False
    return is_ruso(text) >= 2


def is_uzbek_cyrillic(text: str) -> bool:
    """Lotinga o'girish kerakmi? Matnda kirill harfi bo'lsa (hatto lotincha matn ichida bir-ikki so'z
    bo'lsa ham) va matn ruscha bo'lmasa — ha. Lotincha qismlar o'girishda o'zgarmaydi."""
    if any(ch in "ўқғҳЎҚҒҲ" for ch in text):
        return True
    has_cyr = any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in text)
    return has_cyr and not is_russian(text)


# ---------- E'lon matnidan maydonlarni ajratib olish ----------

SHIFR_RE = re.compile(r"(\d{2}\.\d{2}\.\d{2})\s*[–—-]?\s*(.+?)(?:\s*\(|\.?\s*$)")
NAME_RE = re.compile(r"^(.+?)(?:ning)?\s+(?:falsafa|fan)\s+doktori", re.IGNORECASE)
FIELD_LAT_RE = re.compile(r"\(([\w‘’'ʻ` -]+?)\s+fanlari\)", re.IGNORECASE)


# Ixtisoslik shifrining birinchi ikki raqami — fan tarmog'i (OAK klassifikatori)
CODE_FIELDS = {"01": "fizika-matematika", "02": "kimyo", "03": "biologiya", "04": "geologiya-mineralogiya",
               "05": "texnika", "06": "qishloq xo‘jaligi", "07": "tarix", "08": "iqtisodiyot", "09": "falsafa",
               "10": "filologiya", "11": "geografiya", "12": "yuridik", "13": "pedagogika", "14": "tibbiyot",
               "15": "farmatsevtika", "16": "veterinariya", "17": "san’atshunoslik", "18": "arxitektura",
               "19": "psixologiya", "20": "harbiy", "22": "sotsiologiya", "23": "siyosiy"}


def field_from_code(shifr: str) -> str:
    m = re.match(r"\s*(\d{2})\.\d{2}\.\d{2}", shifr or "")
    return CODE_FIELDS.get(m.group(1), "") if m else ""


def field_tag(field: str) -> str:
    """'qishloq xo‘jaligi' -> 'qishloq_xojaligi', 'fizika-matematika' -> 'fizika_matematika'"""
    t = re.sub(r"[‘’'ʻ`]", "", field.lower())
    return re.sub(r"[\s-]+", "_", t).strip("_")
RANKS = ("professor", "dotsent", "katta ilmiy xodim", "akademik")


def short_person(value: str) -> str:
    """'Mullaxo‘jayeva Karomat Toshxo‘jayevna, ..., dotsent' -> 'Mullaxo‘jayeva K.T., dotsent'"""
    parts = [p.strip(" .") for p in value.split(",") if p.strip(" .")]
    if not parts:
        return value
    words = parts[0].split()
    name = parts[0]
    if len(words) >= 2:
        initials = ""
        for w in words[1:3]:
            m = re.match(r"(Sh|Ch|O‘|G‘|O'|G'|Yo|Yu|Ya)", w)
            initials += (m.group(1) if m else w[0]) + "."
        name = f"{words[0]} {initials}"
    rank = parts[-1] if len(parts) > 1 and parts[-1].lower() in RANKS else ""
    return f"{name}, {rank}" if rank else name


# Ixtisoslik shifri: 10.00.06 (sana 28.09.2026 va kengash raqami 30.12.2019 bilan adashtirmaslik uchun)
CODE_RE = re.compile(r"(?<![\d./])(\d{2}\.\d{2}\.\d{2})(?![\d])(?!\.\d)")


def _clean_spec(spec: str) -> str:
    spec = re.sub(r"\.\s*$", "", spec).strip(" ,.:“”\"«»„–—-")
    spec = re.sub(r"\s*ixtisosli\w*(\s+bo‘yicha|\s+bo'yicha)?$", "", spec, flags=re.IGNORECASE)
    spec = spec.strip(" ,.:“”\"«»„–—-")
    if len(spec) > 160:                 # nom o'rniga boshqa matn ilashib qolgan
        spec = spec[:160].rsplit(" ", 1)[0] + "…"
    return spec


def parse_shifr(text: str) -> tuple[str, int] | None:
    """Matndan 'shifr – ixtisoslik nomi' ni topadi. (natija, shifr boshlangan joy) qaytaradi.
    Quyidagi shakllarni taniydi:
      10.00.06 – Qiyosiy adabiyotshunoslik (filologiya fanlari)
      05.05.07-“Qishloq xo‘jaligida ...”
      13.00.02 – Ta’lim ... metodikasiixtisosligi   (bo'sh joysiz)
      08.00.08 ixtisosligi “Buxgalteriya hisobi ...”
      Ta’lim va tarbiya nazariyasi (13.00.02) ixtisosligi"""
    m = CODE_RE.search(text)
    if not m:
        return None
    code = m.group(1)
    rest = text[m.end():]
    rest = re.sub(r"^\s*[–—‒−‑-]?\s*", "", rest).lstrip("“”\"«»„( ")
    # 1) Nom shifrdan keyin
    spec = re.split(r"\s*\(|\)|;|\n|[“”\"«»„]|\s*ixtisosli\w*", rest, 1)[0]
    spec = _clean_spec(spec)
    # 2) "08.00.08 ixtisosligi “Nom”" — nom "ixtisosligi" so'zidan keyin qo'shtirnoqda
    if len(spec) < 3:
        q = re.match(r"\s*ixtisosli\w*\s*(?:bo‘yicha|bo'yicha)?\s*[“«\"„]([^”»\"]{3,160})[”»\"]", rest, re.IGNORECASE)
        if q:
            spec = _clean_spec(q.group(1))
    # 3) "Nom (13.00.02) ixtisosligi" — nom shifrdan oldin
    if len(spec) < 3:
        before = text[max(0, m.start() - 200):m.start()]
        before = re.sub(r"[\s(–—-]+$", "", before)
        before = re.split(r"[“”«»\"„;:]|ning\s|\bbo‘yicha\s|\bbo'yicha\s", before)[-1]
        if re.search(r"[a-zA-Z]{3}", before) and not re.search(r"\d", before):
            spec = _clean_spec(before)
    return (f"{code} – {spec}" if len(spec) >= 3 else code), m.start()


COUNCIL_CODE_RE = re.compile(r"\b(?:DSc|PhD)\s*\.?\s*\d[\w./-]*", re.IGNORECASE)


def council_name(value: str) -> str:
    """'TDIU, DSc.03/2025.27.12.I.16.01' -> 'TDIU';
    'DSc.03/... raqamli ilmiy kengash qoshidagi ... (TDIU)' -> nomi saqlanadi, raqam olib tashlanadi"""
    before = COUNCIL_CODE_RE.split(value, 1)[0].strip(" ,.;:")
    # "... huzuridagi (fan doktori) ilmiy darajalar beruvchi" qo'shimchasini olib tashlaymiz
    before = re.sub(r"(?:,\s*[A-ZА-Я]\w*)?\s+huzuridagi\s+(?:fan doktori\s+|falsafa doktori\s+)?ilmiy\s+"
                    r"daraja\w*\s+beruvchi.*$", "", before, flags=re.IGNORECASE).strip(" ,.;:")
    if len(before) >= 5:
        return before
    cleaned = COUNCIL_CODE_RE.sub("", value)
    cleaned = re.sub(r"\braqamli\b", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ,.;:")


def extract(item: dict) -> dict:
    title = to_latin(item["title"])
    summary = to_latin(item.get("full") or item["summary"])
    info = {"title": title, "degree": "", "field": "", "name": "", "topic": "",
            "shifr": "", "supervisor": "", "institution": "", "council": "",
            "date": item.get("date", "")}

    if "DSc" in title:
        info["degree"] = "DSc"
    elif "PhD" in title:
        info["degree"] = "PhD"

    m = NAME_RE.search(title)
    info["name"] = m.group(1).strip() if m else ""
    if item.get("person"):                        # yangi OAK API'si ismni alohida beradi
        info["name"] = to_latin(item["person"]).strip()

    fm = FIELD_LAT_RE.search(summary)
    if fm:
        info["field"] = fm.group(1).strip()

    lines = summary.split("\n")
    for n, line in enumerate(lines):
        if ":" not in line:
            continue
        label, value = line.split(":", 1)
        lab, value = label.lower(), value.strip()
        if "mavzu" in lab and not info["topic"] and not re.search(r"ro‘yxat|ro'yxat|raqam", lab):
            # Shifr ba'zan keyingi qatorda turadi: 05.05.07-“...”
            if not CODE_RE.search(value) and n + 1 < len(lines) and CODE_RE.match(lines[n + 1].strip()):
                value = value.rstrip(" ,") + ", " + lines[n + 1].strip()
            got = parse_shifr(value)
            if got:
                info["shifr"] = info["shifr"] or got[0]
                value = value[:got[1]]
            info["topic"] = value.strip(" ,.;(–—-").strip("“”\"«»„ ")
        elif ("ixtisoslik" in lab or "shifr" in lab) and not info["shifr"]:
            src = value or (lines[n + 1] if n + 1 < len(lines) else "")
            got = parse_shifr(src)
            if got:
                info["shifr"] = got[0]
        elif ("rahbar" in lab or "maslahatchi" in lab) and not info["supervisor"]:
            info["supervisor"] = short_person(value)
        elif (re.search(r"\bik\b", lab) or "kengash" in lab) and "opponent" not in lab and not info["council"]:
            if not value and n + 1 < len(lines):          # nomi keyingi qatorda yozilgan
                value = lines[n + 1].strip()
            info["council"] = council_name(value)
        elif "bajarilgan" in lab or "bajarilayotgan" in lab:
            info["institution"] = info["institution"] or value.strip(" .")
    if not info["shifr"]:                      # yorliqsiz yozilgan bo'lsa — butun matndan qidiramiz
        for line in lines:
            if re.search(r"opponent|raqam|kengash", line, re.IGNORECASE):
                continue
            got = parse_shifr(line)
            if got:
                info["shifr"] = got[0]
                break
    if not info["field"]:                      # soha yozilmagan bo'lsa — shifrdan aniqlaymiz
        info["field"] = field_from_code(info["shifr"])
    return info


def get_info(item: dict) -> dict:
    """E'lon ma'lumotlari: UzA uchun oldindan ajratilgan, OAK uchun sahifa matnidan."""
    return item["_info"] if item.get("_info") else extract(item)


# ======================= UzA (uza.uz) =======================

UZA_API_BASE = "https://api.uza.uz/api/v1/posts/category/"
# UzA himoya e'lonlarini ikki bo'limga joylaydi: "E'lonlar" (announcement) va "Ilm-fan" (science)
UZA_CATEGORIES = ("announcement", "science")
UZA_PER_PAGE = 50          # bir so'rovda ko'proq e'lon — so'rovlar soni kamayadi
INVISIBLE_RE = re.compile("[\u2060\u200b\u200c\u200d\ufeff\u00ad]")
MONTHS = {"yanvar": 1, "fevral": 2, "mart": 3, "aprel": 4, "may": 5, "iyun": 6, "iyul": 7,
          "avgust": 8, "sentyabr": 9, "sentabr": 9, "oktyabr": 10, "oktabr": 10,
          "noyabr": 11, "dekabr": 12}
KNOWN_FIELDS = ["fizika-matematika", "geologiya-mineralogiya", "qishloq xo‘jaligi", "kimyo", "biologiya",
                "texnika", "tarix", "iqtisodiyot", "falsafa", "filologiya", "geografiya", "yuridik",
                "pedagogika", "tibbiyot", "farmatsevtika", "veterinariya", "san’atshunoslik",
                "arxitektura", "psixologiya", "harbiy", "sotsiologiya", "siyosiy"]


def _plain(html_text: str) -> str:
    soup = BeautifulSoup(html_text or "", "html.parser")
    _drop_comments(soup)
    return scrub(INVISIBLE_RE.sub("", clean_text(soup)).replace("\xa0", " "))


def extract_uza(item: dict) -> dict:
    """UzA e'loni (bitta yaxlit gap) dan maydonlarni ajratadi."""
    title = to_latin(INVISIBLE_RE.sub("", item["title"]))
    text = to_latin(_plain(item["content_html"]))
    flat = re.sub(r"\s+", " ", text)
    info = {"title": title, "degree": "", "field": "", "name": "", "topic": "", "shifr": "",
            "supervisor": "", "institution": "", "council": "", "date": item.get("date", ""),
            "defense": "", "address": ""}
    info["degree"] = "DSc" if "DSc" in title else ("PhD" if "PhD" in title else "")
    # Ism: matn boshidagi qalin yozuv yoki sarlavha boshidan "...ning" gacha
    strong = BeautifulSoup(item["content_html"], "html.parser").find(["strong", "b"])
    raw_name = to_latin(INVISIBLE_RE.sub("", strong.get_text(" ", strip=True))) if strong else ""
    m = re.match(r"^(.+?)(?:ning)?\s*$", raw_name) if raw_name else NAME_RE.search(title)
    if not raw_name:
        m2 = re.match(r"^(.+?)ning\s", title)
        info["name"] = m2.group(1).strip() if m2 else ""
    else:
        info["name"] = re.sub(r"n?ing$", "", raw_name.strip(" :,")).strip()
    # Fan tarmog'i — sarlavhadan
    low = re.sub(r"[’'ʼ]", "", title.lower())
    for f in KNOWN_FIELDS:                     # "<soha> fanlari" — "falsafa doktori" bilan adashmaslik uchun
        if re.search(re.escape(f.replace("’", "")) + r"\s+fanlari", low):
            info["field"] = f
            break
    # Mavzu — "description" maydonidan: “...” mavzusida
    desc = to_latin(INVISIBLE_RE.sub("", item.get("description", "")))
    desc = re.sub(r"\s*mavzusida\s*$", "", desc.strip(), flags=re.IGNORECASE)
    topic = desc.strip(" .").strip("“”\"«»„ ")
    if topic.count("“") != topic.count("”") or topic.count("«") != topic.count("»"):
        topic = re.sub(r"[“”«»]", "", topic)          # saytdagi juftsiz qo'shtirnoqlar
    info["topic"] = re.sub(r"\s{2,}", " ", topic)
    # Ixtisoslik
    got = parse_shifr(flat)
    if got:
        info["shifr"] = got[0]
    # Ilmiy kengash: "himoyasi <muassasa> huzuridagi/qoshidagi ... raqamli"
    cm = re.search(r"himoyasi\s+(.+?)\s+(?:huzuridagi|qoshidagi|ilmiy daraja|ilmiy darajalar|DSc|PhD|Dsc)",
                   flat, re.IGNORECASE)
    if cm:
        info["council"] = cm.group(1).strip(" ,.")
    # Himoya sanasi va vaqti
    # "2026 yil 24 oktyabr kuni soat 12:00", "2026 yilning 30 – oktyabr, soat 11 00", "16 oktyabrm, soat 14:00"
    dm = re.search(r"(\d{4})\s*-?\s*yil\w*\s*(\d{1,2})\s*[-–—]?\s*([A-Za-z‘’']+)\s*,?\s*(?:kuni)?\s*,?\s*soat\s*"
                   r"(\d{1,2})\s*[:.]?\s*(\d{2})", flat, re.IGNORECASE)
    if dm:
        word = re.sub(r"[‘’']", "", dm.group(3).lower())
        mon = MONTHS.get(word) or next((v for k, v in MONTHS.items() if word.startswith(k[:3])), None)
        if mon:
            info["defense"] = f"{int(dm.group(2)):02d}.{mon:02d}.{dm.group(1)}, soat {int(dm.group(4)):02d}:{dm.group(5)}"
    if not info["field"]:
        info["field"] = field_from_code(info["shifr"])
    am = re.search(r"Manzil\s*:\s*(.+?)(?:\n|$)", text, re.IGNORECASE)
    if am:
        info["address"] = am.group(1).strip(" .")
    return info


def uza_image_urls(raw: dict) -> list[str]:
    """UzA'dagi rasmning barcha nusxalari: asl fayl, so'ng turli o'lchamdagilari."""
    f = raw.get("files") or {}
    urls = []
    if f.get("domain") and f.get("folder") and f.get("file"):
        urls.append(f["domain"] + f["folder"] + f["file"])
    th = f.get("thumbnails") or {}
    for size in ("normal", "front", "mobile", "low"):
        src = (th.get(size) or {}).get("src")
        if src:
            urls.append(src)
    if f.get("source_url"):
        urls.append(f["source_url"])
    return list(dict.fromkeys(u.replace("\\/", "/") for u in urls))


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
_image_cache: dict = {}


def uza_image(item: dict) -> bytes | None:
    """UzA rasmini yuklab, Telegram qabul qiladigan JPEG ko'rinishiga keltiradi.
    Bir nusxa ochilmasa, keyingisini sinaydi."""
    key = item.get("id")
    if key in _image_cache:
        return _image_cache[key]
    result = None
    for url in item.get("image_urls") or []:
        try:
            r = requests.get(url, headers={"User-Agent": BROWSER_UA, "Referer": "https://uza.uz/"}, timeout=40)
            r.raise_for_status()
            im = Image.open(BytesIO(r.content))
            im.load()
            if min(im.size) < 120:
                raise ValueError(f"rasm juda kichik {im.size}")
            if im.mode in ("RGBA", "LA", "P"):                # shaffof fonni oq qilamiz
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, (255, 255, 255))
                bg.paste(im, mask=im.split()[-1])
                im = bg
            im = im.convert("RGB")
            if max(im.size) > 2560:
                im.thumbnail((2560, 2560))
            if max(im.size) / min(im.size) > 19:              # Telegram cheklovi
                raise ValueError("rasm nisbati juda cho'zinchoq")
            buf = BytesIO()
            im.save(buf, "JPEG", quality=92)
            result = buf.getvalue()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("UzA rasmi (%s) ochilmadi: %s — keyingi nusxani sinaymiz", url, e)
    if result is None:
        log.warning("UzA e'loni %s uchun rasm topilmadi — bot chizgan rasm qo'yiladi", key)
    _image_cache[key] = result
    return result


def uza_item(raw: dict) -> dict | None:
    """API javobidagi bitta e'lonni bot tushunadigan ko'rinishga keltiradi."""
    title = raw.get("title") or ""
    if not (re.search(r"диссертац|dissertats", title, re.IGNORECASE)
            and re.search(r"ҳимоя|himoya|ximoya|химоя", title, re.IGNORECASE)):
        return None                                   # dissertatsiya himoyasiga oid bo'lmagan xabar
    pt = raw.get("publish_time") or ""
    try:
        d = datetime.strptime(pt[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        d = ""
    item = {"id": int(raw["id"]), "source": "uza", "site": "uza.uz", "title": title,
            "date": d, "summary": "", "description": raw.get("description") or "",
            "content_html": raw.get("content") or "",
            "published": f"{d}, {pt[11:16]}" if d and len(pt) >= 16 else d,   # UzA'ga joylangan vaqt
            "image_urls": uza_image_urls(raw),
            "url": f"https://uza.uz/oz/posts/{raw.get('slug', '')}"}
    item["_info"] = extract_uza(item)
    item["title"] = item["_info"]["title"]
    return item


UZA_LANGS = ("oz", "uz")      # oz — lotin yozuvidagi, uz — kirill yozuvidagi e'lonlar


def fetch_uza_page(page: int, lang: str = "oz", category: str = "announcement") -> list[dict]:
    for i in range(3):
        try:
            r = _session.get(UZA_API_BASE + category,
                             params={"per_page": UZA_PER_PAGE, "page": page, "_f": "json", "_l": lang}, timeout=(10, 40))
            if r.status_code == 404:
                log.warning("UzA bo'limi topilmadi: %s", category)
                return []
            r.raise_for_status()
            return r.json().get("data") or []
        except (requests.RequestException, ValueError) as e:
            log.warning("UzA API (%s/3): %s", i + 1, e)
            time.sleep(5 * (i + 1))
    raise RuntimeError("UzA API ochilmadi")


def find_uza(uid: int) -> dict | None:
    """UzA e'lonini raqami bo'yicha topadi (ro'yxat sahifalarini ko'rib chiqib)."""
    for category in UZA_CATEGORIES:
      for lang in UZA_LANGS:
        for page in range(1, DEEP_MAX_PAGES + 1):
            rows = fetch_uza_page(page, lang, category)
            if not rows:
                break
            for raw in rows:
                if int(raw.get("id", 0)) == uid:
                    return uza_item(raw)
            if min(int(r.get("id", 0)) for r in rows) < uid:   # undan eskilariga o'tib ketdik
                break
            time.sleep(0.3)
    return None


def build_uza_keys(seen_uza: set[int]) -> None:
    """Bir martalik: avval chiqqan UzA postlarining ismlarini eslab qolamiz, shunda ularning
    boshqa yozuvdagi (lotin/kirill) nusxalari qayta chiqmaydi."""
    if STATE.get("uza_keys_built"):
        return
    keys = STATE.setdefault("uza_keys", {})
    start = parse_date(UZA_START_DATE) or date(2000, 1, 1)
    found = 0
    for lang in UZA_LANGS:
        for page in range(1, DEEP_MAX_PAGES + 1):
            try:
                rows = fetch_uza_page(page, lang)
            except RuntimeError as e:
                log.error(e)
                return                                   # keyingi safar qayta urinamiz
            if not rows:
                break
            dates = []
            for raw in rows:
                if int(raw.get("id", 0)) in seen_uza:
                    try:
                        it = uza_item(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    if it:
                        k = person_key(it["_info"])
                        if k:
                            keys.setdefault(k, today_uz().isoformat())
                            found += 1
                pt = (raw.get("publish_time") or "")[:10]
                try:
                    dates.append(datetime.strptime(pt, "%Y-%m-%d").date())
                except ValueError:
                    pass
            if dates and min(dates) < start:
                break
            time.sleep(0.3)
    STATE["uza_keys_built"] = True
    log.info("Avval chiqqan %d ta UzA posti eslab qolindi — ularning nusxalari qayta chiqmaydi", found)


def collect_uza(seen_uza: set[int], deep: bool, full: bool = False) -> list[tuple[dict, str]]:
    start = age_start(parse_date(UZA_START_DATE))
    bound = start if full or not deep else max(start, today_uz() - timedelta(days=DEEP_DAYS))
    found = {}
    for category in UZA_CATEGORIES:
        for lang in UZA_LANGS:
            for page in range(1, (FULL_MAX_PAGES if full else DEEP_MAX_PAGES) + 1):
                try:
                    rows = fetch_uza_page(page, lang, category)
                except RuntimeError as e:
                    log.error(e)
                    break
                if not rows:
                    break
                known, relevant, dates = 0, 0, []
                for raw in rows:
                    pt = (raw.get("publish_time") or "")[:10]
                    try:
                        dates.append(datetime.strptime(pt, "%Y-%m-%d").date())
                    except ValueError:
                        pass
                    try:
                        it = uza_item(raw)
                    except Exception as ex:  # noqa: BLE001
                        log.warning("UzA e'loni o'qilmadi (%s): %s", raw.get("id"), ex)
                        continue
                    if not it:
                        continue                      # himoya e'loni emas (masalan, oddiy ilmiy yangilik)
                    relevant += 1
                    d = parse_date(it["date"])
                    if it["id"] in seen_uza:
                        known += 1
                        note_person(it, content_print(it))
                        continue
                    if d is None or d < start:      # sanasiz yoki muddati o‘tgan (2 kundan eski) — chiqmaydi
                        continue
                    found.setdefault(it["id"], (it, "UzA"))
                if dates and min(dates) < bound and (known > 0 or relevant == 0 or full or min(dates) < start):
                    break
                # "Ilm-fan" — asosan oddiy yangiliklar: oddiy tekshiruvda 1 sahifa, chuqurda 3 kun yetarli
                if category == "science" and not full:
                    if not deep:
                        break
                    if dates and min(dates) < today_uz() - timedelta(days=3):
                        break
                # Oddiy tekshiruv: 3 sahifadan keyin faqat sahifadagi hamma himoya e'loni yangi bo'lsa davom etamiz
                if not deep and page >= MAX_PAGES and (known > 0 or relevant == 0):
                    break
                time.sleep(0.4)
    return list(found.values())


# ======================= Takrorlarni aniqlash =======================

def person_key(info: dict) -> str:
    """Bir odamni ikkala saytda tanish uchun kalit: familiya + ism + daraja (yozilish farqlarisiz)."""
    name = to_latin(info.get("name", "")).lower()
    name = re.sub(r"[‘’'ʻ`]", "", name)
    name = re.sub(r"\b(qizi|qizining|ogli|oglining|ning)\b", " ", name)
    name = name.replace("x", "h").replace("ye", "e").replace("ts", "s")
    tokens = re.findall(r"[a-z]+", name)
    if len(tokens) < 2:
        return ""
    return f"{tokens[0]} {tokens[1]}|{info.get('degree', '')}"


def person_key2(info: dict) -> str:
    """Kuchaytirilgan kalit: lotin/kirill/yangi alifbo va rus uslubidagi farqlar (Xo‘jayev/Xujayev/Ходжаев) bir xil."""
    toks = name_tokens(info.get("name", ""))
    return f"v2|{toks[0]} {toks[1]}|{info.get('degree', '')}" if len(toks) >= 2 else ""


def merge_into_post(rec: dict, item: dict) -> None:
    """Shu odam haqidagi post allaqachon bor — yangi saytdagi qo'shimcha ma'lumotni unga qo'shamiz."""
    info = get_info(item)
    cap = rec.get("caption", "")
    if not cap or not rec.get("msg"):
        return
    if item["url"] in cap:
        return
    new_cap = cap
    # Himoya sanasi — post boshiga (sarlavhadan keyin)
    if info.get("defense") and "🗓 Himoya:" not in new_cap:
        line = f"🗓 Himoya: <b>{html.escape(info['defense'])}</b>\n"
        p = new_cap.find("\n\n")
        new_cap = new_cap[:p + 2] + line + new_cap[p + 2:] if p >= 0 else new_cap + "\n" + line
    # Ikkinchi saytdagi e'lon havolasi — havolalar qatoriga
    link = f'🔗 <a href="{item["url"]}">E’lon — {item.get("site", "oak.uz")}</a>\n'
    p = new_cap.find("🔗")
    new_cap = new_cap[:p] + link + new_cap[p:] if p >= 0 else new_cap + "\n" + link
    if rec.get("photo") and _visible_len(new_cap) > CAPTION_LIMIT:
        log.info("Izoh sig'madi — post o'zgartirilmadi")
        return
    data = {"chat_id": CHANNEL_ID, "message_id": rec["msg"], "parse_mode": "HTML"}
    if rec.get("photo"):
        _tg("editMessageCaption", {**data, "caption": new_cap})
    else:
        _tg("editMessageText", {**data, "text": new_cap, "disable_web_page_preview": True})
    rec["caption"] = new_cap
    log.info("Takror e'lon: mavjud post to'ldirildi (%s)", item["url"])


def build_message(item: dict, section: str, pdf_link: str | None = None,
                  topic_limit: int | None = None) -> str:
    e = html.escape
    info = dict(get_info(item))
    if topic_limit is not None and len(info["topic"]) > topic_limit:
        info["topic"] = (info["topic"][:topic_limit].rsplit(" ", 1)[0] + "…") if topic_limit > 0 else ""

    parts = [f"🎓 <b>{e(info['title'])}</b>"]

    body = []
    if info.get("defense"):
        body.append(f"🗓 Himoya: <b>{e(info['defense'])}</b>")
    if info["topic"]:
        body.append(f"📖 «{e(info['topic'])}»")
    if info["shifr"]:
        body.append(f"🔢 {e(info['shifr'])}")
    if info["supervisor"]:
        body.append(f"👨‍🏫 Ilmiy rahbar: {e(info['supervisor'])}")
    if info["institution"]:
        body.append(f"🏛 {e(info['institution'])}")
    if info["council"]:
        body.append(f"🏢 Ilmiy kengash: {e(info['council'])}")
    if info.get("address"):
        body.append(f"📍 {e(info['address'])}")
    parts.append("\n".join(body))

    tags = []
    if info["degree"]:
        tags.append("#" + info["degree"])
    if info["field"]:
        tags.append("#" + field_tag(info["field"]))
    if section == SOURCES["/page/31"]:
        tags.append("#mustaqil_kengash")
    if item.get("source") == "uza":
        tags.append("#uza")

    link = f'🔗 <a href="{item["url"]}">To‘liq e’lon — {item.get("site", "oak.uz")}</a>'
    if pdf_link:
        link = f'📄 <a href="{pdf_link}">E’lon to‘g‘risida ma’lumotnoma (PDF) ⬇️</a>\n' + link
    if info["date"]:
        if item.get("source") == "uza":
            link = f"📅 UzA’ga joylangan: <b>{e(item.get('published') or info['date'])}</b>\n" + link
        else:
            link = f"📅 E’lon sanasi: <b>{e(info['date'])}</b>\n" + link
    parts.append(link + ("\n" + " ".join(tags) if tags else ""))
    if CHANNEL_SIGNATURE:
        parts.append(f"📢 {e(CHANNEL_SIGNATURE)}")
    return "\n\n".join(parts)


# ---------------- Tarmoq: uzilishlarga chidamlilik ----------------
RUN_STARTED = time.time()
POST_DEADLINE = int(os.environ.get("POST_DEADLINE_SEC", "540"))   # 9 daqiqadan keyin yangi post boshlanmaydi
HARD_DEADLINE = int(os.environ.get("HARD_DEADLINE_SEC", "780"))   # 13 daqiqada osilib qolgan ish majburan to'xtaydi
OAK_DOWN = ""            # shu ishga tushirishda OAK ochilmadi — qolgan so'rovlar kutmasdan o'tkazib yuboriladi
OAK_DOWN_ALERT_MIN = 60  # OAK shuncha daqiqa ochilmasa — adminga xabar
TG_SAFE_METHODS = {"getMe", "getChat", "getUpdates", "editMessageCaption", "editMessageText", "deleteMessage",
                   "deleteMessages", "setMyCommands", "setMyDescription", "setMyShortDescription",
                   "answerCallbackQuery", "getChatMember"}


def is_net_error(e: BaseException | str) -> bool:
    """Internet/DNS/sayt serveri muammosi (bot kodi yoki sayt tuzilishi emas)."""
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        return True
    t = str(e)
    return any(k in t for k in ("NameResolution", "Failed to resolve", "Max retries exceeded", "timed out",
                                "Connection aborted", "Connection reset", "Connection refused",
                                "Failed to establish", "RemoteDisconnected", "SSLError", "Temporary failure",
                                " 502 ", " 503 ", " 504 ", " 500 ", "Bad Gateway", "Service Unavailable", "Server Error", "Gateway Timeout"))


def _before_send(e: BaseException) -> bool:
    """So'rov serverga yetib bormagani aniq bo'lgan xatolar (qayta yuborish takror post bermaydi)."""
    if isinstance(e, requests.ConnectTimeout):
        return True
    t = repr(e)
    return any(k in t for k in ("NameResolution", "Failed to resolve", "NewConnectionError",
                                "Failed to establish", "SSLError", "Connection refused"))


def dns_ok(host: str, wait: float = 15) -> bool:
    """Domen manzilini aniqlash (DNS) — osilib qolmasligi uchun alohida oqimda, ko'pi bilan `wait` soniya."""
    res = {}
    def look():
        try:
            res["ok"] = bool(socket.getaddrinfo(host, 443))
        except OSError as ex:
            res["err"] = str(ex)
    th = threading.Thread(target=look, daemon=True)
    th.start()
    th.join(wait)
    return bool(res.get("ok"))


def start_watchdog() -> None:
    """Qo'riqchi: ish HARD_DEADLINE dan oshsa (sayt/tarmoq osilib qolsa) jarayon to'xtatiladi.
    Holat har bir postdan keyin diskka saqlanadi, shuning uchun hech narsa yo'qolmaydi va
    GitHub'dagi "Holatni saqlash" bosqichi albatta ishlaydi (navbatdagi ishga tushirishlar bekor bo'lmaydi)."""
    def guard():
        time.sleep(HARD_DEADLINE)
        log.error("⏱ Ish %d soniyadan oshib ketdi (tarmoq osilib qoldi) — to'xtatildi. Keyingi tekshiruv davom ettiradi.",
                  HARD_DEADLINE)
        logging.shutdown()
        os._exit(3)
    threading.Thread(target=guard, daemon=True).start()


def _tg(method: str, data: dict, files: dict | None = None) -> dict:
    """Telegram Bot API so'rovi (limitga tushsa kutib, qayta urinadi).
    Tarmoq uzilsa ham qayta urinadi — lekin post yuborishda faqat so'rov Telegram'ga yetib bormagani aniq
    bo'lsa (aks holda post ikki marta chiqishi mumkin)."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    for attempt in range(5):
        try:
            r = requests.post(url, data=data, files=files, timeout=(15, 60))
        except requests.RequestException as e:
            if attempt < 3 and (method in TG_SAFE_METHODS or _before_send(e)):
                log.warning("Telegram'ga ulanishda uzilish (%s, %d/3): %s", method, attempt + 1, e)
                time.sleep(5 * (attempt + 1))
                for f in (files or {}).values():           # fayl qayta o'qilishi uchun boshiga qaytaramiz
                    fo = f[1] if isinstance(f, tuple) and len(f) > 1 else f
                    if hasattr(fo, "seek"):
                        fo.seek(0)
                continue
            raise RuntimeError(f"Telegram'ga ulanib bo'lmadi ({method}): {e}") from None
        if r.status_code == 429:
            wait = r.json().get("parameters", {}).get("retry_after", 10)
            log.info("Telegram limit, %s soniya kutamiz", wait)
            time.sleep(wait + 1)
            continue
        if r.status_code >= 500 and attempt < 3 and method in TG_SAFE_METHODS:
            time.sleep(5 * (attempt + 1))
            continue
        if not r.ok:
            raise RuntimeError(f"Telegram xatosi ({method}): {r.status_code} {r.text}")
        return r.json().get("result", {})
    raise RuntimeError(f"Telegram'ga yuborib bo'lmadi ({method})")


def send_message(text: str, silent: bool = False) -> int:
    res = _tg("sendMessage", {"chat_id": CHANNEL_ID, "text": text, "parse_mode": "HTML",
                              "disable_web_page_preview": True, "disable_notification": silent})
    return res.get("message_id", 0)


# ---------------- Post rasmi (avtomatik chiziladi) ----------------

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

CAPTION_LIMIT = 1024
CARD_TITLE = "TEZKOR OAK HIMOYA E’LONLARI"
BW, BH = 1920, 1080      # yakuniy o'lcham
S = 2                    # silliqlik uchun 2 baravar katta chizib, keyin kichraytiramiz
THEMES = {
    #        fon (yuqori)    fon (past)       nur            aksent
    "PhD": ((7, 22, 52), (18, 70, 140), (70, 150, 255), (255, 196, 87)),
    "DSc": ((30, 8, 48), (98, 30, 118), (205, 95, 255), (255, 206, 120)),
    "": ((8, 36, 44), (20, 100, 108), (60, 210, 200), (255, 196, 87)),
}
DEGREE_NAMES = {"PhD": "Falsafa doktori", "DSc": "Fan doktori"}
_FONTS = {
    "bold": ["fonts/Poppins-Bold.ttf", "Poppins-Bold.ttf", "fonts/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "medium": ["fonts/Poppins-Medium.ttf", "Poppins-Medium.ttf", "fonts/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
    "regular": ["fonts/Poppins-Regular.ttf", "Poppins-Regular.ttf", "fonts/DejaVuSans.ttf", "DejaVuSans.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
}
_font_cache: dict = {}


def _font(size: int, weight: str = "regular"):
    key = (size, weight)
    if key not in _font_cache:
        for p in _FONTS[weight]:
            if Path(p).exists():
                _font_cache[key] = ImageFont.truetype(p, size * S)
                break
        else:
            _font_cache[key] = ImageFont.load_default(size * S)
    return _font_cache[key]


def _wrap(draw, text, font, width):
    lines, cur = [], ""
    for word in text.split():
        test = f"{cur} {word}".strip()
        if draw.textlength(test, font=font) <= width * S:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _fit(draw, text, width, max_lines, sizes, weight):
    for size in sizes:
        font = _font(size, weight)
        lines = _wrap(draw, text, font, width)
        if len(lines) <= max_lines:
            return font, size, lines
    size = sizes[-1]
    font = _font(size, weight)
    lines = _wrap(draw, text, font, width)[:max_lines]
    lines[-1] = lines[-1].rstrip(" ,.") + "…"
    return font, size, lines


def _spaced(draw, xy, text, font, fill, tracking):
    """Harflar orasi kengaytirilgan matn."""
    x, y = xy
    for ch in text:
        draw.text((x * S, y * S), ch, font=font, fill=fill)
        x += draw.textlength(ch, font=font) / S + tracking
    return x


def _spaced_len(draw, text, font, tracking):
    return sum(draw.textlength(ch, font=font) / S + tracking for ch in text) - tracking


def _cap_icon(draw, x, y, size, bg, fg):
    """Bitiruvchi qalpoqchasi belgisi."""
    k = size / 72
    P = lambda px, py: ((x + px * k) * S, (y + py * k) * S)  # noqa: E731
    draw.rounded_rectangle((x * S, y * S, (x + size) * S, (y + size) * S), radius=int(20 * k * S), fill=bg)
    draw.polygon([P(20, 38), P(52, 38), P(52, 50), P(36, 56), P(20, 50)], fill=fg)
    draw.polygon([P(36, 16), P(62, 30), P(36, 44), P(10, 30)], fill=fg)
    draw.line([P(58, 32), P(58, 50)], fill=fg, width=int(4 * k * S))
    draw.ellipse([P(54, 48), P(62, 56)], fill=fg)


def make_card(info: dict) -> bytes | None:
    from PIL import ImageFilter

    shifr = info.get("shifr", "")
    council = info.get("council") or info.get("institution", "")
    if not shifr and not council:
        return None
    code, _, spec = shifr.partition(" – ")
    degree = info.get("degree", "")
    top, bottom, glow, accent = THEMES.get(degree, THEMES[""])
    W, H = BW * S, BH * S
    white = (255, 255, 255)
    soft = (214, 226, 244)

    # 1) Diagonal gradient fon
    vert = Image.linear_gradient("L").resize((W, H))
    horiz = Image.linear_gradient("L").transpose(Image.Transpose.ROTATE_90).transpose(
        Image.Transpose.FLIP_LEFT_RIGHT).resize((W, H))
    grad = Image.blend(vert, horiz, 0.45)
    img = Image.composite(Image.new("RGB", (W, H), bottom), Image.new("RGB", (W, H), top), grad).convert("RGBA")

    # 2) Yumshoq nur va bezaklar
    fx = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fx)
    fd.ellipse((W - 900 * S, -500 * S, W + 300 * S, 650 * S), fill=glow + (110,))
    fd.ellipse((-400 * S, H - 300 * S, 500 * S, H + 500 * S), fill=glow + (55,))
    fx = fx.filter(ImageFilter.GaussianBlur(160 * S))
    img = Image.alpha_composite(img, fx)

    deco = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    cx, cy = W - 170 * S, 120 * S
    for r, a, w in ((520, 26, 3), (400, 34, 3), (280, 44, 2)):
        dd.ellipse((cx - r * S, cy - r * S, cx + r * S, cy + r * S), outline=(255, 255, 255, a), width=w * S)
    for gx in range(12):                       # nuqtali to'r
        for gy in range(5):
            px_, py_ = (1450 + gx * 34) * S, (880 + gy * 34) * S
            dd.ellipse((px_ - 3 * S, py_ - 3 * S, px_ + 3 * S, py_ + 3 * S), fill=(255, 255, 255, 30))
    img = Image.alpha_composite(img, deco)

    d = ImageDraw.Draw(img)
    PAD = 110

    # 3) Sarlavha qismi
    _cap_icon(d, PAD, 74, 80, accent, top)
    _spaced(d, (PAD + 108, 76), CARD_TITLE, _font(34, "bold"), white, 3)
    sub_f = _font(24, "regular")
    sub_t = "Himoya sanasi" if info.get("defense") else "Dissertatsiya himoyasi haqida e’lon"
    d.text(((PAD + 108) * S, 124 * S), sub_t, font=sub_f, fill=soft)
    if info.get("defense"):
        sx = PAD + 108 + d.textlength(sub_t, font=sub_f) / S
        d.text(((sx + 14) * S, 124 * S), "•", font=sub_f, fill=soft)
        d.text(((sx + 40) * S, 124 * S), info["defense"], font=_font(24, "bold"), fill=accent)
    elif info.get("date"):
        sx = PAD + 108 + d.textlength(sub_t, font=sub_f) / S
        d.text(((sx + 14) * S, 124 * S), "•", font=sub_f, fill=soft)
        d.text(((sx + 40) * S, 124 * S), info["date"], font=_font(24, "bold"), fill=accent)

    if degree:
        bf, sf = _font(40, "bold"), _font(20, "medium")
        sub = DEGREE_NAMES.get(degree, "")
        bw = max(d.textlength(degree, font=bf), d.textlength(sub, font=sf)) / S + 64
        x0 = BW - PAD - bw
        d.rounded_rectangle((x0 * S, 70 * S, (BW - PAD) * S, 162 * S), radius=26 * S, fill=accent)
        d.text(((x0 + bw / 2) * S, 104 * S), degree, font=bf, fill=top, anchor="mm")
        d.text(((x0 + bw / 2) * S, 140 * S), sub, font=sf, fill=top, anchor="mm")

    # 4) Asosiy panel — avval o'lchaymiz, keyin chizamiz
    inner = BW - 2 * PAD - 2 * 72
    ops, h = [], 0
    if shifr:
        ops.append(("label", "IXTISOSLIK", h)); h += 46
        if code and spec:
            ops.append(("code", code, h)); h += 118
            text = spec
        else:
            text = shifr
        font, size, lines = _fit(d, text, inner, 3, [64, 58, 52, 46, 42], "bold")
        for ln in lines:
            ops.append(("spec", (ln, font), h)); h += int(size * 1.22)
        h += 34
        ops.append(("divider", None, h)); h += 42
    if council:
        ops.append(("label", "ILMIY KENGASH", h)); h += 50
        room = 2 if shifr else 4
        font, size, lines = _fit(d, council, inner, room, [46, 42, 38, 34], "regular")
        for ln in lines:
            ops.append(("council", (ln, font), h)); h += int(size * 1.35)

    panel_h = h + 2 * 60
    area_top, area_bottom = 210, 930
    py0 = area_top + max(0, (area_bottom - area_top - panel_h) // 2)
    glass = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glass)
    gd.rounded_rectangle((PAD * S, py0 * S, (BW - PAD) * S, (py0 + panel_h) * S),
                         radius=36 * S, fill=(255, 255, 255, 20), outline=(255, 255, 255, 46), width=2 * S)
    gd.rounded_rectangle((PAD * S, (py0 + 40) * S, (PAD + 8) * S, (py0 + panel_h - 40) * S),
                         radius=4 * S, fill=accent + (255,))
    img = Image.alpha_composite(img, glass)
    d = ImageDraw.Draw(img)

    x = PAD + 72
    y0 = py0 + 60
    for kind, val, off in ops:
        y = y0 + off
        if kind == "label":
            _spaced(d, (x, y), val, _font(24, "medium"), accent, 4)
        elif kind == "code":
            d.text((x * S, (y - 14) * S), val, font=_font(100, "bold"), fill=white)
        elif kind == "spec":
            d.text((x * S, y * S), val[0], font=val[1], fill=white)
        elif kind == "divider":
            d.rounded_rectangle((x * S, y * S, (x + 150) * S, (y + 6) * S), radius=3 * S, fill=accent)
        elif kind == "council":
            d.text((x * S, y * S), val[0], font=val[1], fill=soft)

    # 5) Pastki qator
    fy = 990
    ff = _font(28, "medium")
    if CHANNEL_SIGNATURE:
        d.text((PAD * S, fy * S), CHANNEL_SIGNATURE, font=ff, fill=white, anchor="lm")
    else:
        d.text((PAD * S, fy * S), "oak.uz", font=ff, fill=white, anchor="lm")
    if info.get("field"):
        label = info["field"][:1].upper() + info["field"][1:] + " fanlari"
        lf = _font(26, "medium")
        lw = d.textlength(label, font=lf) / S + 56
        x1 = BW - PAD
        d.rounded_rectangle(((x1 - lw) * S, (fy - 30) * S, x1 * S, (fy + 30) * S),
                            radius=30 * S, outline=(255, 255, 255, 140), width=2 * S)
        d.text(((x1 - lw / 2) * S, fy * S), label, font=lf, fill=white, anchor="mm")

    final = img.convert("RGB").resize((BW, BH), Image.LANCZOS)
    buf = BytesIO()
    final.save(buf, "JPEG", quality=95, subsampling=0, optimize=True)
    return buf.getvalue()


# ---------------- E'lon ma'lumotnomasi (PDF) ----------------

_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "table", "tr",
               "section", "article", "blockquote", "center"}
_SKIP_TAGS = {"script", "style", "img", "button", "form", "iframe", "svg", "noscript", "input"}


def _compact(t: str) -> str:
    return re.sub(r"\s+", "", t)


def _to_markup(el) -> str:
    """HTML elementni reportlab tushunadigan oddiy belgilashga o'giradi (qalin, qator, paragraf)."""
    from bs4 import Comment, NavigableString
    out = []
    for node in el.children:
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            out.append(html.escape(str(node), quote=False))
        elif node.name in _SKIP_TAGS:
            continue
        elif node.name in ("b", "strong"):
            out.append("<b>" + _to_markup(node) + "</b>")
        elif node.name in ("i", "em"):
            out.append("<i>" + _to_markup(node) + "</i>")
        elif node.name == "br":
            out.append("<br/>")
        elif node.name in _BLOCK_TAGS:
            out.append("\n\n" + _to_markup(node) + "\n\n")
        else:
            out.append(_to_markup(node))
    return "".join(out)


_NAV_MARKERS = ("boshmenyu", "бошменю", "asosiysahifa", "асосийсаҳифа", "ishonchtelefoni",
                "ишончтелефони", "saytxaritasi", "сайтхаритаси", "главнаястраница")


def fetch_detail(item: dict):
    """E'lonning to'liq sahifasidan asosiy matn blokini topadi."""
    soup = BeautifulSoup(fetch(item["url"]), "html.parser")
    _drop_comments(soup)
    for tag in soup.find_all(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    key = _compact(item["summary"])[:30]
    if not key:
        return None
    best = None
    for el in soup.find_all(["div", "article", "section", "td", "main"]):
        txt = _compact(el.get_text())
        if key in txt and (best is None or len(txt) < best[0]):
            best = (len(txt), el)
    if not best:
        return None
    # Bo'limlar alohida bloklarda bo'lsa ham hammasini olish uchun yuqoriga kengayamiz,
    # menyu / yon panel / "Asosiy sahifa" yo'li qo'shilib qoladigan joyda to'xtaymiz
    el = best[1]
    while el.parent is not None and el.parent.name not in ("body", "html", "[document]"):
        ptxt = _compact(el.parent.get_text()).lower()
        if any(m in ptxt for m in _NAV_MARKERS):
            break
        el = el.parent
    return el


def make_pdf(item: dict) -> bytes | None:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import HRFlowable, Paragraph, SimpleDocTemplate, Spacer
    from reportlab.lib.fonts import addMapping

    # Times New Roman ko'rinishi: Liberation Serif (TNR bilan bir xil o'lchamli bepul shrift),
    # topilmasa — DejaVu Sans
    def pick(*names):
        for n in names:
            for d in ("fonts", ".", "/usr/share/fonts/truetype/liberation", "/usr/share/fonts/truetype/dejavu"):
                if Path(d, n).exists():
                    return str(Path(d, n))
        return None

    faces = {
        "TNR": pick("LiberationSerif-Regular.ttf", "DejaVuSans.ttf"),
        "TNR-B": pick("LiberationSerif-Bold.ttf", "DejaVuSans-Bold.ttf"),
        "TNR-I": pick("LiberationSerif-Italic.ttf", "LiberationSerif-Regular.ttf", "DejaVuSans.ttf"),
        "TNR-BI": pick("LiberationSerif-BoldItalic.ttf", "LiberationSerif-Bold.ttf", "DejaVuSans-Bold.ttf"),
    }
    if not all(faces.values()):
        log.warning("PDF uchun shrift topilmadi")
        return None
    if "TNR" not in pdfmetrics.getRegisteredFontNames():
        for name, path in faces.items():
            pdfmetrics.registerFont(TTFont(name, path))
        addMapping("TNR", 0, 0, "TNR"); addMapping("TNR", 1, 0, "TNR-B")
        addMapping("TNR", 0, 1, "TNR-I"); addMapping("TNR", 1, 1, "TNR-BI")

    body = ParagraphStyle("body", fontName="TNR", fontSize=12, leading=16.5, alignment=TA_JUSTIFY,
                          spaceAfter=5)
    title_st = ParagraphStyle("title", fontName="TNR-B", fontSize=14, leading=19, alignment=TA_CENTER,
                              spaceAfter=12)
    meta = ParagraphStyle("meta", fontName="TNR", fontSize=10, leading=13, textColor=colors.HexColor("#5b6b80"))

    # Matn: to'liq sahifadan, topilmasa — e'lonlar ro'yxatidagi qisqa matndan
    paragraphs = []
    container = None
    try:
        if item.get("content_html"):              # UzA va yangi OAK sayti: matn API'dan keladi
            container = BeautifulSoup(INVISIBLE_RE.sub("", item["content_html"]), "html.parser")
            _drop_comments(container)
        else:
            container = fetch_detail(item)
    except Exception as ex:  # noqa: BLE001
        log.warning("To'liq e'lon sahifasi olinmadi: %s", ex)
    if container is not None:
        for chunk in _to_markup(container).split("\n\n"):
            chunk = scrub(re.sub(r"[ \t\r\n\xa0]+", " ", chunk))
            chunk = re.sub(r"^(<br/>\s*)+|(\s*<br/>)+$", "", chunk).strip()
            if chunk and re.sub(r"<[^>]+>", "", chunk).strip():
                paragraphs.append(chunk)
    if not paragraphs:
        paragraphs = [html.escape(line, quote=False) for line in item["summary"].split("\n") if line.strip()]

    # O'zbekcha kirill matn bo'lsa — lotinga o'giramiz (ruscha va boshqa tillar o'zgarmaydi)
    pdf_title = item["title"]
    if is_uzbek_cyrillic(" ".join(paragraphs) + pdf_title):
        paragraphs = [to_latin(p) for p in paragraphs]
        pdf_title = to_latin(pdf_title)

    is_uza = item.get("source") == "uza"
    story = [
        Paragraph(("Manba: uza.uz — O‘zbekiston Milliy axborot agentligi (UzA)" if is_uza
                   else "Manba: oak.uz — Oliy attestatsiya komissiyasi rasmiy veb-sayti")
                  + ((f" &nbsp;•&nbsp; UzA’ga joylangan: {item.get('published') or item['date']}" if is_uza
                      else f" &nbsp;•&nbsp; E’lon sanasi: {item['date']}") if item.get("date") else ""), meta),
        Paragraph(f'Havola: <link href="{item["url"]}" color="#1d4e89">{item["url"]}</link>', meta),
        Spacer(1, 3 * mm),
        HRFlowable(width="100%", thickness=0.8, color=colors.HexColor("#c9d3e0")),
        Spacer(1, 5 * mm),
    ]
    # UzA: e'longa yuklangan rasm ma'lumotnomaning boshida
    if is_uza:
        img_bytes = uza_image(item)
        if img_bytes:
            try:
                from reportlab.platypus import Image as RLImage
                from PIL import Image as PILImage
                im = PILImage.open(BytesIO(img_bytes))
                w = A4[0] - 40 * mm
                h = min(w * im.height / im.width, 95 * mm)
                w = h * im.width / im.height
                buf_img = BytesIO()
                im.convert("RGB").save(buf_img, "JPEG", quality=90)
                buf_img.seek(0)
                story += [RLImage(buf_img, width=w, height=h), Spacer(1, 5 * mm)]
            except Exception as ex:  # noqa: BLE001
                log.warning("Rasm PDF'ga qo'yilmadi: %s", ex)
    plain = lambda t: _compact(re.sub(r"<[^>]+>", "", html.unescape(t)))  # noqa: E731
    head = plain(pdf_title)[:25]
    if is_uza or not any(head in plain(p) for p in paragraphs[:3]):
        story.append(Paragraph(html.escape(pdf_title, quote=False), title_st))
    for n, p in enumerate(paragraphs):
        style = title_st if (not is_uza and n < 3 and head in plain(p)) else body
        try:
            story.append(Paragraph(p, style))
        except Exception:  # noqa: BLE001 — buzilgan belgilash bo'lsa, oddiy matn
            story.append(Paragraph(html.escape(re.sub(r"<[^>]+>", " ", p), quote=False), body))

    footer = "Tezkor OAK himoya e’lonlari" + (f"  •  {CHANNEL_SIGNATURE}" if CHANNEL_SIGNATURE else "")

    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont("TNR", 9.5)
        canvas.setFillColor(colors.HexColor("#7a8799"))
        canvas.drawString(20 * mm, 10 * mm, footer)
        canvas.drawRightString(A4[0] - 20 * mm, 10 * mm, f"{doc.page}-bet")
        canvas.restoreState()

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm,
                            topMargin=18 * mm, bottomMargin=18 * mm,
                            title=pdf_title, author="oak.uz", subject="Dissertatsiya himoyasi haqida e’lon")
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)
    return buf.getvalue()


def _visible_len(html_text: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_text)))


def send_photo(photo: bytes, caption: str, silent: bool = False) -> int:
    res = _tg("sendPhoto", {"chat_id": CHANNEL_ID, "caption": caption, "parse_mode": "HTML",
                            "disable_notification": silent},
              files={"photo": ("post.jpg", photo, "image/jpeg")})
    return res.get("message_id", 0)


# ---------------- Ma'lumotnomani GitHub Releases'ga joylash ----------------

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
# PDF ko'rinishi o'zgarganda shu raqam oshiriladi — shunda eski kod yasagan PDF'lar qayta ishlatilmaydi
PDF_VERSION = "v6"
GITHUB_REPO = os.environ.get("GITHUB_REPOSITORY", "")   # Actions o'zi beradi: "user/repo"
_release_ids: dict = {}


def _gh(method: str, url: str, **kw):
    headers = {"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    headers.update(kw.pop("headers", {}))
    return requests.request(method, url, headers=headers, timeout=60, **kw)


def _release_id(tag: str) -> int:
    """Har oy uchun bitta release (masalan pdf-2026-10) — ma'lumotnomalar shu yerda saqlanadi."""
    if tag in _release_ids:
        return _release_ids[tag]
    api = f"https://api.github.com/repos/{GITHUB_REPO}/releases"
    r = _gh("GET", f"{api}/tags/{tag}")
    if r.status_code == 404:
        r = _gh("POST", api, json={
            "tag_name": tag,
            "name": f"E’lon ma’lumotnomalari — {tag[4:]}",
            "draft": False,
            "body": "Tezkor OAK himoya e’lonlari: oak.uz e’lonlarining PDF ma’lumotnomalari.",
            "make_latest": "false",
        })
    r.raise_for_status()
    _release_ids[tag] = r.json()["id"]
    return _release_ids[tag]


def pdf_name(item: dict) -> str:
    info = get_info(item)
    surname = re.sub(r"[^A-Za-z0-9]+", "", (info["name"].split() or ["elon"])[0]) or "elon"
    prefix = "UZA" if item.get("source") == "uza" else "OAK"
    return f"{prefix}_elon_{item['id']}_{surname}_{PDF_VERSION}.pdf"


def pdf_tag(item: dict) -> str:
    """Yangi PDF'lar kunlik to'plamga: pdf-2026-10-17 (GitHub bitta to'plamga 1000 tadan ko'p fayl olmaydi)."""
    d = parse_date(item.get("date", "")) or today_uz()
    return f"pdf-{d.isoformat()}"


# ======================= Ma'lumotnomalar arxiv kanali (Telegram) =======================
# PDF'lar alohida ochiq Telegram kanaliga fayl sifatida yuklanadi, postga esa t.me/<kanal>/<raqam> havolasi qo'yiladi.
# Cheklov yo'q, GitHub'ga bog'liq emas. Sozlash: GitHub → Variables → PDF_CHANNEL = @kanal_manzili
PDF_CHANNEL = os.environ.get("PDF_CHANNEL", "").strip()
_pdf_channel_user = ""


def pdf_channel_username() -> str:
    global _pdf_channel_user
    if not _pdf_channel_user and PDF_CHANNEL:
        try:
            chat = _tg("getChat", {"chat_id": PDF_CHANNEL})
            _pdf_channel_user = chat.get("username", "")
            if not _pdf_channel_user:
                log.error("PDF arxiv kanali ochiq (public) emas — havola hamma uchun ishlamaydi")
        except RuntimeError as e:
            log.error("PDF arxiv kanali topilmadi (%s): %s", PDF_CHANNEL, e)
    return _pdf_channel_user


def upload_pdf_telegram(pdf: bytes, filename: str, item: dict) -> str | None:
    user = pdf_channel_username()
    if not user:
        return None
    info = get_info(item)
    cap = (f"📄 <b>{html.escape(info.get('title', '')[:600])}</b>\n\n"
           f"🔗 <a href=\"{item['url']}\">Asl e’lon — {item.get('site', 'oak.uz')}</a>"
           + (f"\n📢 {html.escape(CHANNEL_SIGNATURE)}" if CHANNEL_SIGNATURE else ""))
    res = _tg("sendDocument", {"chat_id": PDF_CHANNEL, "caption": cap, "parse_mode": "HTML",
                               "disable_notification": True},
              files={"document": (filename, pdf, "application/pdf")})
    mid = res.get("message_id")
    return f"https://t.me/{user}/{mid}" if mid else None


def upload_pdf(pdf: bytes, filename: str, tag: str) -> str | None:
    """PDF ni yuklaydi va yuklab olish havolasini qaytaradi. Yuklanmasa — None (buzuq havola qo'yilmaydi)."""
    if not GITHUB_TOKEN or not GITHUB_REPO:
        log.warning("GITHUB_TOKEN yoki GITHUB_REPOSITORY yo'q — ma'lumotnoma havolasi qo'shilmaydi")
        return None
    rid = _release_id(tag)
    url = f"https://uploads.github.com/repos/{GITHUB_REPO}/releases/{rid}/assets"
    r = _gh("POST", url, params={"name": filename}, data=pdf, headers={"Content-Type": "application/pdf"})
    if r.status_code == 422:
        if "already_exists" in r.text:           # aynan shu fayl allaqachon bor — o'shandan foydalanamiz
            return f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/{filename}"
        log.error("PDF yuklanmadi (%s): %s", filename, r.text[:300])
        return None
    r.raise_for_status()
    return r.json()["browser_download_url"]


# ---------- Buzilgan ma'lumotnoma havolalarini tiklash (bir martalik) ----------

ASSET_RE = re.compile(r"^(OAK|UZA)_elon_(\d+)_.*_v(\d+)\.pdf$")


def list_assets(rid: int) -> list[dict]:
    out, page = [], 1
    while True:
        r = _gh("GET", f"https://api.github.com/repos/{GITHUB_REPO}/releases/{rid}/assets",
                params={"per_page": 100, "page": page})
        r.raise_for_status()
        batch = r.json()
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def repair_pdfs(max_uploads: int = 150) -> None:
    """Oylik to'plam (pdf-YYYY-MM) to'lib qolgani sabab yuklanmay qolgan PDF'larni tiklaydi:
    1) bir e'lonning eski versiyalarini (v4, v5) o'chirib joy bo'shatadi;
    2) kanalda chiqqan, lekin PDF'i umuman yo'q e'lonlar uchun PDF'ni postdagi nom bilan qayta yuklaydi.
    Shunda kanaldagi postlarni o'zgartirmasdan, ulardagi havolalar ishlay boshlaydi."""
    if True:            # ma'lumotnomalar endi kanalning o'zida — GitHub'dagi tiklash kerak emas
        return
    STATE["pdf_repair_runs"] = STATE.get("pdf_repair_runs", 0) + 1
    if STATE["pdf_repair_runs"] > 3:                 # 3 urinishdan keyin to'xtaymiz — har safar sekinlashtirmasin
        STATE["pdf_repair_done"] = True
        return
    log.info("Ma'lumotnoma havolalari tekshirilmoqda...")
    seen_oak, seen_uza = Memory("oak"), Memory("uza")
    items = collect(set(), deep=True) + (collect_uza(set(), deep=True) if UZA_ENABLED else [])
    posted = [it for it, _ in items if it["id"] in (seen_uza if it.get("source") == "uza" else seen_oak)]
    by_month: dict = {}
    for it in posted:
        d = parse_date(it.get("date", ""))
        if d:
            by_month.setdefault(f"pdf-{d.year}-{d.month:02d}", []).append(it)
    uploaded, deleted, left = 0, 0, 0
    for tag, its in sorted(by_month.items()):
        r = _gh("GET", f"https://api.github.com/repos/{GITHUB_REPO}/releases/tags/{tag}")
        if r.status_code != 200:
            continue                                 # bu oyda oylik to'plam bo'lmagan — havolalar boshqa joyda
        rid = r.json()["id"]
        assets = list_assets(rid)
        groups: dict = {}
        for a in assets:
            m = ASSET_RE.match(a["name"])
            if m:
                groups.setdefault((m.group(1), m.group(2)), []).append((int(m.group(3)), a))
        # 1) Eski versiyalarni o'chirish (postlarda eng yangi versiya turibdi)
        for key, vers in groups.items():
            vers.sort(key=lambda x: x[0])
            for _, a in vers[:-1]:
                if _gh("DELETE", f"https://api.github.com/repos/{GITHUB_REPO}/releases/assets/{a['id']}").ok:
                    deleted += 1
            groups[key] = vers[-1:]
        # 2) PDF'i umuman yo'q e'lonlarni qayta yuklash
        for it in its:
            prefix = "UZA" if it.get("source") == "uza" else "OAK"
            if (prefix, str(it["id"])) in groups:
                continue
            if uploaded >= max_uploads:
                left += 1
                continue
            try:
                enrich(it)
                pdf = make_pdf(it)
                if pdf and upload_pdf(pdf, pdf_name(it), tag):
                    uploaded += 1
            except Exception as ex:  # noqa: BLE001
                log.warning("PDF tiklanmadi (%s): %s", it.get("url"), ex)
    STATE["pdf_repair_done"] = left == 0
    log.info("Ma'lumotnomalar: %d ta eski versiya o'chirildi, %d ta yetishmagan PDF tiklandi%s",
             deleted, uploaded, f", yana {left} ta keyingi safar" if left else "")
    if uploaded or deleted:
        alert_admins(f"🛠 Ma’lumotnoma havolalari tiklandi: {uploaded} ta PDF qayta yuklandi, "
                     f"{deleted} ta eski nusxa o‘chirildi." + (f" Yana {left} ta keyingi tekshiruvda." if left else ""))


def enrich(item: dict) -> None:
    """Ma'lumotlarni ro'yxatdagi qisqa matndan emas, e'lonning to'liq sahifasidan olamiz."""
    if item.get("content_html") or item.get("source") == "uza":
        return
    try:
        if item.get("api"):                       # yangi OAK sayti: tafsilot API'dan
            got = oak_detail(item["id"])
            if got:
                item.update({k: v for k, v in got[0].items() if k in ("full", "content_html", "summary")})
            return
        el = fetch_detail(item)
        if el is not None:
            item["full"] = clean_text(copy.copy(el))
    except Exception as ex:  # noqa: BLE001
        log.warning("To'liq sahifa o'qilmadi (%s) — ro'yxatdagi matndan foydalanamiz", ex)


def fit_caption(item: dict, section: str, pdf_link: str | None) -> tuple[str, bool]:
    """Izoh 1024 belgiga sig'masa, mavzuni qisqartiramiz — post baribir rasm bilan chiqsin."""
    for lim in (None, 500, 320, 200, 120, 0):
        t = build_message(item, section, pdf_link, topic_limit=lim)
        if _visible_len(t) <= CAPTION_LIMIT:
            return t, True
    return build_message(item, section, pdf_link), False


def channel_msg_link(msg_id: int) -> str | None:
    """Kanaldagi xabarga havola: t.me/kanal/123 (ochiq kanal) yoki t.me/c/ID/123."""
    if not msg_id:
        return None
    if CHANNEL_SIGNATURE.startswith("@"):
        return f"https://t.me/{CHANNEL_SIGNATURE[1:]}/{msg_id}"
    ch = CHANNEL_ID.strip()
    if ch.startswith("@"):
        return f"https://t.me/{ch[1:]}/{msg_id}"
    if ch.startswith("-100"):
        return f"https://t.me/c/{ch[4:]}/{msg_id}"
    return None


def doc_filename(item: dict) -> str:
    """Ma'lumotnoma fayli nomi: R.Rasulova_UzA_17.10.2026.pdf
    (ismning bosh harfi . familiya _ manba _ rasmiy saytda chop etilgan sana)."""
    def ascii_word(w: str) -> str:
        return re.sub(r"[^A-Za-z-]", "", to_latin(w).replace("‘", "").replace("’", "").replace("'", ""))
    tokens = [t for t in re.split(r"\s+", get_info(item).get("name", "").strip()) if t]
    surname = ascii_word(tokens[0]) if tokens else ""
    first = ascii_word(tokens[1]) if len(tokens) > 1 else ""
    m = re.match(r"(Sh|Ch|Yo|Yu|Ya)", first)
    initial = (m.group(1) if m else first[:1]).upper() if first else ""
    initial = initial[:1] + initial[1:].lower()
    person = f"{initial}.{surname}" if initial and surname else (surname or "Elon")
    source = "UzA" if item.get("source") == "uza" else "OAK"
    day = item.get("date") or today_uz().strftime("%d.%m.%Y")
    return f"{person}_{source}_{day}.pdf"


def send_pdf_below(pdf: bytes, item: dict, reply_to: int) -> int:
    """Ma'lumotnomani e'lon ostiga (unga javob sifatida) ovozsiz joylaydi."""
    info = get_info(item)
    name = info.get("name") or ""
    cap = "📄 <b>E’lon to‘g‘risida ma’lumotnoma</b>" + (f"\n{html.escape(name)}" if name else "")
    res = _tg("sendDocument", {"chat_id": CHANNEL_ID, "caption": cap, "parse_mode": "HTML",
                               "reply_to_message_id": reply_to, "disable_notification": True},
              files={"document": (doc_filename(item), pdf, "application/pdf")})
    return res.get("message_id", 0)


def publish(item: dict, section: str, silent: bool = False) -> dict:
    """E'lonni kanalga joylaydi, ostiga esa PDF ma'lumotnomani qo'yadi.
    Natija: {"msg": post raqami, "photo": bool, "caption": matn, "pdf": fayl xabari raqami}."""
    enrich(item)
    # 1) Ma'lumotnomani tayyorlaymiz (xato bo'lsa — e'lon baribir chiqadi)
    pdf = None
    try:
        pdf = make_pdf(item)
    except Exception as ex:  # noqa: BLE001
        log.error("Ma'lumotnoma tayyorlanmadi: %s", ex)

    # 2) E'lon
    text, fits = fit_caption(item, section, None)
    res = None
    if fits:
        try:
            card = (uza_image(item) if item.get("source") == "uza" else None) or make_card(get_info(item))
            if card:
                res = {"msg": send_photo(card, text, silent), "photo": True, "caption": text}
        except Exception as ex:  # noqa: BLE001
            if is_fatal(str(ex)):
                raise
            log.error("Rasm bilan yuborilmadi (%s) — matn ko'rinishida yuboramiz", ex)
    if res is None:
        res = {"msg": send_message(text, silent), "photo": False, "caption": text}

    # 3) Ma'lumotnoma — e'lon ostiga, so'ng e'londagi "Ma'lumotnoma" qatori unga havola qiladi
    res["pdf"] = 0
    if pdf and res["msg"]:
        try:
            res["pdf"] = send_pdf_below(pdf, item, res["msg"])
            link = channel_msg_link(res["pdf"])
            if link:
                new_text, ok = fit_caption(item, section, link)
                data = {"chat_id": CHANNEL_ID, "message_id": res["msg"], "parse_mode": "HTML"}
                if res["photo"] and ok:
                    _tg("editMessageCaption", {**data, "caption": new_text})
                    res["caption"] = new_text
                elif not res["photo"]:
                    _tg("editMessageText", {**data, "text": new_text, "disable_web_page_preview": True})
                    res["caption"] = new_text
        except RuntimeError as ex:
            if is_fatal(str(ex)):
                raise
            log.error("Ma'lumotnoma joylanmadi: %s", ex)
    return res


# ---------------- Holat (state) ----------------

def parse_date(d: str) -> date | None:
    try:
        return datetime.strptime(d, "%d.%m.%Y").date()
    except (ValueError, TypeError):
        return None


def today_uz() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=5)).date()


STATE: dict = {}
# Shaxsiy ma'lumotlar (mijozlar ismi, kontakti, chat raqami) — state.json da faqat SHIFRLANGAN holda turadi.
# Kalit: GitHub → Settings → Secrets → DATA_KEY (istalgan uzun maxfiy so'z)
DATA_KEY = os.environ.get("DATA_KEY", "")
PRIV: dict = {"watch": [], "users": {}}
_priv_locked = False                    # shifrni ochib bo'lmasa — eski ma'lumotni buzmaslik uchun


def _fernet():
    import base64
    import hashlib
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(DATA_KEY.encode()).digest()))


def load_state() -> bool:
    """state.json ni o'qiydi. Fayl bo'lmasa False qaytaradi."""
    global STATE, PRIV, _priv_locked
    if STATE_FILE.exists():
        STATE = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if STATE.get("vault"):
            if not DATA_KEY:
                _priv_locked = True
                log.warning("DATA_KEY yo'q — mijozlar ro'yxati ochilmadi")
            else:
                try:
                    PRIV = json.loads(_fernet().decrypt(STATE["vault"].encode()).decode())
                except Exception as e:  # noqa: BLE001
                    _priv_locked = True
                    log.error("Mijozlar ro'yxatini ochib bo'lmadi (DATA_KEY o'zgarganmi?): %s", e)
        PRIV.setdefault("watch", [])
        PRIV.setdefault("users", {})
        for w in PRIV["watch"]:                   # avval saqlangan ismlarni ham tartibga keltiramiz
            w["name"] = tidy_name(w["name"])
        return True
    STATE = {"mem": {"oak": {}, "uza": {}}, "mem_v1": True}
    return False


PEOPLE_KEEP_DAYS = 120   # (faqat MERGE_SOURCES=1 bo'lganda) odamlar ro'yxati shuncha kun saqlanadi


def mem_cutoff() -> str:
    """Xotira chegarasi: shu sanadan eski yozuvlar o'chiriladi (har kuni o'zi suriladi)."""
    return (today_uz() - timedelta(days=KEEP_DAYS)).isoformat()


def _prune(d: dict, cutoff: str, cap: int = MEM_CAP) -> None:
    """Lug'atdan chegaradan eski yozuvlarni joyida o'chiradi (qiymat — sana yoki {"d": sana})."""
    day = lambda v: v.get("d", "9999") if isinstance(v, dict) else str(v)
    for k in [k for k, v in d.items() if day(v) < cutoff]:
        del d[k]
    if len(d) > cap:                                    # favqulodda: eng eskilarini o'chiramiz
        for k in sorted(d, key=lambda k: day(d[k]))[:len(d) - cap]:
            del d[k]


def save_state(seen=None) -> None:
    cut = mem_cutoff()
    STATE["chegara"] = cut
    for src in ("oak", "uza"):
        _prune(STATE.setdefault("mem", {}).setdefault(src, {}), cut)
    for old in ("names", "uza_keys"):               # eski versiyalardagi ism ro'yxatlari — endi kerak emas
        STATE.pop(old, None)
    _prune(STATE.setdefault("persons", {}), cut)
    _prune(STATE.setdefault("prints", {}), cut)
    _prune(STATE.setdefault("posts", {}), cut)
    limit = (today_uz() - timedelta(days=PEOPLE_KEEP_DAYS)).isoformat()
    STATE["people"] = {k: v for k, v in STATE.get("people", {}).items() if v.get("d", "9999") >= limit}
    if DATA_KEY and not _priv_locked:
        users = PRIV.get("users", {})
        if len(users) > 5000:
            PRIV["users"] = dict(list(users.items())[-5000:])
        STATE["vault"] = _fernet().encrypt(json.dumps(PRIV, ensure_ascii=False).encode()).decode()
    tmp = STATE_FILE.with_suffix(".tmp")                # avval vaqtinchalik faylga, keyin bir zumda almashtiramiz —
    tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=1), encoding="utf-8")   # yozish uzilsa ham
    os.replace(tmp, STATE_FILE)                        # state.json buzilmaydi


def migrate_skipped(seen: set[int]) -> None:
    """Bot ilk ishga tushganda kanalga chiqarmay "ko'rilgan" deb belgilagan e'lonlarni
    git tarixidan aniqlab, ularni qayta navbatga qo'yadi (bir martalik)."""
    if STATE.get("migrated_v2"):
        return
    STATE["migrated_v2"] = True
    try:
        commits = subprocess.run(["git", "log", "--reverse", "--format=%H", "--", str(STATE_FILE)],
                                 capture_output=True, text=True, check=True).stdout.split()
        if not commits:
            return
        first = json.loads(subprocess.run(["git", "show", f"{commits[0]}:{STATE_FILE}"],
                                          capture_output=True, text=True, check=True).stdout)
        ids = sorted(first.get("seen", []))
        skipped = set(ids[:-FIRST_RUN_POST]) if FIRST_RUN_POST > 0 else set(ids)
        seen -= skipped
        log.info("Ilk ishga tushishda o'tkazib yuborilgan %d ta e'lon qayta navbatga qo'yildi", len(skipped))
    except Exception as e:  # noqa: BLE001
        log.warning("Git tarixidan o'qib bo'lmadi (%s) — eski o'tkazib yuborilganlar qo'lda yuboriladi", e)


# ======================= OAK (oak.uz) — yangi sayt API'si =======================
# 12.11.2026 dan OAK yangi saytga o'tdi: e'lonlar JSON ko'rinishida /api/elonlar orqali beriladi.
# Eski e'lonlar raqami (32xxx) saqlangan, yangilari 1000000 dan boshlanadi.
OAK_API = BASE + "/api/elonlar"
OAK_LISTS = {8: "/page/8", 31: "/page/31"}        # API ro'yxat raqami → bo'lim (SOURCES kaliti)
OAK_DEEP_DAYS = int(os.environ.get("OAK_DEEP_DAYS", "3"))   # soatlik chuqur tekshiruv (OAK kuniga ~130 e'lon)
# Yangi o'zbek lotin alifbosidagi harflar → kanaldagi odatiy yozuv
NEW_ALPHA = {"Ş": "Sh", "ş": "sh", "Ç": "Ch", "ç": "ch", "Ö": "O‘", "ö": "o‘", "Ğ": "G‘", "ğ": "g‘"}


def oak_norm(text: str) -> str:
    text = unicodedata.normalize("NFC", INVISIBLE_RE.sub("", text or "").replace("\xa0", " "))
    for a, b in NEW_ALPHA.items():
        text = text.replace(a, b)
    if any(ch.lower() in _NEW_LAT for ch in text):     # qolgan yangi alifbo harflari (ō, ḡ, ñ ...)
        text = to_latin(text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def oak_get(path: str, params: dict | None = None) -> dict:
    """OAK API'dan JSON oladi (3 marta urinadi). Sayt ochilmasa — shu ishga tushirishning qolgan qismida
    OAK'ka boshqa murojaat qilinmaydi (har so'rovda minutlab kutib, ishni osiltirib qo'ymaslik uchun)."""
    global OAK_DOWN
    if OAK_DOWN:
        raise RuntimeError(f"OAK API ochilmadi: {path} — {OAK_DOWN}")
    last, net = "", True
    for i in range(3):
        try:
            r = _session.get(BASE + path, params=params, timeout=(10, 40),
                             headers={"Accept": "application/json"})
            if r.status_code == 404:
                return {}
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last, net = str(e), is_net_error(e)
            log.warning("OAK API (%s/3) %s: %s", i + 1, path, e)
            if net and "NameResolution" in last:           # DNS ishlamayapti — qayta urinish foyda bermaydi
                break
            time.sleep(4 * (i + 1))
    if net:
        OAK_DOWN = last
    raise RuntimeError(f"OAK API ochilmadi: {path} — {last}")


def oak_item(raw: dict) -> tuple[dict, str]:
    """API'dagi e'lonni bot tushunadigan ko'rinishga keltiradi."""
    fields = raw.get("fields") or []
    summary = "\n".join(f"{oak_norm(f.get('label', '')).rstrip(':')}: {oak_norm(f.get('value', ''))}"
                        for f in fields if f.get("value"))
    pid = int(raw["id"])
    href = raw.get("href") or f"/himoya-elonlari/{pid}"
    item = {"id": pid, "title": oak_norm(raw.get("title", "")).rstrip(" ."), "date": raw.get("date", ""),
            "summary": summary, "person": oak_norm(raw.get("person", "")), "url": BASE + href, "api": True}
    if raw.get("sections") is not None:          # to'liq tafsilot (ma'lumotnoma uchun)
        item["full"] = summary
        item["content_html"] = oak_detail_html(raw)
    section = SOURCES.get(OAK_LISTS.get(int(raw.get("list") or 8), "/page/8"), SOURCES["/page/8"])
    return item, section


def oak_detail_html(d: dict) -> str:
    """Ma'lumotnoma (PDF) uchun e'lon matni: umumiy ma'lumotlar va bo'limlar."""
    e = lambda t: html.escape(oak_norm(t), quote=False)  # noqa: E731
    parts = []
    if d.get("generalTitle"):
        parts.append(f"<p><strong>I. {e(d['generalTitle'])}.</strong></p>")
    for f in d.get("fields") or []:
        if f.get("value"):
            parts.append(f"<p><strong>{e(f.get('label', '')).rstrip(':')}:</strong> {e(f['value'])}</p>")
    roman = ["II", "III", "IV", "V", "VI", "VII", "VIII"]
    n = 0
    for sec in d.get("sections") or []:
        title = sec.get("title") or ""
        if title:
            parts.append(f"<p><strong>{roman[n] if n < len(roman) else ''}. {e(title)}:</strong></p>")
            n += 1
        for para in sec.get("paragraphs") or []:
            if isinstance(para, str) and para.strip():
                parts.append(f"<p>{e(para)}</p>")
    return "\n".join(parts)


def oak_detail(pid: int) -> tuple[dict, str] | None:
    d = oak_get(f"/api/elonlar/{pid}")
    return oak_item(d) if d.get("id") else None


def oak_alert_failure(err: str) -> None:
    """OAK'dan e'lon olinmadi. Ikki xil holat:
    • tarmoq/DNS/sayt serveri ishlamayapti — bu vaqtinchalik: xabar faqat OAK_DOWN_ALERT_MIN daqiqadan
      ko'proq davom etsa yuboriladi, sayt tiklanganda "yana ishlayapti" xabari keladi;
    • sayt javob beryapti, lekin tuzilishi o'zgargan — darhol (kuniga bir marta) xabar."""
    now = datetime.now(timezone.utc)
    if is_net_error(err):
        since = STATE.setdefault("oak_down_since", now.isoformat())
        mins = (now - datetime.fromisoformat(since)).total_seconds() / 60
        log.warning("OAK sayti ochilmayapti (%.0f daqiqadan beri) — UzA bilan davom etamiz", mins)
        if mins >= OAK_DOWN_ALERT_MIN and not STATE.get("oak_down_alerted"):
            STATE["oak_down_alerted"] = now.isoformat()
            dns = "DNS (domen manzili) topilmayapti" if ("resolve" in err or "NameResolution" in err) else "sayt javob bermayapti"
            alert_admins("⚠️ <b>OAK sayti " + f"{mins // 60:.0f} soat {mins % 60:.0f} daqiqadan beri ochilmayapti</b>"
                         f" ({dns}).\n\nBu sayt yoki internet tomonidagi vaqtinchalik nosozlik, botning xatosi emas. "
                         "Bot har tekshiruvda qayta urinadi, sayt ochilishi bilan qolib ketgan e’lonlar avtomatik chiqadi. "
                         f"UzA e’lonlari chiqishda davom etadi.\n\n<i>Eslatma: {MAX_AGE_DAYS} kundan eski bo‘lib qolgan e’lonlar chiqmaydi.</i>")
        return
    last = STATE.get("oak_fail_alert", "")
    if last < (now - timedelta(hours=24)).isoformat():
        STATE["oak_fail_alert"] = now.isoformat()
        alert_admins("⚠️ <b>OAK saytidan e’lonlarni o‘qib bo‘lmayapti.</b>\n\nSayt ochilyapti, lekin javobi kutilganidek emas — "
                     "sayt tuzilishi o‘zgargan bo‘lishi mumkin. UzA e’lonlari chiqishda davom etadi.\n\nXato: <code>"
                     + html.escape(err[:250]) + "</code>")


def oak_alive() -> None:
    """OAK ishlayapti — nosozlik belgilarini tozalaymiz, avval xabar berilgan bo'lsa "tiklandi" deymiz."""
    since = STATE.pop("oak_down_since", None)
    if STATE.pop("oak_down_alerted", None) and since:
        mins = (datetime.now(timezone.utc) - datetime.fromisoformat(since)).total_seconds() / 60
        alert_admins(f"✅ <b>OAK sayti yana ishlayapti</b> ({mins // 60:.0f} soat {mins % 60:.0f} daqiqa ochilmadi). "
                     "Qolib ketgan e’lonlar kanalga chiqarilmoqda.")
    STATE.pop("oak_fail_alert", None)


def collect(seen: set[int], deep: bool, full: bool = False) -> list[tuple[dict, str]]:
    """OAK'dagi kanalda hali chiqmagan, START_DATE dan keyingi e'lonlarni yig'adi (yangi sayt API'si).
    Oddiy tekshiruv: har ro'yxatning 1-3 sahifasi (ko'p yangi e'lon bo'lsa — tanish e'longacha).
    Chuqur tekshiruv: oxirgi OAK_DEEP_DAYS kun (navbat bo'lsa — DEEP_DAYS). To'liq: START_DATE gacha.
    Har qanday holatda MAX_AGE_DAYS kundan eski e'lon olinmaydi."""
    start = age_start(parse_date(START_DATE))
    global OAK_DOWN
    if not OAK_DOWN and not dns_ok("oak.uz"):
        OAK_DOWN = "Failed to resolve 'oak.uz' (DNS javob bermadi)"
    if OAK_DOWN:
        oak_alert_failure(OAK_DOWN)
        return []
    days = DEEP_DAYS if STATE.get("backlog") else OAK_DEEP_DAYS
    bound = start if full or not deep else max(start, today_uz() - timedelta(days=days))
    limit = FULL_MAX_PAGES if full else DEEP_MAX_PAGES * 2
    found = {}
    for lst in OAK_LISTS:
        for page in range(1, limit + 1):
            try:
                rows = (oak_get("/api/elonlar", {"list": lst, "page": page}) or {}).get("items") or []
            except RuntimeError as e:
                log.error(e)
                if page == 1 and lst == 8:
                    oak_alert_failure(str(e))
                break
            if not rows:
                if page == 1 and lst == 8:
                    oak_alert_failure("e’lonlar ro‘yxati bo‘sh keldi")
                break
            if lst == 8 and page == 1:
                oak_alive()                                   # ishlayapti
            known, dates = 0, []
            for raw in rows:
                try:
                    it, section = oak_item(raw)
                except Exception as ex:  # noqa: BLE001
                    log.warning("OAK e'loni o'qilmadi (%s): %s", raw.get("id"), ex)
                    continue
                d = parse_date(it["date"])
                if d:
                    dates.append(d)
                if it["id"] in seen:
                    known += 1
                    note_person(it)
                    continue
                if d is None or d < start:          # sanasiz yoki muddati o‘tgan (2 kundan eski) — chiqmaydi
                    continue
                found.setdefault(it["id"], (it, section))
            # Kun chegarasidan o'tdik — lekin sahifadagi hamma e'lon chiqmagan bo'lsa, tanish e'longacha davom etamiz
            # (aks holda chiqmagan e'lonlar ketma-ketligi o'rtada uzilib, eskiroqlari hech qachon topilmay qoladi)
            if dates and min(dates) < bound and (known > 0 or full or min(dates) < start):
                break
            # Oddiy tekshiruvda 3-sahifadan keyin faqat sahifadagi hamma e'lon yangi bo'lsa davom etamiz
            if not deep and page >= MAX_PAGES and known > 0:
                break
            time.sleep(0.25)                      # saytga ortiqcha yuk bermaslik uchun
    # Eskidan yangiga: avval sana, keyin raqam bo'yicha
    return sorted(found.values(),
                  key=lambda x: (parse_date(x[0]["date"]) or date.max, x[0]["id"]))


FORCE_IDS = os.environ.get("FORCE_IDS", "")
UZA_ENABLED = os.environ.get("UZA_ENABLED", "1") != "0"
# OAK va UzA postlari mustaqil: bir odam ikkala saytda bo'lsa ham, har biri o'z posti bilan chiqadi
# va OAK postiga hech narsa qo'shilmaydi. "1" qilinsa — takrorlar bitta postga birlashtiriladi.
MERGE_SOURCES = os.environ.get("MERGE_SOURCES", "0") == "1"
MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME", "") == "workflow_dispatch"


def item_from_page(pid: int) -> tuple[dict, str] | None:
    """OAK e'lonini raqami bo'yicha (yangi sayt API'sidan) oladi — qo'lda yuborish uchun."""
    return oak_detail(pid)


def is_silent(item: dict) -> bool:
    d = parse_date(item.get("date", ""))
    return bool(d and (today_uz() - d).days > SILENT_AFTER_DAYS)


# ======================= Admin buyruqlari (Telegram) =======================
# Bot har ishga tushganda o'ziga yozilgan xabarlarni o'qiydi va admin buyruqlarini bajaradi:
#   /yubor 32715,u920572 — e'lonni raqami bo'yicha yuborish   /holat — holat
#   /tekshir — tekshiruv natijasi                              /start, /yordam — yordam

ADMIN_IDS = {x.strip() for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
ADMIN_HELP = (
    "🤖 <b>Tezkor OAK — admin buyruqlari</b>\n\n"
    "/yubor 32715 — OAK e’lonini kanalga yuborish\n"
    "/yubor u920572 — UzA e’lonini yuborish\n"
    "/yubor 32715,u920572 — bir nechtasini birga\n"
    "/tekshir (🔄 Tekshir) — ikkala saytni to‘liq tekshirib, kanalda chiqmagan barcha e’lonlarni chiqarish\n"
    "/holat — bot holati va oxirgi postlar\n\n"
    "👥 <b>Mijozlarni kuzatish:</b>\n"
    "/kuzat Familiya Ism Otasining_ismi @username — e’loni chiqqanda mijozga xabar beriladi\n"
    "/ruyxat — kuzatuvdagi mijozlar\n"
    "/ochir 3 — №3 ni ro‘yxatdan o‘chirish\n\n"
    "⏱ Buyruqlar botning navbatdagi ishga tushishida bajariladi (odatda 15 daqiqa ichida). "
    "Shoshilinch bo‘lsa — GitHub’da <b>Run workflow</b> ni bosing."
)


ADMIN_KEYBOARD = json.dumps({"keyboard": [[{"text": "🔄 Tekshir"}, {"text": "📊 Holat"}],
                                          [{"text": "👥 Ro‘yxat"}]],
                             "resize_keyboard": True, "is_persistent": True})
BUTTONS = {"🔄 tekshir": "/tekshir", "📊 holat": "/holat", "👥 ro‘yxat": "/ruyxat"}


USER_KEYBOARD = json.dumps({"keyboard": [[{"text": "📋 Mening ro‘yxatim"}]], "resize_keyboard": True,
                            "is_persistent": True, "input_field_placeholder": "Familiya Ism Otasining ismi"})
USER_BUTTONS = {"📋 mening ro‘yxatim": "/mening", "📋 mening ro'yxatim": "/mening"}
USER_HELP = (
    "👋 Assalomu alaykum! Bu — <b>Tezkor OAK e’lonlar</b> boti.\n\n"
    "🔔 <b>E’loningizni kuzatib boramiz.</b> Familiya, ism va otangizning ismini yozib yuboring:\n"
    "<code>Rasulova Ra’no Abdullayevna</code>\n\n"
    "Bir nechta odamni kuzatish uchun har birini yangi qatordan yozing. Istalgan vaqtda yana qo‘shishingiz mumkin.\n\n"
    "Dissertatsiya himoyasi haqidagi e’lon OAK yoki UzA saytida chop etilishi bilan shu yerga e’lon va "
    "ma’lumotnomani yuboramiz. 🎓\n\n"
    "📋 /mening — kuzatuvdagi ismlaringiz\n"
    "🗑 /ochir 2 — №2 ni ro‘yxatdan o‘chirish\n\n"
    "⏱ Bot javobi 10 daqiqa ichida keladi.\n"
    "📢 Barcha himoya e’lonlari: {channel}"
)


def tg_reply(chat_id, text: str) -> None:
    kb = ADMIN_KEYBOARD if str(chat_id) in ADMIN_IDS else USER_KEYBOARD
    try:
        _tg("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": True, "reply_markup": kb})
    except RuntimeError as e:
        log.warning("Adminga javob yuborilmadi: %s", e)


def read_admin_commands() -> list[dict]:
    """Botga yozilgan yangi xabarlarni o'qiydi. Adminlarning buyruqlarini qaytaradi; mijozlar havolasini
    (Start) va adminning kuzatuvga qo'shish suhbatini shu yerning o'zida bajaradi."""
    if not BOT_TOKEN:
        return []
    try:
        updates = _tg("getUpdates", {"offset": STATE.get("tg_offset", 0), "timeout": 0,
                                     "allowed_updates": json.dumps(["message"])})
    except RuntimeError as e:
        if "409" in str(e):                       # webhook o'rnatilgan bo'lsa — o'chiramiz
            _tg("deleteWebhook", {})
            log.info("Telegram webhook o'chirildi, buyruqlar keyingi safar o'qiladi")
        else:
            log.warning("Buyruqlarni o'qib bo'lmadi: %s", e)
        return []
    cmds, told = [], set()
    pending = PRIV.setdefault("pending", {})                 # admin → "Familiya Ism" (kontakt kutilmoqda) — shifrlangan
    for upd in updates or []:
        STATE["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            continue
        user = msg.get("from") or {}
        uid = str(user.get("id", ""))
        if user.get("username"):                              # @username → chat (mijozni topish uchun)
            PRIV["users"][user["username"].lower()] = chat["id"]
        text = BUTTONS.get((msg.get("text") or "").strip().lower(), (msg.get("text") or "").strip())

        # Mijoz shaxsiy havolani bosdi
        if text.startswith("/start ") and handle_start_payload(chat["id"], text.split(maxsplit=1)[1]):
            continue

        if uid not in ADMIN_IDS:
            user_message(chat["id"], uid, user.get("username", ""), text)
            continue

        # Admin: kuzatuvga qo'shishning 2-qadami — kontakt (kartochka, @username yoki telefon)
        if uid in pending and not text.startswith("/"):
            contact = ""
            if msg.get("contact"):
                c = msg["contact"]
                contact = "+" + c.get("phone_number", "").lstrip("+")
                if c.get("user_id"):
                    contact += f" (id {c['user_id']})"
            elif re.match(r"^@\w{4,}$|^\+?\d[\d\s-]{7,}$", text):
                contact = text
            if contact:
                watch_add(chat["id"], pending.pop(uid), contact)
            else:
                tg_reply(chat["id"], "Kontaktni yuboring: <code>@username</code>, telefon raqam yoki kontakt kartochkasi.")
            continue
        if not text.startswith("/"):
            continue
        parts = text.split(maxsplit=1)
        cmd, arg = parts[0].lower().split("@")[0], (parts[1] if len(parts) > 1 else "")
        if cmd == "/kuzat":
            m = re.search(r"(@\w{4,}|\+?\d[\d\s-]{7,})\s*$", arg)
            if m:
                watch_add(chat["id"], arg[:m.start()].strip(), m.group(1).strip())
            elif arg.strip():
                pending[uid] = arg.strip()
                tg_reply(chat["id"], f"👤 <b>{html.escape(arg.strip())}</b>\n\nEndi uning Telegram kontaktini yuboring: "
                                     "<code>@username</code>, telefon raqam yoki kontakt kartochkasi.")
            else:
                tg_reply(chat["id"], "Familiya, ism va otasining ismini yozing:\n"
                                     "<code>/kuzat Rasulova Ra’no Abdullayevna @username</code>")
            continue
        if cmd in ("/ruyxat", "/royxat"):
            tg_reply(chat["id"], watch_list_text())
            continue
        if cmd == "/ochir":
            n = re.findall(r"\d+", arg)
            before = len(PRIV["watch"])
            PRIV["watch"] = [w for w in PRIV["watch"] if str(w["id"]) not in n]
            tg_reply(chat["id"], f"🗑 O‘chirildi: {before - len(PRIV['watch'])} ta.\n\n" + watch_list_text())
            continue
        cmds.append({"chat": chat["id"], "cmd": cmd, "arg": arg})
    if updates:                                   # o'qilganini Telegram'ga tasdiqlaymiz
        try:
            _tg("getUpdates", {"offset": STATE["tg_offset"], "timeout": 0, "limit": 1})
        except RuntimeError:
            pass
    return cmds


# ======================= Mijozlarni kuzatish (familiya → kontakt) =======================
# Admin: /kuzat Familiya Ism Otasining_ismi @username   → bot mijoz uchun shaxsiy havola beradi.
# Mijoz havolani bosib Start qiladi → e'loni saytga joylanganda bot unga e'lon va ma'lumotnomani yuboradi.

BOT_USERNAME = ""


def name_tokens(name: str) -> list[str]:
    """Ismni solishtirish uchun yagona ko'rinishga keltiradi: lotin/kirill/yangi alifbo va rus uslubidagi
    yozuv (Xo‘jayev / Xujayev / Khodjaev / Ходжаев / Hojayev) bir xil bo'ladi."""
    return [re.sub(r"ning$", "", w) for w in re.findall(r"[a-z]+", _norm_text(name))]


def text_tokens(text: str) -> list[str]:
    """Butun matnni solishtirish uchun (raqamlar ham hisobga olinadi — himoya sanasi/vaqti o'zgarsa, matn boshqa)."""
    return re.findall(r"[a-z0-9]+", _norm_text(text))


def _norm_text(name: str) -> str:
    t = to_latin(name or "").lower()
    t = unicodedata.normalize("NFKD", t)                 # qolgan urg'uli harflar (ü, á, İ ...) → oddiy harf
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[‘’'ʻ`ʼ´‛ʹ′]", "", t)                   # o‘, g‘ dagi tutuq belgisi (har xil shakli)
    t = re.sub(r"\b(qizi|qizining|kizi|ogli|oglining|ugli|uli|ning)\b", " ", t)
    t = t.replace("kh", "h").replace("x", "h").replace("dzh", "j").replace("dj", "j").replace("zh", "j")
    t = t.replace("q", "k").replace("ye", "e").replace("yo", "o").replace("yu", "u").replace("ya", "a").replace("ts", "s")
    return re.sub(r"[aou]", "o", t)                      # rus/o‘zbek yozuvida o, u, a almashadi


def names_match(watch_name: str, item_name: str) -> bool:
    """Kuzatuvdagi ism e'londagi ismga mosmi. Quyidagi yozilishlar hisobga olinadi:
      Familiya Ism Otasining_ismi | Familiya Ism | Ism Otasining_ismi (familiyasiz) | Ism Familiya (teskari)."""
    a, b = name_tokens(watch_name), name_tokens(item_name)
    if len(a) < 2 or len(b) < 2:
        return False

    def pat(x: str, y: str) -> bool:           # otasining ismi: "Zafarali" = "Zafaraliyevich" = "Zafarali o‘g‘li"
        return x[:5] == y[:5]

    if a[0] == b[0] and a[1] == b[1]:          # familiya + ism
        return pat(a[2], b[2]) if len(a) >= 3 and len(b) >= 3 else True
    if len(a) == 2 and len(b) >= 3 and a[0] == b[1] and pat(a[1], b[2]):
        return True                            # "Nuriddin Zafarali o‘g‘li" ↔ "Qo‘ysinaliyev Nuriddin Zafarali o‘g‘li"
    if len(b) == 2 and len(a) >= 3 and a[1] == b[0] and pat(a[2], b[1]):
        return True                            # kuzatuvda familiya bor, e'londa yo'q
    if len(a) == 2 and a[0] == b[1] and a[1] == b[0]:
        return True                            # "Nuriddin Qo‘ysinaliyev" (teskari tartib)
    return False


def watch_link(w: dict) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=w{w['code']}" if BOT_USERNAME else f"/start w{w['code']}"


def resolve_contact(w: dict) -> None:
    """@username orqali kontaktni chat raqamiga bog'lash (agar u botni oldin ishga tushirgan bo'lsa)."""
    if not w.get("chat") and w.get("contact", "").startswith("@"):
        cid = PRIV["users"].get(w["contact"][1:].lower())
        if cid:
            w["chat"] = cid


def deliver(w: dict, ev: dict) -> bool:
    """Mijozga xabar: tabrik + kanaldagi e'lon + ma'lumotnoma (forward)."""
    if not w.get("chat"):
        return False
    try:
        tg_reply(w["chat"], f"🎉 <b>E’loningiz chop etildi!</b>\n\n"
                            f"👤 {html.escape(w['name'])}\n🌐 Manba: <b>{ev['src']}</b>\n"
                            f"📅 Sana: {ev.get('date', '')}\n🔗 {ev['url']}\n\n"
                            f"Kanal: {html.escape(CHANNEL_SIGNATURE or '')}")
        for mid in (ev.get("msg"), ev.get("pdf")):
            if mid:
                _tg("forwardMessage", {"chat_id": w["chat"], "from_chat_id": CHANNEL_ID, "message_id": mid})
        return True
    except RuntimeError as e:
        log.warning("Mijozga yuborilmadi (%s): %s", w["name"], e)
        return False


def notify_watchers(item: dict, res: dict) -> None:
    """Yangi e'lon kuzatuvdagi familiyaga mos kelsa — mijozga va adminga xabar beramiz."""
    if not PRIV.get("watch"):
        return
    item_name = get_info(item).get("name", "")
    if not item_name:
        return
    src = "UzA" if item.get("source") == "uza" else "OAK"
    sent_to = set()                               # bitta e'lon bitta odamga bir marta boradi
    for w in PRIV["watch"]:
        if src in w.get("done", []) or not names_match(w["name"], item_name):
            continue
        ev = {"src": src, "url": item["url"], "date": item.get("date", ""),
              "msg": res.get("msg"), "pdf": res.get("pdf")}
        resolve_contact(w)
        w.setdefault("done", []).append(src)
        if w.get("chat") and w["chat"] in sent_to:
            continue                              # shu foydalanuvchining boshqa yozuvi bilan allaqachon yuborildi
        if deliver(w, ev):
            sent_to.add(w["chat"])
            alert_admins(f"✅ <b>{html.escape(w['name'])}</b> — {src} e’loni chiqdi va "
                         f"{html.escape(w.get('contact') or 'mijoz')}ga yuborildi.")
        else:
            w.setdefault("missed", []).append(ev)
            alert_admins(f"📢 <b>{html.escape(w['name'])}</b> — {src} e’loni chiqdi, lekin mijoz botga hali "
                         f"ulanmagan.\nUnga shu havolani yuboring — Start bosishi bilan e’lonni oladi:\n"
                         f"{watch_link(w)}")


NAME_LINE_RE = re.compile(r"^[A-Za-zА-Яа-яЁёЎўҚқҒғҲҳŞşÇçÖöĞğÑñıʻʼ‘’'`\- ]{4,100}$")


def looks_like_name(line: str) -> bool:
    return bool(NAME_LINE_RE.match(line)) and 2 <= len(line.split()) <= 6 and len(name_tokens(line)) >= 2


def tidy_name(raw: str) -> str:
    """Ismni odatiy ko'rinishga keltiradi: kirill/yangi alifbo → lotin, BOSH HARF → Bosh harf."""
    name = to_latin(re.sub(r"\s+", " ", raw).strip(" .,;"))
    name = re.sub(r"['`ʼʻ]", "’", name).replace("o’", "o‘").replace("O’", "O‘").replace("g’", "g‘").replace("G’", "G‘")
    words = []
    for w in name.split():
        if w.isupper() or w.islower():
            w = w[:1].upper() + w[1:].lower()
        words.append(w)
    if len(words) >= 2 and len(words[-1]) > 7 and words[-1].lower().endswith("ning"):
        words[-1] = words[-1][:-4]                # "...Xayrullayevnaning" → "...Xayrullayevna", "qizining" → "qizi"
    name = " ".join(words)
    return re.sub(r"\b(Qizi|O‘g‘li)\b", lambda m: m.group(1).lower(), name)


def user_watches(uid: str) -> list[dict]:
    return [w for w in PRIV["watch"] if w.get("owner") == uid]


def same_person(a: str, b: str) -> bool:
    return names_match(a, b) and names_match(b, a)


def user_list_text(uid: str) -> str:
    ws = user_watches(uid)
    if not ws:
        return ("📋 Sizda kuzatuvdagi ism yo‘q.\n\nFamiliya, ism va otasining ismini yozib yuboring:\n"
                "<code>Rasulova Ra’no Abdullayevna</code>")
    lines = [f"📋 <b>Kuzatuvdagi ismlaringiz ({len(ws)} ta)</b>", ""]
    for n, w in enumerate(ws, 1):
        done = ", ".join(w.get("done", []))
        lines.append(f"{n}. <b>{html.escape(w['name'])}</b> — " + (f"✅ chiqdi: {done}" if done else "⏳ kutilmoqda"))
    lines += ["", "O‘chirish: <code>/ochir 1</code> (bir nechtasi: <code>/ochir 1 3</code>)"]
    return "\n".join(lines)


def user_add(chat_id, uid: str, username: str, names: list[str]) -> None:
    """Foydalanuvchi o'zi kiritgan ismlarni kuzatuvga oladi (soni cheklanmaydi, takrorlar qo'shilmaydi)."""
    import secrets
    if not DATA_KEY:
        tg_reply(chat_id, "⚠️ Kuzatuv xizmati vaqtincha ishlamayapti. Keyinroq urinib ko‘ring.")
        return
    added, dup = [], []
    for raw in names:
        name = tidy_name(raw)
        if any(same_person(w["name"], name) for w in user_watches(uid)):
            dup.append(name)
            continue
        w = {"id": max([x["id"] for x in PRIV["watch"]] + [0]) + 1, "name": name,
             "contact": f"@{username}" if username else f"id {uid}", "chat": chat_id, "owner": uid,
             "code": secrets.token_hex(4), "done": [], "missed": [], "added": today_uz().isoformat()}
        PRIV["watch"].append(w)
        added.append(w)
    msg = []
    if added:
        msg.append(f"✅ <b>Kuzatuvga olindi: {len(added)} ta</b>")
        msg += [f"{n}. {html.escape(w['name'])}" for n, w in enumerate(added, 1)]
        msg += ["", "E’lon OAK yoki UzA saytida chop etilishi bilan shu yerga e’lon va ma’lumotnomani yuboramiz. 🎓",
                f"📋 Jami kuzatuvda: {len(user_watches(uid))} ta"]
    if dup:
        msg += (["", ""] if msg else []) + ["👍 Allaqachon kuzatuvda: " + ", ".join(html.escape(d) for d in dup)]
    if added:
        msg += ["", "ℹ️ Kuzatuv bundan keyin chiqadigan e’lonlar uchun ishlaydi. Avval chiqqan e’lonni kanaldan "
            f"qidiring: {html.escape(CHANNEL_SIGNATURE or '')}"]
    tg_reply(chat_id, "\n".join(msg).strip())
    if added:
        who = f"@{username}" if username else f"id {uid}"
        alert_admins(f"🆕 Foydalanuvchi {html.escape(who)} kuzatuvga qo‘shdi ({len(added)} ta):\n"
                     + "\n".join(f"№{w['id']}. {html.escape(w['name'])}" for w in added))


def user_message(chat_id, uid: str, username: str, text: str) -> None:
    """Oddiy foydalanuvchi xabari: ism(lar) — buyruqsiz, har biri yangi qatorda; /mening, /ochir, /start."""
    text = USER_BUTTONS.get(text.strip().lower(), text)
    channel = html.escape(CHANNEL_SIGNATURE or "")
    if not text.startswith("/"):
        lines = [l.strip(" .,;-•") for l in text.splitlines() if l.strip()]
        names = [l for l in lines if looks_like_name(l)]
        if names:
            user_add(chat_id, uid, username, names)
            bad = [l for l in lines if l not in names]
            if bad:
                tg_reply(chat_id, "⚠️ Bu qatorlar ism sifatida tanilmadi:\n" + "\n".join(html.escape(b[:80]) for b in bad)
                         + "\n\nFamiliya, ism va otasining ismini harflar bilan yozing.")
        elif text.strip():
            tg_reply(chat_id, USER_HELP.format(channel=channel))
        return
    parts = text.split(maxsplit=1)
    cmd, arg = parts[0].lower().split("@")[0], (parts[1] if len(parts) > 1 else "")
    if cmd == "/kuzat" and arg.strip():
        user_message(chat_id, uid, username, arg)
    elif cmd in ("/mening", "/ruyxat", "/royxat"):
        tg_reply(chat_id, user_list_text(uid))
    elif cmd == "/ochir":
        ws = user_watches(uid)
        nums = {int(x) for x in re.findall(r"\d+", arg)}
        drop = {ws[n - 1]["id"] for n in nums if 1 <= n <= len(ws)}
        PRIV["watch"] = [w for w in PRIV["watch"] if w["id"] not in drop]
        tg_reply(chat_id, (f"🗑 O‘chirildi: {len(drop)} ta.\n\n" if drop else "Raqamni yozing: <code>/ochir 1</code>\n\n")
                 + user_list_text(uid))
    else:                                         # /start, /yordam va boshqalar
        tg_reply(chat_id, USER_HELP.format(channel=channel))


BOT_PROFILE_VERSION = 1


def setup_bot_profile() -> None:
    """Bot tavsifi va buyruqlar menyusi — Telegram ularni bot uxlab turganda ham darhol ko'rsatadi."""
    if STATE.get("bot_profile") == BOT_PROFILE_VERSION:
        return
    try:
        _tg("setMyDescription", {"description": (
            "🔔 Dissertatsiya himoyangiz haqidagi e’lon OAK yoki UzA saytida chop etilishi bilan xabar beramiz.\n\n"
            "Start bosing va familiya, ism, otangizning ismini yozib yuboring. Bir nechta odamni kuzatish uchun "
            "har birini yangi qatordan yozing.\n\n⏱ Javob 10 daqiqa ichida keladi.")})
        _tg("setMyShortDescription", {"short_description":
            "OAK va UzA’dagi dissertatsiya himoyasi e’lonlari. Ismingizni yozing — e’loningiz chiqqanda xabar beramiz."})
        _tg("setMyCommands", {"commands": json.dumps([
            {"command": "mening", "description": "Kuzatuvdagi ismlarim"},
            {"command": "ochir", "description": "Ismni ro‘yxatdan o‘chirish (masalan: /ochir 1)"},
            {"command": "start", "description": "Yordam"}])})
        for aid in ADMIN_IDS:
            _tg("setMyCommands", {"scope": json.dumps({"type": "chat", "chat_id": int(aid)}), "commands": json.dumps([
                {"command": "tekshir", "description": "To‘liq tekshiruv"},
                {"command": "holat", "description": "Bot holati"},
                {"command": "yubor", "description": "E’lonni raqami bo‘yicha yuborish"},
                {"command": "kuzat", "description": "Mijozni kuzatuvga qo‘shish"},
                {"command": "ruyxat", "description": "Kuzatuvdagi barcha ismlar"},
                {"command": "ochir", "description": "Kuzatuvdan o‘chirish"}])})
        STATE["bot_profile"] = BOT_PROFILE_VERSION
        log.info("Bot tavsifi va buyruqlar menyusi o'rnatildi")
    except RuntimeError as e:
        log.warning("Bot tavsifini o'rnatib bo'lmadi: %s", e)


def watch_add(chat_id, name: str, contact: str) -> None:
    import secrets
    if not DATA_KEY:
        tg_reply(chat_id, "⚠️ Avval GitHub’da <b>DATA_KEY</b> secret’ini qo‘shing — mijozlar ma’lumoti "
                          "shifrlangan holda saqlanishi uchun kerak.")
        return
    if len(name_tokens(name)) < 2:
        tg_reply(chat_id, "Familiya va ismni to‘liq yozing, masalan:\n<code>Rasulova Ra’no Abdullayevna</code>")
        return
    w = {"id": max([x["id"] for x in PRIV["watch"]] + [0]) + 1, "name": tidy_name(name), "contact": contact.strip(),
         "chat": 0, "code": secrets.token_hex(4), "done": [], "missed": [], "added": today_uz().isoformat()}
    resolve_contact(w)
    PRIV["watch"].append(w)
    status = ("✅ Mijoz botga allaqachon ulangan — e’lon chiqishi bilan xabar oladi."
              if w["chat"] else
              "📨 Mijozga shu havolani yuboring. U <b>Start</b> ni bosishi bilan ulanadi:\n" + watch_link(w))
    tg_reply(chat_id, f"👤 Kuzatuvga qo‘shildi (№{w['id']}):\n<b>{html.escape(w['name'])}</b>\n"
                      f"📞 Kontakt: {html.escape(w['contact'] or '—')}\n\n{status}")


def watch_list_text() -> str:
    if not PRIV["watch"]:
        return "👥 Kuzatuv ro‘yxati bo‘sh.\n\nQo‘shish: <code>/kuzat Familiya Ism Otasining_ismi @username</code>"
    lines = ["👥 <b>Kuzatuvdagi mijozlar</b>", ""]
    for w in PRIV["watch"]:
        st = ("👤 o‘zi qo‘shgan" if w.get("owner") else "✅ ulangan") if w.get("chat") else "⏳ Start bosmagan"
        done = ", ".join(w.get("done", [])) or "—"
        lines.append(f"№{w['id']}. <b>{html.escape(w['name'])}</b> — {html.escape(w.get('contact') or '—')}\n"
                     f"     {st} | chiqqan e’lonlar: {done}")
    lines += ["", "O‘chirish: <code>/ochir 3</code>"]
    return "\n".join(lines)


def handle_start_payload(chat_id, payload: str) -> bool:
    """Mijoz shaxsiy havolani bosdi: /start w<kod> → kuzatuvga ulaymiz va kutib turgan e'lonlarni yuboramiz."""
    if not payload.startswith("w"):
        return False
    w = next((x for x in PRIV["watch"] if x["code"] == payload[1:]), None)
    if not w:
        tg_reply(chat_id, "Havola eskirgan yoki noto‘g‘ri. Kanal admini bilan bog‘laning.")
        return True
    w["chat"] = chat_id
    tg_reply(chat_id, f"✅ <b>{html.escape(w['name'])}</b>, siz ro‘yxatga olindingiz!\n\n"
                      f"Dissertatsiya himoyangiz haqidagi e’lon OAK yoki UzA saytida chop etilishi bilan "
                      f"shu yerga xabar yuboraman. 🎓")
    for ev in w.get("missed", []):
        deliver(w, ev)
    w["missed"] = []
    alert_admins(f"🔗 <b>{html.escape(w['name'])}</b> botga ulandi.")
    return True


def admin_status() -> str:
    def fmt(iso):
        try:
            d = datetime.fromisoformat(iso) + timedelta(hours=5)
            return d.strftime("%d.%m %H:%M")
        except (ValueError, TypeError):
            return "—"
    c = STATE.get("counts", {})
    found, f_oak = c.get("found", 0), c.get("found_oak", 0)
    left, l_oak = c.get("left", 0), c.get("left_oak", 0)
    lines = ["📊 <b>Bot holati</b>", ""]
    if STATE.get("last_error"):
        lines += ["❌ <b>Muammo:</b> " + explain_error(STATE["last_error"]), ""]
    lines += [f"🕒 Oxirgi tekshiruv: {fmt(STATE.get('last_run', ''))}",
             "",
             "📭 <b>Kanalda chiqmagan e’lonlar</b>" + (" (to‘liq tekshiruv)" if c.get("full") else "") + ":",
             f"   🔎 Topildi: <b>{found}</b> ta  (OAK: {f_oak}, UzA: {found - f_oak})",
             f"   📤 Hozir yuborildi: <b>{c.get('posted', 0)}</b> ta"]
    if c.get("dups"):
        lines.append(f"   ♻️ Takror (UzA’dagi boshqa yozuvdagi nusxasi): <b>{c['dups']}</b> ta — chiqarilmadi")
    if left:
        lines.append(f"   📬 Qoldi: <b>{left}</b> ta  (OAK: {l_oak}, UzA: {left - l_oak}) — keyingi tekshiruvlarda chiqadi")
    else:
        lines.append("   ✅ Qoldi: <b>0</b> — barcha e’lonlar kanalda")
    lines += ["",
              f"🧠 Xotirada: OAK {len(STATE.get('mem', {}).get('oak', {}))} ta, UzA {len(STATE.get('mem', {}).get('uza', {}))} ta "
              f"({MAX_AGE_DAYS} kundan eskisi o‘zi o‘chadi)",
              f"📅 Kuzatuv: OAK — {START_DATE} dan, UzA — {UZA_START_DATE} dan"]
    recent = STATE.get("recent", [])
    if recent:
        lines += ["", "🆕 <b>Oxirgi postlar:</b>"]
        for r in recent[-5:][::-1]:
            lines.append(f"• {fmt(r['t'])} — <a href=\"{r['url']}\">{html.escape(r['title'][:60])}</a>")
    return "\n".join(lines)


def remember_post(item: dict, res: dict) -> None:
    """Kanaldagi post raqamini eslab qolamiz — kelajakda postni tahrirlash kerak bo'lsa ishlatiladi."""
    key = f"{'u' if item.get('source') == 'uza' else ''}{item['id']}"
    posts = STATE.setdefault("posts", {})
    posts[key] = {"m": res.get("msg"), "p": int(bool(res.get("photo"))), "f": res.get("pdf", 0),
                  "d": today_uz().isoformat()}


def note_post(item: dict) -> None:
    """Oxirgi postlar ro'yxati (/holat uchun)."""
    rec = STATE.setdefault("recent", [])
    rec.append({"t": datetime.now(timezone.utc).isoformat(), "url": item["url"],
                "title": to_latin(item.get("title", ""))})
    del rec[:-10]


FATAL_MARKERS = ("401", "Unauthorized", "chat not found", "not a member", "was kicked",
                 "not enough rights", "need administrator rights", "CHAT_WRITE_FORBIDDEN",
                 "have no rights", "bot was blocked")


def is_fatal(err: str) -> bool:
    """Butun kanalga ta'sir qiladigan xato (token, bot kanalda emas, ruxsat yo'q) — bitta e'longa emas."""
    return any(m.lower() in err.lower() for m in FATAL_MARKERS)


def alert_admins(text: str) -> None:
    for aid in ADMIN_IDS:
        tg_reply(aid, text)


def explain_error(err: str) -> str:
    low = err.lower()
    if "401" in err or "unauthorized" in low:
        return ("🔑 <b>BOT_TOKEN ishlamayapti.</b> BotFather’dan joriy tokenni oling va GitHub’dagi "
                "<b>Settings → Secrets → BOT_TOKEN</b> ni yangilang.")
    if "chat not found" in low:
        return "📛 <b>CHANNEL_ID noto‘g‘ri.</b> GitHub’dagi CHANNEL_ID secret’ida kanal manzilini tekshiring (@tezkoroakelonlar)."
    if "not a member" in low or "kicked" in low or "rights" in low or "forbidden" in low:
        return "👮 <b>Bot kanalda admin emas yoki post yozish ruxsati yo‘q.</b> Kanal → Administrators’da botga «Post messages» ruxsatini bering."
    return "Xato matni: <code>" + html.escape(err[:300]) + "</code>"


class Memory:
    """Bir saytdan chiqarilgan e'lonlar xotirasi: {raqam: sana}. Sana — e'lon kanalga chiqqan kun
    (e'lon sanasi undan keyin bo'lsa — e'lon sanasi). Eski yozuvlarni save_state() o'chiradi."""
    def __init__(self, src: str):
        self.d = STATE.setdefault("mem", {}).setdefault(src, {})

    def __contains__(self, x) -> bool:
        return str(x) in self.d

    def __len__(self) -> int:
        return len(self.d)

    def __isub__(self, other):
        for x in other:
            self.d.pop(str(x), None)
        return self

    def add(self, x, ann_date: str = "") -> None:
        d = max(today_uz(), parse_date(ann_date or "") or date.min).isoformat()
        self.d[str(x)] = max(self.d.get(str(x), ""), d)


def migrate_memory() -> None:
    """Eski xotira (raqamlar ro'yxati + chegara raqami) → yangi "raqam → sana" xotirasi.
    Eski raqamlarga bugungi sana beriladi: KEEP_DAYS kun saqlanadi, keyin o'zi o'chadi —
    o'sha paytda ularning e'lonlari baribir muddati o‘tgan bo'ladi va qayta chiqmaydi."""
    t = today_uz().isoformat()
    mem = STATE.setdefault("mem", {})
    moved = 0
    for src, key in (("oak", "seen"), ("uza", "seen_uza")):
        m = mem.setdefault(src, {})
        for i in STATE.pop(key, None) or []:
            m.setdefault(str(i), t)
            moved += 1
    for k in ("oak_floor", "uza_floor", "floor_v1"):
        STATE.pop(k, None)
    if not STATE.get("mem_v1"):
        STATE["mem_v1"] = True
        log.info("Xotira yangi ko'rinishga o'tkazildi: %d ta yozuv (%s dan eskilari avtomatik o'chadi)",
                 moved, KEEP_DAYS)


# ---------- Takror ma'lumotni aniqlash (oxirgi KEEP_DAYS kun ichida) ----------
# Qoida: aynan bir xil ma'lumot ikkinchi marta chiqmaydi; tuzatilib qayta joylangan e'lon esa chiqadi.
#  • bir odamning e'loni boshqa yozuvda (lotin ↔ kirill) yana joylansa — bu nusxa, chiqmaydi;
#  • shu yozuvda yangi raqam bilan joylansa — matni solishtiriladi: bir xil bo'lsa chiqmaydi,
#    biror narsa o'zgargan bo'lsa (himoya sanasi, vaqti, opponent ...) — tuzatilgan e'lon sifatida chiqadi.

def id_key(item: dict) -> str:
    return f"{'u' if item.get('source') == 'uza' else ''}{item['id']}"


def person_slot(item: dict) -> str:
    """Sayt + familiya + ism + daraja (lotin/kirill/yangi alifbo/rus yozuvi farqisiz)."""
    info = get_info(item)
    toks = name_tokens(info.get("name", ""))
    if len(toks) < 2:
        return ""
    return f"{'uza' if item.get('source') == 'uza' else 'oak'}|{toks[0]} {toks[1]}|{info.get('degree', '')}"


def script_of(item: dict) -> str:
    t = " ".join([item.get("person", ""), item.get("title", ""), item.get("description", "") or "",
                  re.sub(r"<[^>]+>", " ", item.get("content_html", "") or "")[:4000]])
    return "cyr" if len(re.findall(r"[\u0400-\u04FF]", t)) > len(re.findall(r"[A-Za-z]", t)) else "lat"


def content_print(item: dict) -> str:
    """E'lonning to'liq matnidan qisqa "barmoq izi". Yozuv farqlari hisobga olinmaydi, raqamlar hisobga olinadi."""
    if item.get("api") and not item.get("content_html"):
        enrich(item)
    body = re.sub(r"<[^>]+>", " ", item.get("content_html", "") or "") or item.get("full") or item.get("summary") or ""
    info = get_info(item)
    toks = text_tokens(" ".join([info.get("name", ""), info.get("degree", ""), html.unescape(body)]))
    return hashlib.sha1(" ".join(toks).encode()).hexdigest()[:16] if len(toks) >= 8 else ""


def print_of(ik: str) -> str:
    """Avval chiqqan e'lonning barmoq izi (saqlanmagan bo'lsa — saytdan o'qib hisoblaymiz)."""
    rec = STATE.setdefault("prints", {}).get(ik)
    if rec:
        return rec.get("f", "")
    try:
        if ik.startswith("u"):
            it = find_uza(int(ik[1:]))
        else:
            got = oak_detail(int(ik))
            it = got[0] if got else None
    except Exception as ex:  # noqa: BLE001
        log.warning("Solishtirish uchun avvalgi e'lon (%s) o'qilmadi: %s", ik, ex)
        raise RuntimeError("avvalgi e'lon o'qilmadi — keyingi tekshiruvda qayta urinamiz") from None
    fp = content_print(it) if it else ""
    STATE["prints"][ik] = {"d": today_uz().isoformat(), "f": fp}
    return fp


def patronym(item: dict) -> str:
    toks = name_tokens(get_info(item).get("name", ""))
    return toks[2][:4] if len(toks) >= 3 else ""


def note_person(item: dict, fp: str = "") -> None:
    """Kanalda bor e'lonni eslab qolamiz: kimniki, qaysi yozuvda, matnining barmoq izi."""
    try:
        slot = person_slot(item)
    except Exception:  # noqa: BLE001
        return
    t = today_uz().isoformat()
    if fp:
        STATE.setdefault("prints", {})[id_key(item)] = {"d": t, "f": fp}
    if not slot:
        return
    e = STATE.setdefault("persons", {}).setdefault(slot, {"d": t, "ids": {}})
    if not isinstance(e.get("ids"), dict):
        e["ids"] = {}
    e["d"] = t
    e["ids"][id_key(item)] = {"s": script_of(item), "p": patronym(item)}
    if len(e["ids"]) > 10:
        e["ids"] = dict(list(e["ids"].items())[-10:])


def repeat_reason(item: dict) -> str:
    """Bu e'lon kanalda bor ma'lumotning takrori bo'lsa — sababini qaytaradi, aks holda ""."""
    slot = person_slot(item)
    e = STATE.get("persons", {}).get(slot) if slot else None
    if not e or not isinstance(e.get("ids"), dict):
        return ""
    me, pat = id_key(item), patronym(item)
    # Shu odam: familiya + ism + daraja bir xil va otasining ismi mos (biror yozuvda yo'q bo'lsa ham mos)
    others = {i: v for i, v in e["ids"].items() if i != me and (not pat or not v.get("p") or v["p"] == pat)}
    if not others:
        return ""
    sc = script_of(item)
    same = [i for i, v in others.items() if v.get("s") == sc]
    if not same:
        return "shu e’lonning boshqa yozuvdagi (lotin/kirill) nusxasi kanalda bor"
    fp = content_print(item)
    if fp and any(print_of(i) == fp for i in same):
        return "aynan shu ma’lumot kanalda bor"
    return ""


def delete_dups(chat_id) -> None:
    msgs = STATE.get("dup_msgs", [])
    if not msgs:
        tg_reply(chat_id, "O‘chiriladigan takror post yo‘q.")
        return
    ok = bad = 0
    for i in range(0, len(msgs), 100):                  # deleteMessages — 100 tadan
        try:
            _tg("deleteMessages", {"chat_id": CHANNEL_ID, "message_ids": json.dumps(msgs[i:i + 100])})
            ok += len(msgs[i:i + 100])
        except RuntimeError as e:
            bad += len(msgs[i:i + 100])
            log.warning("Takror postlar o'chirilmadi: %s", e)
    STATE["dup_msgs"] = msgs if bad and not ok else []
    tg_reply(chat_id, f"🗑 Takror postlar o‘chirildi: {ok // 2} ta." if ok else
             "❌ O‘chirib bo‘lmadi. Kanal → Administrators → botga <b>Delete messages</b> ruxsatini bering va qayta yozing "
             "(postlar chiqqanidan 48 soat o‘tmagan bo‘lishi kerak).")


def run_once() -> None:
    existed = load_state()
    migrate_memory()
    save_state()                       # eski yozuvlarni darhol tozalaymiz, chegarani yangilaymiz
    seen, seen_uza = Memory("oak"), Memory("uza")
    log.info("Xotira: OAK %d ta, UzA %d ta (chegara: %s dan eskilari o'chadi)",
             len(seen), len(seen_uza), STATE["chegara"])
    # 0) Token tekshiruvi — ishlamasa, ishga tushirish QIZIL bo'lib tugaydi (yashirin qolmaydi)
    try:
        me = _tg("getMe", {})
        global BOT_USERNAME
        BOT_USERNAME = me.get("username", "")
        log.info("Bot: @%s", BOT_USERNAME or "?")
        setup_bot_profile()
    except RuntimeError as e:
        if is_net_error(e) and not is_fatal(str(e)):
            log.warning("Telegram vaqtincha ochilmadi: %s — keyingi tekshiruvda qayta urinamiz", e)
            return
        log.error("❌ BOT_TOKEN ishlamayapti: %s", e)
        raise SystemExit("BOT_TOKEN noto'g'ri yoki bekor qilingan — GitHub Secrets'da yangilang")
    # Imzo — kanalning haqiqiy joriy manzili (kanal nomi o'zgarsa, imzo ham o'zi o'zgaradi)
    global CHANNEL_SIGNATURE
    try:
        chat = _tg("getChat", {"chat_id": CHANNEL_ID})
        if chat.get("username"):
            CHANNEL_SIGNATURE = "@" + chat["username"]
        log.info("Kanal: %s (%s)", chat.get("title", "?"), CHANNEL_SIGNATURE or "manzilsiz")
    except RuntimeError as e:
        log.warning("Kanal ma'lumoti olinmadi: %s", e)
    if existed:
        migrate_skipped(seen)

    # 0) Admin buyruqlari (Telegram)
    try:
        cmds = read_admin_commands()
    except RuntimeError as e:                          # Telegram bilan uzilish — buyruqlar keyingi safar o'qiladi
        log.warning("Admin buyruqlari o'qilmadi: %s", e)
        cmds = []
    cmd_ids = []
    for c in cmds:
        if c["cmd"] in ("/start", "/yordam", "/help"):
            tg_reply(c["chat"], ADMIN_HELP)
        elif c["cmd"] == "/yubor":
            found_ids = re.findall(r"[uU]?\d{3,}", c["arg"])
            if found_ids:
                cmd_ids += found_ids
                tg_reply(c["chat"], "📨 Qabul qilindi: <code>" + ", ".join(found_ids) + "</code> — hozir yuboriladi.")
            else:
                tg_reply(c["chat"], "Raqamni yozing, masalan:\n<code>/yubor 32715</code>\n<code>/yubor u920572</code>")
        elif c["cmd"] == "/takror_ochir":
            delete_dups(c["chat"])
        elif c["cmd"] not in ("/tekshir", "/holat", "/status", "/run"):
            tg_reply(c["chat"], "Buyruq tushunilmadi.\n\n" + ADMIN_HELP)
    results = {}

    # 1) Qo'lda ko'rsatilgan e'lonlar (Actions → Run workflow → "ids" maydoni yoki /yubor)
    for raw in re.findall(r"[uU]?\d+", FORCE_IDS) + cmd_ids:
        results.setdefault(raw, "❌ topilmadi yoki yuborilmadi")
        if raw[0] in "uU":                                  # UzA e'loni: u920315
            try:
                it = find_uza(int(raw[1:]))
                if it:
                    notify_watchers(it, publish(it, "UzA", silent=is_silent(it)))
                    results[raw] = "✅ yuborildi"
                    note_post(it)
                    seen_uza.add(it["id"], it.get("date", ""))
                    note_person(it, content_print(it))
                    save_state(seen)
                    log.info("Qo'lda yuborildi (UzA): %s", it["url"])
                    time.sleep(3)
                else:
                    log.error("UzA'da %s raqamli e'lon topilmadi", raw)
            except Exception as e:  # noqa: BLE001
                log.error("UzA %s e'lonini yuborib bo'lmadi: %s", raw, e)
            continue
        pid = int(raw)
        try:
            got = item_from_page(pid)
            if got:
                res = publish(*got, silent=is_silent(got[0]))
                notify_watchers(got[0], res)
                results[raw] = "✅ yuborildi"
                note_post(got[0])
                key = person_key(get_info(got[0]))
                if key:
                    STATE.setdefault("people", {})[key] = {**res, "src": "oak", "d": today_uz().isoformat()}
                log.info("Qo'lda yuborildi: %s", got[0]["url"])
                seen.add(pid, got[0].get("date", ""))
                note_person(got[0], content_print(got[0]))
                save_state(seen)
                time.sleep(3)
        except Exception as e:  # noqa: BLE001
            log.error("%s raqamli e'lonni yuborib bo'lmadi: %s", pid, e)

    # 2) Chuqur tekshiruv: navbat qolgan bo'lsa, qo'lda ishga tushirilganda yoki har soatda bir marta
    # Chuqur tekshiruv soatiga bir marta (yoki navbat qolganda). Tashqi taymer (cron-job.org) har 15 daqiqada
    # ishga tushirsa ham saytlarga ortiqcha yuk tushmaydi. Majburiy chuqur tekshiruv: DEEP_SCAN=1
    last = STATE.get("last_deep", "")
    hour_passed = last < (datetime.now(timezone.utc) - timedelta(minutes=55)).isoformat()
    # To'liq tekshiruv: /tekshir buyrug'i (yoki FULL_SCAN=1). Navbat tugamaguncha keyingi ishga
    # tushirishlarda ham to'liq tekshiruv davom etadi — shunda eski e'lonlar ham qolib ketmaydi.
    full = (any(c["cmd"] in ("/tekshir", "/run", "/holat", "/status") for c in cmds)
            or os.environ.get("FULL_SCAN", "") == "1" or STATE.get("full_pending", False))
    for c in cmds:
        if c["cmd"] in ("/holat", "/status"):
            tg_reply(c["chat"], "📊 Saytlar to‘liq tekshirilmoqda — chiqmagan e’lonlar sonini bir necha daqiqada yozaman.")
    if any(c["cmd"] in ("/tekshir", "/run") for c in cmds):
        for c in cmds:
            if c["cmd"] in ("/tekshir", "/run"):
                tg_reply(c["chat"], f"🔄 To‘liq tekshiruv boshlandi: OAK — {START_DATE} dan, UzA — {UZA_START_DATE} dan.\n"
                                    "Kanalda chiqmagan barcha e’lonlar topiladi. Natijani shu yerga yozaman.")
    deep = (full or STATE.get("backlog", False) or not existed or hour_passed
            or os.environ.get("DEEP_SCAN", "") == "1")
    if deep:
        STATE["last_deep"] = datetime.now(timezone.utc).isoformat()
    t0 = time.time()
    items = collect(seen, deep, full)
    t1 = time.time()
    if UZA_ENABLED:
        items += collect_uza(seen_uza, deep, full)
    log.info("⏱ OAK tekshiruvi: %.0f s, UzA tekshiruvi: %.0f s", t1 - t0, time.time() - t1)
    # Ikkala saytdagi e'lonlar birgalikda, eskidan yangiga
    # Avval so'nggi 3 kundagi e'lonlar (sana tartibida), keyin eskiroq qolib ketganlar — yangi e'lon navbatda qolmasin
    fresh_from = today_uz() - timedelta(days=3)
    items.sort(key=lambda x: ((parse_date(x[0]["date"]) or date.max) < fresh_from,
                              parse_date(x[0]["date"]) or date.max, x[0].get("source", "oak"), x[0]["id"]))
    batch = items[:MAX_POSTS_PER_RUN]
    log.info("%s tekshiruv: %d ta yangi e'lon (UzA: %d), shundan hozir %d tasi ko'riladi",
             "Chuqur" if deep else "Oddiy", len(items),
             sum(1 for i, _ in items if i.get("source") == "uza"), len(batch))

    done = 0
    posted = 0
    dups = 0
    fatal_error = ""
    for item, section in batch:
        if time.time() - RUN_STARTED > POST_DEADLINE:
            log.info("⏱ Vaqt chegarasi (%d s) — qolgan e'lonlar keyingi tekshiruvda chiqadi", POST_DEADLINE)
            break
        is_uza = item.get("source") == "uza"
        try:
            # Takror ma'lumot (lotin/kirill nusxasi yoki aynan bir xil matn) — chiqmaydi; tuzatilgan e'lon — chiqadi
            why = repeat_reason(item)
            if why:
                log.info("Takror — %s: %s", why, item["url"])
                note_person(item)
                dups += 1
                (seen_uza if is_uza else seen).add(item["id"], item.get("date", ""))
                done += 1
                save_state(seen)
                continue
            key = person_key(get_info(item)) if MERGE_SOURCES else ""
            people = STATE.setdefault("people", {})      # save_state uni yangilaydi — har safar qayta olamiz
            rec = people.get(key) if key else None
            if rec and rec.get("src") != ("uza" if is_uza else "oak"):
                # Shu odam boshqa saytdan allaqachon chiqqan — yangi post emas, mavjudini to'ldiramiz
                merge_into_post(rec, item)
                dups += 1
            elif rec:
                log.info("Shu saytda takror e'lon — o'tkazib yuborildi: %s", item["url"])
                dups += 1
            else:
                # Navbat katta bo'lsa (masalan, sayt o'zgargandan keyin to'planib qolgan e'lonlar) — ovozsiz
                res = publish(item, section, silent=is_silent(item) or len(items) > 20)
                note_post(item)
                remember_post(item, res)
                notify_watchers(item, res)
                posted += 1
                note_person(item, content_print(item))
                if key:
                    people[key] = {**res, "src": "uza" if is_uza else "oak", "d": today_uz().isoformat()}
                log.info("Yuborildi: %s (%s)", item["url"], item["date"])
                time.sleep(4)
        except RuntimeError as e:
            err = str(e)
            if is_fatal(err):
                log.error("❌ Kanalga yuborib bo'lmadi (umumiy xato): %s", err)
                fatal_error = err
                break
            # Faqat shu e'londagi xato — navbatni to'xtatmaymiz; 3 marta urinilgach o'tkazib yuboramiz
            fk = f"{'u' if is_uza else ''}{item['id']}"
            fails = STATE.setdefault("fails", {})
            fails[fk] = fails.get(fk, 0) + 1
            log.error("E'lon yuborilmadi (%s-urinish) %s: %s", fails[fk], item["url"], err)
            if fails[fk] < 3:
                continue
            log.error("3 marta yuborilmadi — o'tkazib yuborildi: %s", item["url"])
            STATE.setdefault("skipped", []).append({"url": item["url"], "err": err[:200]})
            del STATE["skipped"][:-20]
            alert_admins("⚠️ E’lon 3 marta yuborilmadi va o‘tkazib yuborildi:\n" + item["url"]
                         + "\n\n" + explain_error(err))
        (seen_uza if is_uza else seen).add(item["id"], item.get("date", ""))
        done += 1
        save_state(seen)   # har e'londan keyin saqlaymiz — takror bo'lmasligi uchun

    STATE["last_error"] = fatal_error
    log.info("⏱ Postlar yuborildi: %d ta", posted)
    if not fatal_error:
        try:
            t2 = time.time()
            repair_pdfs()
            if time.time() - t2 > 5:
                log.info("⏱ Havolalarni tiklash: %.0f s", time.time() - t2)
        except Exception as ex:  # noqa: BLE001
            log.warning("Havolalarni tiklashda xato: %s", ex)
    STATE["backlog"] = len(items) > done
    STATE["queue"] = len(items) - done
    STATE["full_pending"] = full and STATE["queue"] > 0
    found_oak = sum(1 for i, _ in items if i.get("source") != "uza")
    left = items[done:]
    left_oak = sum(1 for i, _ in left if i.get("source") != "uza")
    STATE["counts"] = {"found": len(items), "found_oak": found_oak, "posted": posted, "dups": dups,
                       "left": len(left), "left_oak": left_oak, "full": full}
    STATE["last_run"] = datetime.now(timezone.utc).isoformat()
    save_state(seen)

    # Adminlarga natija
    for c in cmds:
        if c["cmd"] == "/yubor" and results:
            ids_here = re.findall(r"[uU]?\d{3,}", c["arg"])
            tg_reply(c["chat"], "📨 <b>Natija:</b>\n" + "\n".join(f"{x} — {results.get(x, '—')}" for x in ids_here))
        elif c["cmd"] in ("/tekshir", "/run"):
            n_oak = sum(1 for i, _ in items if i.get("source") != "uza")
            tg_reply(c["chat"], f"✅ To‘liq tekshiruv tugadi.\n\n"
                     f"🔎 Topildi: {len(items)} ta chiqmagan e’lon (OAK: {n_oak}, UzA: {len(items) - n_oak})\n"
                     f"📤 Kanalga yuborildi: {posted} ta"
                     + (f"\n📬 Navbatda: {STATE['queue']} ta — keyingi tekshiruvlarda avtomatik chiqadi."
                        if STATE["queue"] else "\n🎉 Kanalda chiqmagan e’lon qolmadi."))
        elif c["cmd"] in ("/holat", "/status"):
            tg_reply(c["chat"], admin_status())
    if STATE["backlog"]:
        log.info("Navbatda yana %d ta e'lon bor — keyingi tekshiruvda davom etadi", len(items) - done)
    if fatal_error:
        alert_admins("❌ <b>Kanalga post yuborilmayapti!</b>\n\n" + explain_error(fatal_error)
                     + f"\n\n📬 Navbatda {STATE['queue']} ta e’lon kutmoqda.")
        raise SystemExit("Kanalga yuborib bo'lmadi: " + fatal_error[:200])


def main() -> None:
    if not BOT_TOKEN or not CHANNEL_ID:
        raise SystemExit("BOT_TOKEN va CHANNEL_ID o'zgaruvchilarini kiriting")
    if LOOP_INTERVAL > 0:
        while True:
            try:
                run_once()
            except Exception as e:  # noqa: BLE001
                log.exception("Kutilmagan xato: %s", e)
            time.sleep(LOOP_INTERVAL)
    else:
        start_watchdog()
        run_once()


if __name__ == "__main__":
    main()
