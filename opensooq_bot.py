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
from pathlib import Path
from urllib.parse import quote, unquote

import requests
from bs4 import BeautifulSoup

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
    "مطاعم-وكافيهات-للايجار": "تجاري",
    "طابق-كامل-للايجار": "تجاري",
    "فنادق-للايجار": "تجاري",
    "مصانع-للايجار": "تجاري",
    "سكن-موظفين-للايجار": "تجاري",
    "عيادات-للايجار": "تجاري",
    "مجمعات-للايجار": "تجاري",
    "سوبرماركت-للايجار": "تجاري",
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
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
# قناة التجاري والأراضي (اختيارية — بدونها يرسل لنفس القناة)
WEBHOOK_COMMERCIAL = os.environ.get("DISCORD_WEBHOOK_URL_COMMERCIAL", "").strip() or WEBHOOK
KEYWORD_FILTER = os.environ.get("KEYWORD_FILTER", "1") != "0"
CHECK_DETAILS = os.environ.get("CHECK_DETAILS", "1") != "0"
MAX_PAGES_BACKFILL = int(os.environ.get("MAX_PAGES_BACKFILL", "120"))
MAX_PAGES_INCREMENTAL = int(os.environ.get("MAX_PAGES_INCREMENTAL", "5"))
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY", "1.5"))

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


