#!/usr/bin/env python3
"""
بوت السوق المفتوح — إعلانات إيجار من الملاك فقط (مسقط + بركاء)
OpenSooq Oman owner-only rental listings -> Discord

- أول تشغيل (أو BACKFILL=1): يمسح كل الصفحات ويرسل كل الإعلانات المطابقة الموجودة.
- بعدها: كل تشغيل يمسح الصفحات الأحدث ويرسل الجديد فقط.

الفلاتر:
  * المدن: مسقط (كل المناطق) + بركاء (الباطنة)
  * الأنواع: شقق، فلل وقصور، بيوت ومنازل، عمارة سكنية
  * المدة: شهري أو سنوي فقط (يرفض اليومي والأسبوعي)
  * المعلن: يرفض "نشاط تجاري موثق" وحسابات المتاجر (مكاتب)، ويقبل الأفراد
  * يرفض إعلانات "مطلوب"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote

import requests
from bs4 import BeautifulSoup

try:  # يطبع سطر بسطر في GitHub Actions (حتى لو انقطع التشغيل يظهر السجل)
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

# ---------------------------------------------------------------- الإعدادات

BASE = "https://om.opensooq.com"

# (المدينة، المنطقة أو None) — بركاء مسجلة في الموقع كمنطقة داخل "الباطنة"
AREAS = [
    ("مسقط", None),
    ("الباطنة", "بركاء"),
]

# أقسام الإيجار السكني المطلوبة (slug كما في روابط الموقع)
# قسم الموقع ← المجموعة (سكني / تجاري / أراضي)
CATEGORIES = {
    # سكني
    "فلل-وقصور-للايجار": "سكني",
    "بيوت-ومنازل-للايجار": "سكني",
    "عمارة-سكنية-للايجار": "سكني",
    "شقق-للايجار": "سكني",
    # تجاري
    "مكاتب-للايجار": "تجاري",
    "محلات-للايجار": "تجاري",
    "معارض-للايجار": "تجاري",
    "مخازن-للايجار": "تجاري",
    "فلل-تجارية-للايجار": "تجاري",
    "طابق-كامل-للايجار": "تجاري",
    "مصانع-للايجار": "تجاري",
    "سكن-موظفين-للايجار": "تجاري",
    # أراضي
    "أراضي-للايجار": "أراضي",
}
GROUP_RANK = {"سكني": 0, "تجاري": 5, "أراضي": 6}

# الاستثمار ليس قسماً في الموقع — يُلتقط من الكلمات في العنوان أو الوصف
INVEST_RE = re.compile(r"(استثمار|للاستثمار|استثماري|استثمارية|invest)", re.I)

# مناطق مستبعدة داخل مسقط
EXCLUDED_HOODS = {"قريات"}

# ترتيب الأولوية في الإرسال: النوع أولاً ثم المنطقة
TYPE_PRIORITY = [
    ("فلل", 0), ("قصور", 0),
    ("بيوت", 1), ("منازل", 1),
    ("شقق", 2),
    ("عمار", 4),            # عمارة سكنية — مع "الباقي"
]
OFFICE_RANK = 3             # المكاتب بعد الشقق مباشرة
AREA_PRIORITY = ["بركاء", "السيب", "المعبيلة", "الحيل", "الموالح", "العذيبة",
                 "الخوض", "غلا", "القرم", "الخوير", "بوشر"]  # والباقي بعدهم

# ملف فيه إعلانات أرسلتها فاطمة سابقاً (روابط أو أرقام إعلانات) — لا تتكرر
ALREADY_SENT_FILE = Path(os.environ.get("ALREADY_SENT_FILE", "already_sent.txt"))

ALLOWED_PERIODS = {"شهري", "سنوي"}
REJECTED_PERIODS = {"يومي", "أسبوعي", "اسبوعي"}

# كلمات في العنوان تدل على إيجار يومي/فندقي حتى لو المدة المكتوبة شهري
DAILY_WORDS = re.compile(
    r"(يومي|اليومي|بالساعة|بالساعات|ساعات|اسبوعي|أسبوعي|الاسبوعي|الأسبوعي|daily|weekly|per\s*night|hourly)",
    re.I,
)
WANTED_WORDS = re.compile(r"^\s*\*?\s*(مطلوب|ابحث عن|أبحث عن|wanted)", re.I)

# كلمات تدل على مكتب/وسيط (تُفحص في العنوان والوصف) — اطفها بـ KEYWORD_FILTER=0
OFFICE_WORDS = re.compile(
    r"(عمولة|العموله|العمولة|عموله|سمسار|السمسرة|وسيط عقاري|مكتب عقاري|مكتبنا|"
    r"commission|brokerage|\bbroker\b|real\s*estate\s*(office|agency|services))",
    re.I,
)

BUSINESS_BADGE = "نشاط تجاري موثق"
VERIFIED_USER_BADGE = "مستخدم موثق"

STATE_FILE = Path(os.environ.get("STATE_FILE", "seen.json"))
WEBHOOK_ENV_NAMES = ["DISCORD_WEBHOOK_URL", "DISCORD_WEBHOOK_URL_OPENSOOQ", "DISCORD_WEBHOOK",
                     "WEBHOOK_URL", "DISCORD_URL", "WEBHOOK", "OPENSOOQ_WEBHOOK"]
WEBHOOK = next((os.environ[n].strip() for n in WEBHOOK_ENV_NAMES if os.environ.get(n, "").strip()), "")
# قناة التجاري والأراضي (اختيارية — بدونها يرسل لنفس القناة)
WEBHOOK_COMMERCIAL = (os.environ.get("DISCORD_WEBHOOK_URL_COMMERCIAL", "").strip()
                      or os.environ.get("DISCORD_WEBHOOK_URL_OPENSOOQ_COMMERCIAL", "").strip() or WEBHOOK)
KEYWORD_FILTER = os.environ.get("KEYWORD_FILTER", "1") != "0"
CHECK_DETAILS = os.environ.get("CHECK_DETAILS", "1") != "0"
MAX_PAGES_BACKFILL = int(os.environ.get("MAX_PAGES_BACKFILL", "120"))
MAX_PAGES_INCREMENTAL = int(os.environ.get("MAX_PAGES_INCREMENTAL", "5"))
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "2.0"))   # أبطأ = أخف على الموقع

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ar,en;q=0.8",
}

PERIOD_LABELS = {"شهري", "سنوي", "يومي", "أسبوعي", "اسبوعي"}
FURNISH_LABELS = {"مفروشة", "غير مفروشة", "مفروش جزئياً", "مفروش جزئيا"}
LAND_USE = {"صناعية", "تجارية", "زراعية", "سكنية", "الاستخدام المتعدد", "سكنية تجارية"}
PRICE_RE = re.compile(r"^([\d,\.]+)\s*(ريال|OMR|ر\.ع)", re.I)
ID_RE = re.compile(r"/search/(\d+)")
PHONE_MASK_RE = re.compile(r"^\d{4,7}XX$", re.I)
LOC_RE = re.compile(r"^[^\d,،]{2,40}[,،]\s*[^\d,،]{2,30}$")
ROOMS_RE = re.compile(r"(غرف نوم|غرفة نوم|غرفتا نوم|ستوديو|أكثر من 6 غرف)")
BATH_RE = re.compile(r"(حمّام|حمام|حمّامات|حمامات|حمّامين)")


# ---------------------------------------------------------------- النموذج

@dataclass
class Listing:
    id: int
    url: str
    title: str = ""
    price: str = ""
    period: str = ""
    location: str = ""
    neighborhood: str = ""
    city: str = ""
    category: str = ""
    badge: str = ""
    posted: str = ""
    image: str = ""
    specs: list = field(default_factory=list)
    description: str = ""
    seller_url: str = ""
    seller_name: str = ""
    group: str = ""           # سكني / تجاري / أراضي
    invest: bool = False
    phone_mask: str = ""      # مثل 933380XX كما يعرضه الموقع
    fatima_phone: bool = False
    reject_reason: str = ""


# ---------------------------------------------------------------- الشبكة

session = requests.Session()
session.headers.update(HEADERS)


# ---- إذا الموقع حجب البوت: نوقف ونحترم الحجب، ونحاول بعد ساعات ----
BLOCK_CODES = {202, 403, 429, 503}
BLOCK_HOURS = int(os.environ.get("BLOCK_HOURS", "6"))
CRAWL_STATS = {"pages": 0, "cards": 0, "last_html": "", "attempts": 0}


class Blocked(Exception):
    pass


def _log_block(r) -> None:
    hdr = {k: v for k, v in r.headers.items() if k.lower() in ("server", "x-amzn-waf-action", "cf-ray", "retry-after")}
    print(f"  ⛔ الموقع رد بـ HTTP {r.status_code} {hdr} — حجب/فحص حماية للبوتات")
    Path("debug").mkdir(exist_ok=True)
    Path("debug/blocked_page.html").write_text(r.text or "", encoding="utf-8")


def fetch(url: str, tries: int = 2) -> str | None:
    for attempt in range(1, tries + 1):
        try:
            r = session.get(url, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code == 404:
                return None
            if r.status_code in BLOCK_CODES:
                _log_block(r)
                raise Blocked(r.status_code)   # ما نعيد المحاولة — نوقف التشغيل كله
            print(f"  ! HTTP {r.status_code} {unquote(url)} (محاولة {attempt})")
        except requests.RequestException as e:
            print(f"  ! خطأ شبكة {e} (محاولة {attempt})")
        time.sleep(5 * attempt)
    return None


def search_url(city: str, hood: str | None, cat: str, page: int) -> str:
    parts = [city] + ([hood] if hood else []) + ["عقارات", cat]
    path = "/ar/" + "/".join(quote(p) for p in parts)
    q = "search=true&sort_code=recent"
    if page > 1:
        q += f"&page={page}"
    return f"{BASE}{path}?{q}"


# ---------------------------------------------------------------- التحليل

def parse_cards(html: str) -> list[Listing]:
    """يستخرج بطاقات الإعلانات من صفحة نتائج البحث."""
    soup = BeautifulSoup(html, "html.parser")
    out: dict[int, Listing] = {}
    for a in soup.find_all("a", href=True):
        m = ID_RE.search(unquote(a["href"]))
        if not m:
            continue
        # بطاقة الإعلان الحقيقية فيها عنوان h2 وسعر
        h = a.find(["h2", "h3"])
        strings = [s.strip() for s in a.stripped_strings if s.strip()]
        if not h or not any(PRICE_RE.match(s) for s in strings):
            continue
        lid = int(m.group(1))
        if lid in out:
            continue
        L = Listing(id=lid, url=f"{BASE}/ar/search/{lid}")
        L.title = h.get_text(" ", strip=True)
        L.posted = strings[0] if strings else ""
        for s in strings:
            if not L.price and PRICE_RE.match(s):
                L.price = s
            elif PHONE_MASK_RE.match(s):
                L.phone_mask = s
            elif s in PERIOD_LABELS and not L.period:
                L.period = s
            elif s == BUSINESS_BADGE:
                L.badge = BUSINESS_BADGE
            elif s == VERIFIED_USER_BADGE and not L.badge:
                L.badge = VERIFIED_USER_BADGE
            elif ("للايجار" in s or "للإيجار" in s) and s != L.title and not L.category and len(s) < 40:
                L.category = s
            elif not L.location and LOC_RE.match(s) and s != L.title:
                L.location = s
                hood, _, city = s.replace("،", ",").partition(",")
                L.neighborhood, L.city = hood.strip(), city.strip()
            elif (s.startswith("المساحة") or ROOMS_RE.search(s) or BATH_RE.search(s)
                  or s in FURNISH_LABELS or s in LAND_USE or s.startswith("الطابق")
                  or s.startswith("مساحة الأرض")) and s not in L.specs:
                L.specs.append(s)
        img = a.find("img")
        if img:
            L.image = img.get("src") or img.get("data-src") or ""
            if L.image.startswith("data:"):
                L.image = ""
        out[lid] = L
    return list(out.values())


def enrich_from_details(L: Listing) -> None:
    """يفتح صفحة الإعلان: الوصف + نوع حساب المعلن (عضو أو متجر/مكتب)."""
    html = fetch(L.url)
    if not html:
        return
    soup = BeautifulSoup(html, "html.parser")
    # الوصف
    head = soup.find(lambda t: t.name in ("h2", "h3") and t.get_text(strip=True) == "الوصف")
    if head:
        box = head.find_next_sibling() or head.parent
        L.description = box.get_text(" ", strip=True)[:1500]
    # المعلن: رابط عضو /mid/member-  أو متجر /متاجر/ /shops/
    for a in soup.find_all("a", href=True):
        href = unquote(a["href"])
        if "/mid/member-" in href or "/متاجر/" in href or "/shops/" in href:
            name = a.get_text(" ", strip=True)
            if name and name.lower() != "avatar":
                L.seller_url, L.seller_name = href, name
                break
            if not L.seller_url:
                L.seller_url = href
    text = soup.get_text(" ", strip=True)
    if BUSINESS_BADGE in text and not L.badge:
        L.badge = BUSINESS_BADGE
    if not L.period:
        for p in PERIOD_LABELS:
            if re.search(rf"(?<!\S){p}(?!\S)", text):
                L.period = p
                break


# ---------------------------------------------------------------- الفلاتر

def type_rank(L: Listing) -> int:
    if L.group == "تجاري" and "مكاتب" in L.category:
        return OFFICE_RANK
    if L.group and L.group != "سكني":
        return GROUP_RANK.get(L.group, 7)
    for word, rank in TYPE_PRIORITY:
        if word in L.category:
            return rank
    return 4


def area_rank(L: Listing) -> int:
    for i, a in enumerate(AREA_PRIORITY):
        if a in L.neighborhood or a in L.location:
            return i
    return len(AREA_PRIORITY)


def priority_key(L: Listing) -> tuple:
    return (type_rank(L), area_rank(L), -L.id)  # الأحدث أولاً داخل نفس المجموعة


SHORT_RE = re.compile(r"https?://opn\.so/([A-Za-z0-9_\-]+)")
SHORT_SKIP = {"efyuq"}  # رابط تحميل التطبيق، ليس إعلاناً
POST_ID_RE = re.compile(r"/(?:post|search)/(\d{6,12})")


def resolve_short(code: str) -> int | None:
    """opn.so/XXXX ← يتبع التحويلات حتى يظهر رقم الإعلان."""
    url = f"https://opn.so/{code}"
    for _ in range(8):
        try:
            r = session.get(url, allow_redirects=False, timeout=20)
        except requests.RequestException:
            return None
        m = POST_ID_RE.search(unquote(url))
        if m:
            return int(m.group(1))
        loc = r.headers.get("Location")
        if not loc:
            m = POST_ID_RE.search(unquote(r.text[:5000]))
            return int(m.group(1)) if m else None
        url = requests.compat.urljoin(url, loc)
    m = POST_ID_RE.search(unquote(url))
    return int(m.group(1)) if m else None


def load_already_sent(st: dict) -> tuple[set[int], set[str]]:
    """يقرأ ملفات قوائم فاطمة (تصدير واتساب أو قائمة):
    يرجع أرقام الإعلانات المرسلة + أرقام هواتف الملاك (8 أرقام)."""
    ids: set[int] = set()
    phones: set[str] = set()
    cache: dict = st.setdefault("short_links", {})
    files = {ALREADY_SENT_FILE, *Path(".").glob("already_sent*.txt")}
    codes: set[str] = set()
    for f in files:
        if not f.exists():
            continue
        txt = unquote(f.read_text(encoding="utf-8", errors="ignore"))
        ids.update(int(x) for x in POST_ID_RE.findall(txt))
        codes.update(c for c in SHORT_RE.findall(txt) if c not in SHORT_SKIP)
        for m in re.findall(r"(?:\+?968[\s\u200e\u202a\u202c]*)?((?:9|7)\d{3})[\s\u200e]*(\d{4})(?!\d)", txt):
            phones.add(m[0] + m[1])
    new_codes = [c for c in codes if c not in cache]
    if new_codes:
        print(f"فك {len(new_codes)} رابط مختصر من قوائم فاطمة...")
    for c in new_codes:
        cache[c] = resolve_short(c)
        time.sleep(0.3)
    ids.update(v for v in cache.values() if v)
    failed = sum(1 for c in codes if not cache.get(c))
    if failed:
        print(f"  ! {failed} رابط ما انفك (إعلان محذوف غالباً)")
    return ids, phones


def phone_matches(mask: str, phones: set[str]) -> bool:
    prefix = mask.upper().rstrip("X")
    return len(prefix) >= 5 and any(p.startswith(prefix) and len(p) == len(mask) for p in phones)


def location_ok(L: Listing, city: str, hood: str | None) -> bool:
    if L.neighborhood in EXCLUDED_HOODS:
        return False
    if not L.location:
        return True  # الصفحة نفسها مفلترة بالمدينة
    if hood:
        return L.neighborhood == hood or hood in L.location
    return L.city == city


def basic_reject(L: Listing, city: str, hood: str | None) -> str:
    """فلاتر لا تحتاج فتح الإعلان. ترجع سبب الرفض أو ''."""
    if not location_ok(L, city, hood):
        return f"خارج النطاق ({L.location})"
    if WANTED_WORDS.search(L.title):
        return "إعلان مطلوب"
    if L.period in REJECTED_PERIODS:
        return f"مدة {L.period}"
    if L.period and L.period not in ALLOWED_PERIODS:
        return f"مدة غير مقبولة {L.period}"
    if DAILY_WORDS.search(L.title):
        return "العنوان يذكر يومي/أسبوعي"
    if L.badge == BUSINESS_BADGE:
        return "نشاط تجاري موثق (مكتب)"
    return ""


def detail_reject(L: Listing) -> str:
    if L.badge == BUSINESS_BADGE:
        return "نشاط تجاري موثق (مكتب)"
    if L.seller_url and ("/متاجر/" in L.seller_url or "/shops/" in L.seller_url):
        return "حساب متجر (مكتب)"
    if L.period in REJECTED_PERIODS:
        return f"مدة {L.period}"
    if KEYWORD_FILTER:
        m = OFFICE_WORDS.search(f"{L.title} {L.description}")
        if m:
            return f"كلمة مكتب/وسيط: {m.group(0)}"
    return ""


# ---------------------------------------------------------------- ديسكورد

def embed_for(L: Listing) -> dict:
    period = L.period or "غير محددة"
    fields = [
        {"name": "💰 السعر", "value": f"{L.price or '—'} ({period})", "inline": True},
        {"name": "📍 الموقع", "value": L.location or "—", "inline": True},
        {"name": "🏠 النوع", "value": L.category or "—", "inline": True},
    ]
    if L.specs:
        fields.append({"name": "📐 التفاصيل", "value": " • ".join(L.specs)[:1000], "inline": False})
    who = L.seller_name or "فرد"
    if L.badge:
        who += f" ({L.badge})"
    fields.append({"name": "👤 المعلن", "value": who[:200], "inline": True})
    fields.append({"name": "🕒 النشر", "value": L.posted or "—", "inline": True})
    if L.fatima_phone:
        fields.append({"name": "📞 تنبيه", "value": f"رقم المالك ({L.phone_mask}) موجود في قوائم فاطمة — عقار آخر لنفس المالك غالباً", "inline": False})
    tag = "🔥 " if type_rank(L) <= 1 and area_rank(L) < 5 else ""
    if L.group == "تجاري":
        tag += "🏢 "
    elif L.group == "أراضي":
        tag += "🟫 "
    if L.invest:
        tag += "💰 استثمار | "
    e = {
        "title": (tag + (L.title or f"إعلان {L.id}"))[:250],
        "url": L.url,
        "color": {"تجاري": 0xE67E22, "أراضي": 0x8E6E53}.get(L.group, 0x2ECC71 if L.period == "سنوي" else 0x3498DB),
        "fields": fields,
        "footer": {"text": f"السوق المفتوح • إعلان رقم {L.id}"},
    }
    if L.description:
        e["description"] = L.description[:350] + ("…" if len(L.description) > 350 else "")
    if L.image.startswith("http"):
        e["thumbnail"] = {"url": L.image}
    return e


def send_batch(listings: list[Listing], dry: bool, webhook: str = "") -> bool:
    """يرسل حتى 10 إعلانات في رسالة واحدة."""
    if dry or not WEBHOOK:
        for L in listings:
            print(f"  [DRY] {L.id} | {L.price} {L.period} | {L.location} | {L.title[:70]}")
        return True
    payload = {"username": "صياد السوق المفتوح", "embeds": [embed_for(L) for L in listings]}
    for attempt in range(6):
        r = requests.post(webhook or WEBHOOK, json=payload, timeout=30)
        if r.status_code in (200, 204):
            return True
        if r.status_code == 429:
            wait = float(r.json().get("retry_after", 2))
            time.sleep(wait + 0.5)
            continue
        print(f"  ! ديسكورد {r.status_code}: {r.text[:200]}")
        time.sleep(3)
    return False


def notify(listings: list[Listing], dry: bool) -> list[int]:
    """السكني لقناة، والتجاري + الأراضي لقناة ثانية (إذا موجودة)."""
    sent = []
    residential = [L for L in listings if L.group in ("", "سكني")]
    commercial = [L for L in listings if L.group not in ("", "سكني")]
    for group, hook in ((residential, WEBHOOK), (commercial, WEBHOOK_COMMERCIAL)):
        for i in range(0, len(group), 10):
            chunk = group[i:i + 10]
            if send_batch(chunk, dry, hook):
                sent.extend(L.id for L in chunk)
            time.sleep(1.2)
    return sent


# ---------------------------------------------------------------- الإكسل

def _openpyxl():
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        import subprocess
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "openpyxl"], check=False)
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    return openpyxl.Workbook, Alignment, Border, Font, PatternFill, Side, get_column_letter


FONT = "Arial"
XL: dict = {}


def _init_xl():
    global Workbook, Alignment, Border, Font, PatternFill, Side, get_column_letter
    global HEAD_FILL, HOT_FILL, ZEBRA_FILL, BORDER
    Workbook, Alignment, Border, Font, PatternFill, Side, get_column_letter = _openpyxl()
    HEAD_FILL = PatternFill("solid", start_color="1F3864")
    HOT_FILL = PatternFill("solid", start_color="FFF2CC")   # فلل/بيوت في المناطق الأولى
    ZEBRA_FILL = PatternFill("solid", start_color="F2F2F2")
    thin = Side(style="thin", color="D9D9D9")
    BORDER = Border(left=thin, right=thin, top=thin, bottom=thin)

TYPES = ["فلل وقصور", "بيوت ومنازل", "شقق", "مكاتب", "عمارة سكنية"]   # تُعد من عمود النوع
GROUPS = ["تجاري آخر", "أراضي"]                                           # تُعد من عمود القسم

# (العنوان، المفتاح، العرض)
COLUMNS = [
    ("#", "rank", 5),
    ("القسم", "group", 8),
    ("النوع", "type", 15),
    ("المنطقة", "area", 15),
    ("المدينة", "city", 9),
    ("السعر (ر.ع)", "price_num", 11),
    ("المدة", "period", 7),
    ("الغرف", "rooms", 12),
    ("المساحة م²", "size", 10),
    ("الأثاث", "furnished", 12),
    ("استخدام الأرض", "land_use", 11),
    ("العنوان", "title", 55),
    ("المعلن", "seller_name", 18),
    ("الهاتف", "phone_mask", 11),
    ("النشر في الموقع", "posted", 14),
    ("أول رصد", "first_seen", 11),
    ("رقم الإعلان", "id", 12),
    ("استثمار", "invest", 8),
    ("الرابط", "url", 8),
]


def _sheet(wb, title: str, rows: list[dict], hot) -> None:
    ws = wb.create_sheet(title)
    ws.sheet_view.rightToLeft = True
    for c, (head, _, width) in enumerate(COLUMNS, 1):
        cell = ws.cell(row=1, column=c, value=head)
        cell.font = Font(name=FONT, bold=True, color="FFFFFF")
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[1].height = 28

    for r, rec in enumerate(rows, 2):
        fill = HOT_FILL if hot(rec) else (ZEBRA_FILL if r % 2 else None)
        for c, (_, key, _) in enumerate(COLUMNS, 1):
            if key == "rank":
                val = r - 1
            elif key == "url":
                val = "فتح"
            elif key == "first_seen":
                val = datetime.strptime(rec["first_seen"], "%Y-%m-%d") if rec.get("first_seen") else None
            else:
                val = rec.get(key)
                if val in ("", None):
                    val = None
            cell = ws.cell(row=r, column=c, value=val)
            cell.font = Font(name=FONT, size=10)
            cell.border = BORDER
            cell.alignment = Alignment(vertical="center", wrap_text=(key == "title"))
            if fill:
                cell.fill = fill
            if key == "price_num":
                cell.number_format = "#,##0"
            elif key == "first_seen":
                cell.number_format = "yyyy-mm-dd"
            elif key == "id":
                cell.number_format = "0"
            elif key == "url":
                cell.hyperlink = rec["url"]
                cell.font = Font(name=FONT, size=10, color="0563C1", underline="single")
                cell.alignment = Alignment(horizontal="center", vertical="center")

    last = max(len(rows) + 1, 2)
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{last}"
    ws.freeze_panes = "A2"


def _summary(wb, areas: list[str], today: str) -> None:
    ws = wb.active
    ws.title = "الملخص"
    ws.sheet_view.rightToLeft = True
    ws["A1"] = "إعلانات الإيجار من الملاك — السوق المفتوح"
    ws["A1"].font = Font(name=FONT, bold=True, size=14)
    ws["A2"] = f"تاريخ التقرير: {today}  •  مسقط (بدون قريات) + بركاء  •  سكني وتجاري وأراضي  •  شهري وسنوي فقط"
    ws["A2"].font = Font(name=FONT, size=10, color="595959")

    head = ["المنطقة"] + TYPES + GROUPS + ["استثمار", "المجموع", "جديد اليوم"]
    hr = 4
    for c, h in enumerate(head, 1):
        cell = ws.cell(row=hr, column=c, value=h)
        cell.font = Font(name=FONT, bold=True, color="FFFFFF")
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER

    # أعمدة ورقة "الكل": B=القسم  C=النوع  D=المنطقة  الاستثمار=عمود inv
    inv = get_column_letter([k for _, k, _ in COLUMNS].index("invest") + 1)
    n = len(TYPES) + len(GROUPS)
    for i, area in enumerate(areas):
        r = hr + 1 + i
        ws.cell(row=r, column=1, value=area)
        for j, t in enumerate(TYPES):
            col = get_column_letter(2 + j)
            ws.cell(row=r, column=2 + j,
                    value=f"=COUNTIFS('الكل'!$D:$D,$A{r},'الكل'!$C:$C,{col}${hr})")
        c = 2 + len(TYPES)   # تجاري آخر = كل التجاري ناقص المكاتب
        ws.cell(row=r, column=c,
                value=f"=COUNTIFS('الكل'!$D:$D,$A{r},'الكل'!$B:$B,\"تجاري\")"
                      f"-COUNTIFS('الكل'!$D:$D,$A{r},'الكل'!$C:$C,\"مكاتب\")")
        ws.cell(row=r, column=c + 1,
                value=f"=COUNTIFS('الكل'!$D:$D,$A{r},'الكل'!$B:$B,\"أراضي\")")
        ws.cell(row=r, column=2 + n,
                value=f"=COUNTIFS('الكل'!$D:$D,$A{r},'الكل'!${inv}:${inv},\"نعم\")")
        ws.cell(row=r, column=3 + n, value=f"=SUM(B{r}:{get_column_letter(1 + n)}{r})")
        ws.cell(row=r, column=4 + n, value=f"=COUNTIFS('جديد اليوم'!$D:$D,$A{r})")
        for c in range(1, len(head) + 1):
            cell = ws.cell(row=r, column=c)
            cell.font = Font(name=FONT, size=10, bold=(c == 1))
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="center" if c > 1 else "right")
            if i < 5:
                cell.fill = HOT_FILL

    tr = hr + 1 + len(areas)
    ws.cell(row=tr, column=1, value="المجموع")
    for c in range(2, len(head) + 1):
        col = get_column_letter(c)
        ws.cell(row=tr, column=c, value=f"=SUM({col}{hr + 1}:{col}{tr - 1})")
    for c in range(1, len(head) + 1):
        cell = ws.cell(row=tr, column=c)
        cell.font = Font(name=FONT, bold=True)
        cell.fill = PatternFill("solid", start_color="D9E1F2")
        cell.border = BORDER
        cell.alignment = Alignment(horizontal="center" if c > 1 else "right")

    note = tr + 2
    ws.cell(row=note, column=1, value="ملاحظات:").font = Font(name=FONT, bold=True, size=10)
    notes = [
        "الترتيب: فلل ← بيوت ← شقق ← مكاتب ← الباقي (عمارات، تجاري، أراضي). وداخل كل نوع: بركاء ← السيب ← المعبيلة ← الحيل ← الموالح ← العذيبة ← الخوض ← غلا ← القرم ← الخوير ← بوشر ← الباقي.",
        "عمود استثمار = الإعلانات التي تذكر الاستثمار في العنوان أو الوصف (من أي قسم)، ومحسوبة أيضاً ضمن نوعها.",
        "الصفوف المظللة بالأصفر = فلل وبيوت في أول 5 مناطق (بركاء، السيب، المعبيلة، الحيل، الموالح).",
        "مستبعد: مكاتب (نشاط تجاري موثق / حساب متجر / كلمات عمولة ووسيط)، الإيجار اليومي والأسبوعي، إعلانات مطلوب، قريات.",
        "الهاتف يظهر جزئياً كما يعرضه الموقع — الرقم الكامل من رابط الإعلان.",
        "السعر كما كتبه المعلن في الموقع.",
    ]
    for k, t in enumerate(notes, 1):
        ws.cell(row=note + k, column=1, value=t).font = Font(name=FONT, size=9, color="595959")

    ws.column_dimensions["A"].width = 22
    for c in range(2, len(head) + 1):
        ws.column_dimensions[get_column_letter(c)].width = 13
    ws.freeze_panes = f"A{hr + 1}"


def build_workbook(records: list[dict], path: Path, today: str,
                   area_priority: list[str], hot) -> Path:
    """records مرتبة مسبقاً بالأولوية."""
    _init_xl()
    wb = Workbook()
    new_today = [r for r in records if r.get("first_seen") == today]

    counts: dict[str, int] = {}
    for r in records:
        counts[r.get("area") or "غير محدد"] = counts.get(r.get("area") or "غير محدد", 0) + 1
    areas = [a for a in area_priority if a in counts]
    areas += sorted((a for a in counts if a not in area_priority), key=lambda a: -counts[a])

    _summary(wb, areas, today)
    _sheet(wb, "الكل", records, hot)
    _sheet(wb, "فلل وبيوت", [r for r in records if r.get("type") in ("فلل وقصور", "بيوت ومنازل")], hot)
    _sheet(wb, "شقق", [r for r in records if r.get("type") == "شقق"], hot)
    _sheet(wb, "مكاتب", [r for r in records if r.get("type") == "مكاتب"], hot)
    _sheet(wb, "عمارات", [r for r in records if r.get("type") == "عمارة سكنية"], hot)
    _sheet(wb, "تجاري آخر", [r for r in records if r.get("group") == "تجاري" and r.get("type") != "مكاتب"], hot)
    _sheet(wb, "أراضي", [r for r in records if r.get("group") == "أراضي"], hot)
    _sheet(wb, "استثمار", [r for r in records if r.get("invest")], hot)
    _sheet(wb, "جديد اليوم", new_today, hot)
    for ws in wb.worksheets:
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.print_title_rows = "1:1" if ws.title != "الملخص" else None
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path

# ---------------------------------------------------------------- الحالة (كلها داخل seen.json)

EXCEL_FILE = Path(os.environ.get("EXCEL_FILE", "reports/opensooq_rentals.xlsx"))
BACKFILL_TO_DISCORD = os.environ.get("BACKFILL_TO_DISCORD", "0") == "1"
ACTIVE_DAYS = int(os.environ.get("ACTIVE_DAYS", "2"))     # الإعلان نشط إذا ظهر خلال آخر يومين
FORGET_DAYS = int(os.environ.get("FORGET_DAYS", "30"))    # يحذف من المخزون بعد شهر من اختفائه
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "21"))    # التقرير اليومي بعد 9 مساءً بتوقيت مسقط
RUN_BUDGET = int(os.environ.get("RUN_BUDGET", "360"))     # أقصى مدة لكل تشغيل (ثواني) — يكمل الباقي في التشغيل الجاي
TIME_BUDGET = RUN_BUDGET   # ثواني فحص الإعلانات في كل تشغيل (السحب الأول يتوزع على عدة تشغيلات)


def now_muscat():
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone.utc) + timedelta(hours=4)


def today_muscat() -> str:
    return now_muscat().strftime("%Y-%m-%d")


def days_between(a: str, b: str) -> int:
    from datetime import date
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def fresh_state() -> dict:
    return {"version": 2, "initialized": False, "seen": set(), "rejected": set(), "short_links": {},
            "inventory": {}, "pending": [], "backfill_active": False, "last_report": ""}


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("version") == 2:
                st = fresh_state()
                st.update(data)
                st["seen"] = set(data.get("seen", []))
                st["rejected"] = set(data.get("rejected", []))
                return st
            print("ملف seen.json من البوت القديم — سيبدأ من الصفر")
        except Exception as e:
            print(f"! ملف الحالة غير مقروء ({e}) — سيبدأ من الصفر")
    return fresh_state()


def save_state(st: dict) -> None:
    out = dict(st)
    out["seen"] = sorted(st["seen"])
    out["rejected"] = sorted(st["rejected"])[-20000:]
    out["updated"] = now_muscat().strftime("%Y-%m-%d %H:%M")
    STATE_FILE.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


def type_label(category: str, group: str = "") -> str:
    if group == "أراضي" or "أراضي" in category or "اراضي" in category:
        return "أراضي"
    if group == "تجاري" or "تجاري" in category:
        t = re.sub(r"\s*(للإيجار|للايجار)\s*$", "", category).replace(" - ", " و").strip()
        return t or "تجاري"
    if "فلل" in category or "قصور" in category:
        return "فلل وقصور"
    if "بيوت" in category or "منازل" in category:
        return "بيوت ومنازل"
    if "عمار" in category:
        return "عمارة سكنية"
    if "شقق" in category:
        return "شقق"
    return category or "—"


def to_record(L: Listing, today: str) -> dict:
    def pick(pred):
        return next((s for s in L.specs if pred(s)), "")
    size = pick(lambda s: s.startswith("المساحة")) or pick(lambda s: s.startswith("مساحة الأرض"))
    m = re.search(r"([\d,\.]+)", size)
    price = re.search(r"([\d,\.]+)", L.price or "")
    return {
        "id": L.id, "url": L.url, "title": L.title,
        "group": L.group or "سكني", "type": type_label(L.category, L.group),
        "invest": "نعم" if L.invest else "",
        "land_use": pick(lambda s: s in LAND_USE),
        "area": L.neighborhood, "city": L.city,
        "price": L.price,
        "price_num": float(price.group(1).replace(",", "")) if price else None,
        "period": L.period,
        "rooms": pick(lambda s: bool(ROOMS_RE.search(s))),
        "size": float(m.group(1).replace(",", "")) if m else None,
        "furnished": pick(lambda s: s in FURNISH_LABELS),
        "seller_name": L.seller_name or ("فرد" if not L.badge else L.badge),
        "phone_mask": L.phone_mask, "posted": L.posted,
        "first_seen": today, "last_seen": today,
        "category": L.category, "location": L.location, "neighborhood": L.neighborhood,
    }


def record_listing(rec: dict) -> Listing:
    return Listing(id=rec["id"], url=rec["url"], category=rec.get("category", ""), group=rec.get("group", ""),
                   location=rec.get("location", ""), neighborhood=rec.get("neighborhood", ""))


def sorted_records(recs: list[dict]) -> list[dict]:
    return sorted(recs, key=lambda r: priority_key(record_listing(r)))


def is_hot(rec: dict) -> bool:
    L = record_listing(rec)
    return type_rank(L) <= 1 and area_rank(L) < 5


def make_excel(inv: dict, today: str) -> tuple[Path, int, int]:
    active = [r for r in inv.values() if days_between(r.get("last_seen", today), today) < ACTIVE_DAYS]
    path = build_workbook(sorted_records(active), EXCEL_FILE, today, AREA_PRIORITY, is_hot)
    return path, len(active), sum(1 for r in active if r.get("first_seen") == today)


def send_text(message: str, dry: bool) -> None:
    if dry:
        print(f"  [DRY] {message}")
        return
    try:
        requests.post(WEBHOOK, json={"username": "صياد السوق المفتوح", "content": message}, timeout=30)
    except requests.RequestException as e:
        print(f"  ! ديسكورد: {e}")


def send_file(path: Path, message: str, dry: bool) -> bool:
    if dry:
        print(f"  [DRY] ملف: {path} — {message}")
        return True
    for _ in range(5):
        with open(path, "rb") as fh:
            r = requests.post(
                WEBHOOK,
                data={"payload_json": json.dumps({"username": "صياد السوق المفتوح", "content": message})},
                files={"files[0]": (path.name, fh,
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                timeout=60,
            )
        if r.status_code in (200, 204):
            return True
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        print(f"  ! ديسكورد (ملف) {r.status_code}: {r.text[:200]}")
        time.sleep(3)
    return False


# ---------------------------------------------------------------- التشغيل



PAGE_SIZE = 30


def result_count(html: str) -> int | None:
    """العدد الحقيقي للنتائج من عنوان الصفحة، مثل: فلل - قصور للإيجار في بركاء الباطنة (12).
    مهم: الموقع يكمّل الصفحة بإعلانات مقترحة من أماكن ثانية لما تكون النتائج قليلة."""
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    if not h1:
        return None
    m = re.search(r"\(\s*([\d,٬]+)\s*\)", h1.get_text(" ", strip=True).replace("\u200f", ""))
    return int(re.sub(r"[,٬]", "", m.group(1))) if m else None


def crawl_jobs() -> list[dict]:
    """كل الأقسام × المناطق، بالأولوية: فلل، بيوت، شقق، مكاتب، الباقي — وبركاء قبل مسقط."""
    jobs = []
    for city, hood in AREAS:
        for cat, group in CATEGORIES.items():
            L = Listing(id=0, url="", category=cat.replace("-", " "), group=group,
                        neighborhood=hood or "", location=hood or city)
            jobs.append({"city": city, "hood": hood, "cat": cat, "page": 1, "total": None,
                         "_rank": (type_rank(L), area_rank(L))})
    jobs.sort(key=lambda j: j["_rank"])
    for j in jobs:
        j.pop("_rank")
    return jobs


def crawl_section(job: dict, known: set[int], deadline: float, full: bool,
                  found: list, seen_now: set[int]) -> bool:
    """يزحف قسم واحد من صفحة job['page']. يرجع True إذا خلص القسم."""
    city, hood, cat = job["city"], job["hood"], job["cat"]
    label = f"{hood or city} / {cat}"
    max_pages = MAX_PAGES_BACKFILL if full else MAX_PAGES_INCREMENTAL
    prev_ids: set[int] = set()
    while job["page"] <= max_pages:
        if time.time() > deadline:
            return False
        page = job["page"]
        CRAWL_STATS["attempts"] += 1
        html = fetch(search_url(city, hood, cat, page))
        time.sleep(REQUEST_DELAY)
        if not html:
            return True
        cards = parse_cards(html)
        CRAWL_STATS["pages"] += 1
        CRAWL_STATS["cards"] += len(cards)
        CRAWL_STATS["last_html"] = html
        if page == 1:
            job["total"] = result_count(html)
            if job["total"] == 0:
                print(f"  {label}: لا توجد إعلانات")
                return True
        total = job["total"]
        # نأخذ النتائج الحقيقية فقط ونتجاهل "الإعلانات المقترحة"
        if total is not None:
            cards = cards[:max(0, min(PAGE_SIZE, total - (page - 1) * PAGE_SIZE))]
        else:
            cards = cards[:PAGE_SIZE]
        ids = {c.id for c in cards}
        if not cards or ids == prev_ids:
            return True
        if not any(location_ok(c, city, hood) for c in cards):
            print(f"  {label} ص{page}: كلها إعلانات مقترحة من مناطق ثانية — توقف")
            return True
        prev_ids = ids
        seen_now |= ids
        for c in cards:
            c.group = CATEGORIES[cat]
        new_cards = [c for c in cards if c.id not in known]
        found.extend((c, city, hood) for c in new_cards)
        print(f"  {label} ص{page}: {len(cards)} إعلان، جديد {len(new_cards)}")
        job["page"] += 1
        if not full and not new_cards:
            return True
        if (page * PAGE_SIZE >= total) if total is not None else (len(cards) < PAGE_SIZE):
            return True
    return True


def to_pending(L: Listing, city: str, hood: str | None) -> dict:
    d = asdict(L)
    d["_city"], d["_hood"] = city, hood
    return d


def from_pending(d: dict) -> tuple[Listing, str, str | None]:
    d = dict(d)
    city, hood = d.pop("_city"), d.pop("_hood")
    known = set(Listing.__dataclass_fields__)
    return Listing(**{k: v for k, v in d.items() if k in known}), city, hood


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="اطبع بدل الإرسال لديسكورد")
    ap.add_argument("--backfill", action="store_true", help="ابدأ من الصفر: اسحب كل الإعلانات")
    ap.add_argument("--report", action="store_true", help="أرسل ملف الإكسل الآن")
    ap.add_argument("--debug", action="store_true", help="(للتوافق مع الـ workflow القديم)")
    ap.add_argument("--parse-file", help="اختبار التحليل على ملف HTML محفوظ")
    args, _unknown = ap.parse_known_args()

    if args.parse_file:
        cards = parse_cards(Path(args.parse_file).read_text(encoding="utf-8"))
        for c in cards:
            why = basic_reject(c, c.city or "مسقط", None)
            print(json.dumps({**asdict(c), "reject": why}, ensure_ascii=False))
        return 0

    started = time.time()
    deadline = started + RUN_BUDGET
    st = load_state()
    st.setdefault("crawl_queue", [])
    st.setdefault("crawl_mode", "")
    today = today_muscat()
    dry = args.dry_run or not WEBHOOK
    if not WEBHOOK and not args.dry_run:
        names = [k for k in os.environ if "WEBHOOK" in k.upper() or "DISCORD" in k.upper()]
        print(f"! ما لقيت رابط ديسكورد. أسماء متاحة: {names or 'لا شيء'} — سأطبع فقط")

    blocked_until = st.get("blocked_until", "")
    if blocked_until and now_muscat().strftime("%Y-%m-%d %H:%M") < blocked_until:
        print(f"⏸️ السوق المفتوح حاجب البوت — ما راح ألمس الموقع قبل {blocked_until} (مسقط).")
        return 0

    first = args.backfill or os.environ.get("BACKFILL") == "1" or not st["initialized"]
    if first:
        st = fresh_state()
        st.update(backfill_active=True, crawl_queue=crawl_jobs(), crawl_mode="backfill", initialized=True)
    report_due = (args.report or os.environ.get("REPORT") == "1"
                  or (now_muscat().hour >= REPORT_HOUR and st["last_report"] != today))
    if report_due and not st["backfill_active"] and st["crawl_mode"] != "report":
        st.update(crawl_queue=crawl_jobs(), crawl_mode="report")   # تحديث كامل للتقرير اليومي
    full_mode = bool(st["crawl_queue"])
    mode = ("سحب كامل من الصفر" if first else
            "إكمال السحب الأول" if st["backfill_active"] else
            "تحديث يومي + إكسل" if st["crawl_mode"] == "report" else "الجديد فقط")
    print(f"الوضع: {mode} | {now_muscat():%Y-%m-%d %H:%M} مسقط | "
          f"أقسام باقية: {len(st['crawl_queue'])} | بانتظار الفحص: {len(st['pending'])}")

    already, fatima_phones = load_already_sent(st)
    st["seen"] |= already
    inv: dict = st["inventory"]
    pending_ids = {d["id"] for d in st["pending"]}
    known = st["seen"] | st["rejected"] | pending_ids | {int(k) for k in inv}
    found: list = []
    seen_now: set[int] = set()
    blocked = False

    if full_mode:
        # نصف وقت التشغيل للزحف، والباقي لفحص الإعلانات
        crawl_deadline = started + RUN_BUDGET * 0.5
        while st["crawl_queue"] and time.time() < crawl_deadline and not blocked:
            job = st["crawl_queue"][0]
            try:
                if crawl_section(job, known, crawl_deadline, True, found, seen_now):
                    st["crawl_queue"].pop(0)
            except Blocked:
                blocked = True
        print(f"أقسام باقية للزحف: {len(st['crawl_queue'])}")
    else:
        for job in crawl_jobs():
            if time.time() > started + RUN_BUDGET * 0.5 or blocked:
                break
            try:
                crawl_section(job, known, started + RUN_BUDGET * 0.5, False, found, seen_now)
            except Blocked:
                blocked = True

    if CRAWL_STATS["attempts"] and CRAWL_STATS["cards"] == 0 and not blocked:
        dump = Path("debug") / "last_page.html"
        dump.parent.mkdir(exist_ok=True)
        dump.write_text(CRAWL_STATS["last_html"] or "", encoding="utf-8")
        print(f"! ما قدرت أقرأ أي إعلان — تغير شكل الصفحة غالباً. حفظت آخر صفحة في {dump}")
        if not dry:
            save_state(st)
        return 2

    for lid in seen_now:  # الإعلانات القديمة التي ما زالت موجودة في الموقع
        if str(lid) in inv:
            inv[str(lid)]["last_seen"] = today

    # إزالة التكرار + فلترة سريعة، والباقي لطابور الفحص
    uniq: dict[int, tuple[Listing, str, str | None]] = {}
    for item in found:
        L, city, hood = item
        cur = uniq.get(L.id)
        if cur is None or (not location_ok(*cur) and location_ok(L, city, hood)):
            uniq[L.id] = item
    stats: dict[str, int] = {}

    def reject(lid: int, why: str):
        if not why.startswith("خارج النطاق"):
            st["rejected"].add(lid)
        key = why.split(":")[0].split("(")[0].strip()
        stats[key] = stats.get(key, 0) + 1

    for lid, (L, city, hood) in uniq.items():
        why = basic_reject(L, city, hood)
        if why:
            reject(lid, why)
        else:
            st["pending"].append(to_pending(L, city, hood))

    # فحص صفحة كل إعلان (الأهم أولاً) حتى نهاية وقت التشغيل
    queue = sorted((from_pending(d) for d in st["pending"]), key=lambda t: priority_key(t[0]))
    matched: list[Listing] = []
    done = 0
    for L, city, hood in queue:
        if time.time() > deadline - 20 or blocked:
            break
        if CHECK_DETAILS:
            try:
                enrich_from_details(L)
            except Blocked:
                blocked = True
                break
            time.sleep(REQUEST_DELAY)
        why = detail_reject(L) if CHECK_DETAILS else ""
        done += 1
        if why:
            reject(L.id, why)
            continue
        L.invest = bool(INVEST_RE.search(f"{L.title} {L.description}"))
        L.fatima_phone = bool(L.phone_mask) and phone_matches(L.phone_mask, fatima_phones)
        matched.append(L)
        rec = to_record(L, today)
        if str(L.id) in inv:
            rec["first_seen"] = inv[str(L.id)].get("first_seen", today)
        inv[str(L.id)] = rec
    done_ids = {L.id for L, _, _ in queue[:done]}
    st["pending"] = [d for d in st["pending"] if d["id"] not in done_ids]

    matched.sort(key=priority_key)
    print(f"\nمطابق جديد: {len(matched)} | مرفوض: {sum(stats.values())} | "
          f"المخزون: {len(inv)} | باقي للفحص: {len(st['pending'])}")
    for k, v in sorted(stats.items(), key=lambda x: -x[1]):
        print(f"  - {k}: {v}")

    # ديسكورد: الجديد يرسل فوراً. أثناء السحب الأول: الفلل والبيوت فوراً، والباقي في الإكسل
    if st["backfill_active"] and not BACKFILL_TO_DISCORD:
        now = [L for L in matched if type_rank(L) <= 1]
        sent = notify(now, dry) if now else []
        sent += [L.id for L in matched if type_rank(L) > 1]
    else:
        sent = notify(matched, dry) if matched else []
    st["seen"].update(sent)

    for k in [k for k, r in inv.items() if days_between(r.get("last_seen", today), today) > FORGET_DAYS]:
        inv.pop(k)

    if blocked:
        from datetime import timedelta
        until = (now_muscat() + timedelta(hours=BLOCK_HOURS)).strftime("%Y-%m-%d %H:%M")
        st["blocked_until"] = until
        print(f"⏸️ السوق المفتوح حجب البوت (فحص حماية). وقفت، وبحاول بعد {BLOCK_HOURS} ساعات ({until}).")
        if st.get("block_notified") != today:
            send_text(f"⏸️ السوق المفتوح حاجب البوت حالياً (فحص حماية ضد البوتات). "
                      f"البوت وقف وما بيضغط على الموقع، وبيحاول مرة ثانية بعد {BLOCK_HOURS} ساعات.", dry)
            st["block_notified"] = today
        if not dry:
            save_state(st)
        return 0
    st["blocked_until"] = ""

    crawl_done = not st["crawl_queue"]
    finished_backfill = st["backfill_active"] and crawl_done and not st["pending"]
    finished_report = st["crawl_mode"] == "report" and crawl_done and not st["backfill_active"]
    if finished_backfill or finished_report:
        path, active, new_today = make_excel(inv, today)
        title = "📊 كل إعلانات الإيجار من الملاك (السحب الأول)" if finished_backfill else "📊 التقرير اليومي"
        msg = f"{title} — {today}\nإعلانات نشطة: {active} • جديد اليوم: {new_today}"
        if send_file(path, msg, dry) and finished_report:
            st["last_report"] = today   # ملف السحب الأول لا يلغي تقرير 9 مساءً
        st["backfill_active"] = False
        st["crawl_mode"] = ""
        print(f"إكسل: {path} ({active} إعلان)")
    elif st["backfill_active"]:
        print(f"السحب الأول مستمر — أقسام باقية {len(st['crawl_queue'])}، إعلانات باقية للفحص {len(st['pending'])}")
        send_text(f"⏳ السحب الأول شغال — لقيت حتى الآن {len(inv)} إعلان من الملاك • "
                  f"باقي {len(st['crawl_queue'])} قسم و{len(st['pending'])} إعلان للفحص. "
                  f"الفلل والبيوت توصلك أول بأول، والباقي في الإكسل لما يخلص.", dry)

    if not dry:
        save_state(st)
    print(f"تم في {int(time.time() - started)} ثانية.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