def fetch(url: str, tries: int = 3) -> str | None:
    for attempt in range(1, tries + 1):
        try:
            r = session.get(url, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code == 404:
                return None
            print(f"  ! HTTP {r.status_code} {unquote(url)} (محاولة {attempt})")
        except requests.RequestException as e:
            print(f"  ! خطأ شبكة {e} (محاولة {attempt})")
        time.sleep(3 * attempt)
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


# ---------------------------------------------------------------- الحالة والمخزون

INVENTORY_FILE = Path(os.environ.get("INVENTORY_FILE", "listings.json"))
EXCEL_FILE = Path(os.environ.get("EXCEL_FILE", "reports/opensooq_rentals.xlsx"))
BACKFILL_TO_DISCORD = os.environ.get("BACKFILL_TO_DISCORD", "0") == "1"
ACTIVE_DAYS = int(os.environ.get("ACTIVE_DAYS", "2"))     # يعتبر الإعلان نشطاً إذا ظهر خلال آخر يومين
FORGET_DAYS = int(os.environ.get("FORGET_DAYS", "30"))    # يحذف من المخزون بعد شهر من اختفائه


def today_muscat() -> str:
    from datetime import datetime, timezone, timedelta
    return (datetime.now(timezone.utc) + timedelta(hours=4)).strftime("%Y-%m-%d")


def days_between(a: str, b: str) -> int:
    from datetime import date
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            data["seen"] = set(data.get("seen", []))
            data["rejected"] = set(data.get("rejected", []))
            data.setdefault("short_links", {})
            return data
        except Exception as e:
            print(f"! ملف الحالة تالف ({e}) — سيبدأ من جديد")
    return {"seen": set(), "rejected": set(), "initialized": False}


def save_state(st: dict) -> None:
    out = {
        "initialized": True,
        "seen": sorted(st["seen"]),
        "rejected": sorted(st["rejected"])[-20000:],
        "short_links": st.get("short_links", {}),
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    STATE_FILE.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


def load_inventory() -> dict[str, dict]:
    if INVENTORY_FILE.exists():
        try:
            return json.loads(INVENTORY_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"! ملف المخزون تالف ({e})")
    return {}


def save_inventory(inv: dict[str, dict]) -> None:
    INVENTORY_FILE.write_text(json.dumps(inv, ensure_ascii=False, indent=0), encoding="utf-8")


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


def make_excel(inv: dict[str, dict], today: str) -> Path:
    from excel_report import build_workbook
    active = [r for r in inv.values() if days_between(r.get("last_seen", today), today) < ACTIVE_DAYS]
    return build_workbook(sorted_records(active), EXCEL_FILE, today, AREA_PRIORITY, is_hot)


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

CRAWL_STATS = {"pages": 0, "cards": 0, "last_html": ""}


def crawl(full: bool, known: set[int]) -> tuple[list[tuple[Listing, str, str | None]], set[int]]:
    """full=True: كل الصفحات (السحب الأول والتحديث اليومي). يرجع الجديد + كل الأرقام التي ظهرت."""
    found: list[tuple[Listing, str, str | None]] = []
    seen_now: set[int] = set()
    max_pages = MAX_PAGES_BACKFILL if full else MAX_PAGES_INCREMENTAL
    for city, hood in AREAS:
        for cat in CATEGORIES:
            label = f"{hood or city} / {cat}"
            prev_ids: set[int] = set()
            for page in range(1, max_pages + 1):
                url = search_url(city, hood, cat, page)
                html = fetch(url)
                time.sleep(REQUEST_DELAY)
                if not html:
                    break
                cards = parse_cards(html)
                CRAWL_STATS["pages"] += 1
                CRAWL_STATS["cards"] += len(cards)
                CRAWL_STATS["last_html"] = html
                ids = {c.id for c in cards}
                if not cards or ids == prev_ids:
                    break
                prev_ids = ids
                seen_now |= ids
                for c in cards:
                    c.group = CATEGORIES[cat]
                new_cards = [c for c in cards if c.id not in known]
                found.extend((c, city, hood) for c in new_cards)
                print(f"  {label} ص{page}: {len(cards)} إعلان، جديد {len(new_cards)}")
                if not full and not new_cards:
                    break
    return found, seen_now


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="اطبع بدل الإرسال لديسكورد")
    ap.add_argument("--backfill", action="store_true", help="اسحب كل الإعلانات الموجودة من الصفر")
    ap.add_argument("--report", action="store_true", help="تحديث كامل + إرسال ملف الإكسل")
    ap.add_argument("--parse-file", help="اختبار التحليل على ملف HTML محفوظ")
    args = ap.parse_args()

    if args.parse_file:
        cards = parse_cards(Path(args.parse_file).read_text(encoding="utf-8"))
        for c in cards:
            why = basic_reject(c, c.city or "مسقط", None)
            print(json.dumps({**asdict(c), "reject": why}, ensure_ascii=False))
        return 0

    st = load_state()
    inv = load_inventory()
    today = today_muscat()
    backfill = args.backfill or os.environ.get("BACKFILL") == "1" or not st.get("initialized")
    report = backfill or args.report or os.environ.get("REPORT") == "1"
    full = backfill or report
    mode = "سحب كامل من الصفر" if backfill else ("تحديث يومي + إكسل" if report else "الجديد فقط")
    print(f"الوضع: {mode} | التاريخ: {today}")
    dry = args.dry_run or not WEBHOOK
    if not WEBHOOK and not args.dry_run:
        print("! DISCORD_WEBHOOK_URL غير موجود — سأطبع فقط")

    if backfill:
        st["seen"], st["rejected"], inv = set(), set(), {}

    already, fatima_phones = load_already_sent(st)
    st["seen"] |= already
    known = st["seen"] | st["rejected"]
    found, seen_now = crawl(full, known)
    if CRAWL_STATS["cards"] == 0:
        dump = Path("debug") / "last_page.html"
        dump.parent.mkdir(exist_ok=True)
        dump.write_text(CRAWL_STATS["last_html"] or "", encoding="utf-8")
        print(f"! ما قدرت أقرأ أي إعلان من {CRAWL_STATS['pages']} صفحة — "
              f"الموقع حجب الطلب أو تغير شكل الصفحة. حفظت آخر صفحة في {dump}")
        return 2

    # الإعلانات القديمة التي ما زالت موجودة في الموقع
    for lid in seen_now:
        if str(lid) in inv:
            inv[str(lid)]["last_seen"] = today

    # إزالة التكرار (نفس الإعلان قد يظهر في أكثر من قسم)
    uniq: dict[int, tuple[Listing, str, str | None]] = {}
    for item in found:
        L, city, hood = item
        cur = uniq.get(L.id)
        if cur is None or (not location_ok(*cur) and location_ok(L, city, hood)):
            uniq[L.id] = item

    matched: list[Listing] = []
    stats: dict[str, int] = {}
    for lid, (L, city, hood) in uniq.items():
        why = basic_reject(L, city, hood)
        if not why and CHECK_DETAILS:
            enrich_from_details(L)
            time.sleep(REQUEST_DELAY)
            why = detail_reject(L)
        if why:
            if not why.startswith("خارج النطاق"):
                st["rejected"].add(lid)
            key = why.split(":")[0].split("(")[0].strip()
            stats[key] = stats.get(key, 0) + 1
        else:
            L.invest = bool(INVEST_RE.search(f"{L.title} {L.description}"))
            L.fatima_phone = bool(L.phone_mask) and phone_matches(L.phone_mask, fatima_phones)
            matched.append(L)
            inv[str(lid)] = to_record(L, today)

    matched.sort(key=priority_key)
    print(f"\nمطابق جديد: {len(matched)} | مرفوض: {sum(stats.values())} | المخزون: {len(inv)}")
    for k, v in sorted(stats.items(), key=lambda x: -x[1]):
        print(f"  - {k}: {v}")

    # ديسكورد: رسائل للجديد (في السحب الأول: الإكسل فقط بدل مئات الرسائل)
    if matched and (not backfill or BACKFILL_TO_DISCORD):
        sent = notify(matched, dry)
    else:
        sent = [L.id for L in matched]
    st["seen"].update(sent)

    # تنظيف المخزون من الإعلانات المختفية منذ مدة
    for k in [k for k, r in inv.items() if days_between(r.get("last_seen", today), today) > FORGET_DAYS]:
        inv.pop(k)

    if report:
        path = make_excel(inv, today)
        active = sum(1 for r in inv.values() if days_between(r["last_seen"], today) < ACTIVE_DAYS)
        new_today = sum(1 for r in inv.values() if r.get("first_seen") == today)
        title = "📊 كل إعلانات الإيجار من الملاك (السحب الأول)" if backfill else "📊 التقرير اليومي"
        msg = f"{title} — {today}\nإعلانات نشطة: {active} • جديد اليوم: {new_today}"
        send_file(path, msg, dry)
        print(f"إكسل: {path} ({active} إعلان)")

    if not dry:
        save_state(st)
        save_inventory(inv)
    print(f"تم. رسائل مرسلة: {0 if backfill and not BACKFILL_TO_DISCORD else len(sent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
