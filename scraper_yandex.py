"""
Yandex Maps Playwright scraper — Stage 3.

Same public interface as scraper_2gis.py:
  ScraperYandex(cfg).run(tasks, saved_urls, on_card, on_reviews)

Flow per task:
  1. search_cards()  — open Yandex Maps search, scroll sidebar, collect org URLs
  2. parse_card()    — open each org URL, scrape all fields + reviews

Yandex-specific notes:
  - Card URLs: https://yandex.ru/maps/org/<slug>/<oid>/
  - Reviews:   https://yandex.ru/maps/org/<slug>/<oid>/reviews/
  - Anti-bot:  SmartCaptcha — detected and surfaced as CaptchaError
  - DOM:       heavily obfuscated class names; multiple selector fallbacks
"""

import asyncio
import hashlib
import logging
import random
import re
from typing import Optional
from urllib.parse import quote

from playwright.async_api import Page, async_playwright, TimeoutError as PWTimeout

from models import (
    BusinessCard, Phone, Review,
    BOOKING_DOMAINS, BOOKING_TEXT_PATTERNS,
    _normalize_wa, _normalize_tg,
)
from utils import async_random_delay, is_captcha_page, retry_async, find_pain_points
from analyzer import analyse

logger = logging.getLogger(__name__)

BASE_URL = "https://yandex.ru/maps"

# Yandex Maps numeric city IDs + URL slugs for the most common Russian cities
_CITY_SLUGS: dict[str, tuple[str, str]] = {
    "москва":           ("213", "moscow"),
    "санкт-петербург":  ("2",   "saint-petersburg"),
    "спб":              ("2",   "saint-petersburg"),
    "новосибирск":      ("65",  "novosibirsk"),
    "екатеринбург":     ("54",  "yekaterinburg"),
    "казань":           ("43",  "kazan"),
    "нижний новгород":  ("47",  "nizhny_novgorod"),
    "краснодар":        ("35",  "krasnodar"),
    "самара":           ("51",  "samara"),
    "уфа":              ("172", "ufa"),
    "ростов-на-дону":   ("39",  "rostov_na_donu"),
    "омск":             ("66",  "omsk"),
    "челябинск":        ("56",  "chelyabinsk"),
    "красноярск":       ("62",  "krasnoyarsk"),
    "пермь":            ("50",  "perm"),
    "воронеж":          ("193", "voronezh"),
    "волгоград":        ("38",  "volgograd"),
    "саратов":          ("194", "saratov"),
    "тюмень":           ("197", "tyumen"),
    "тольятти":         ("240", "tolyatti"),
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_id(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:16]


def _clean_url(url: str) -> str:
    return url.split("?")[0].rstrip("/")


def _search_url(city: str, category: str) -> str:
    """
    Build a Yandex Maps search URL. Prefer the city-specific path when the
    city is in the known-slug table; fall back to the ?text= form.
    """
    key = city.lower().strip()
    enc = quote(category)
    if key in _CITY_SLUGS:
        cid, slug = _CITY_SLUGS[key]
        return f"{BASE_URL}/{cid}/{slug}/search/{enc}/"
    # generic text search — Yandex resolves the city from the query
    text = quote(f"{category} {city}")
    return f"{BASE_URL}/?text={text}"


def _make_reviews_url(card_url: str) -> Optional[str]:
    """
    Build the /reviews sub-URL from a Yandex Maps org URL.
    Handles both yandex.ru and yandex.com (redirect target).
    """
    clean = _clean_url(card_url)
    if "/reviews" in clean:
        return clean
    # strip query string fully, match base org URL (ru or com)
    m = re.match(r"(https://yandex\.[a-z]+/maps/org/[^/]+/\d+)", clean)
    if m:
        return m.group(1) + "/reviews/"
    return None


def _is_booking_url(href: str) -> bool:
    if not href:
        return False
    href_lower = href.lower()
    return any(domain in href_lower for domain in BOOKING_DOMAINS)


def _is_booking_text(text: str) -> bool:
    if not text:
        return False
    text_lower = text.lower().strip()
    return any(pat in text_lower for pat in BOOKING_TEXT_PATTERNS)


# Yandex SmartCaptcha shows these strings in actual block pages.
# "captcha" alone is NOT a signal — yandex.ru/captchapgrd is a legit JS lib URL.
_CAPTCHA_SIGNALS_YANDEX = [
    "showcaptcha",
    "smartcaptcha-js",
    "я не робот",
    "i am not a robot",
    "captcha-delivery",
    "антибот",
]


def _is_yandex_captcha(content: str) -> bool:
    if len(content) < 5000:
        # Full search page is 2MB+; a tiny page is almost always a block page
        low = content.lower()
        return "captcha" in low or "forbidden" in low or is_captcha_page(content)
    low = content.lower()
    return any(s in low for s in _CAPTCHA_SIGNALS_YANDEX)


# ---------------------------------------------------------------------------
# messenger extraction
# ---------------------------------------------------------------------------

async def _extract_messengers(page: Page) -> tuple[Optional[str], Optional[str]]:
    whatsapp: Optional[str] = None
    telegram: Optional[str] = None

    # expand "show all" buttons
    try:
        expand = page.locator(
            "button:has-text('Показать'), button:has-text('Ещё'), "
            "[class*='more'], [class*='expand']"
        )
        for i in range(min(await expand.count(), 5)):
            try:
                await expand.nth(i).click(timeout=2000)
                await page.wait_for_timeout(500)
            except Exception:
                pass
    except Exception:
        pass

    # scan <a href>
    try:
        all_links = await page.locator("a[href]").all()
        for el in all_links:
            try:
                href = (await el.get_attribute("href", timeout=800)) or ""
            except Exception:
                continue
            wa = _normalize_wa(href)
            if wa and not whatsapp:
                whatsapp = wa
                continue
            tg = _normalize_tg(href)
            if tg and not telegram:
                telegram = tg
    except Exception as e:
        logger.debug(f"_extract_messengers link scan: {e}")

    # text fallback
    if not whatsapp or not telegram:
        try:
            body = await page.locator("body").inner_text(timeout=5000)
            if not whatsapp:
                m = re.search(
                    r"(?:wa\.me|api\.whatsapp\.com/send\?phone=)[/=]?(\+?[\d]{10,15})",
                    body,
                )
                if m:
                    digits = re.sub(r"\D", "", m.group(1))
                    whatsapp = f"https://wa.me/{digits}"
            if not telegram:
                m = re.search(r"t\.me/([A-Za-z0-9_]{4,})", body)
                if m:
                    telegram = f"https://t.me/{m.group(1)}"
                else:
                    m = re.search(
                        r"telegram[^@]{0,80}@([A-Za-z0-9_]{4,})",
                        body, re.IGNORECASE,
                    )
                    if m:
                        telegram = f"https://t.me/{m.group(1)}"
        except Exception as e:
            logger.debug(f"_extract_messengers text fallback: {e}")

    return whatsapp, telegram


# ---------------------------------------------------------------------------
# booking detection
# ---------------------------------------------------------------------------

async def _detect_booking(page: Page) -> tuple[bool, Optional[str]]:
    try:
        all_links = await page.locator("a[href]").all()
        for el in all_links:
            try:
                href = (await el.get_attribute("href", timeout=800)) or ""
            except Exception:
                continue
            if _is_booking_url(href):
                return True, href
            try:
                text = await el.inner_text(timeout=800)
                if _is_booking_text(text):
                    return True, href or None
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"_detect_booking links: {e}")

    try:
        buttons = await page.locator("button").all()
        for el in buttons:
            try:
                text = await el.inner_text(timeout=800)
                if _is_booking_text(text):
                    return True, None
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"_detect_booking buttons: {e}")

    try:
        srcs = await page.evaluate("""() => {
            return [...document.querySelectorAll('iframe[src],script[src]')]
                .map(e => e.src || e.getAttribute('src'));
        }""")
        for src in (srcs or []):
            if src and _is_booking_url(src):
                return True, src
    except Exception as e:
        logger.debug(f"_detect_booking iframe: {e}")

    return False, None


# ---------------------------------------------------------------------------
# reviews
# ---------------------------------------------------------------------------

async def _parse_reviews(
    page: Page, card_url: str, card_id: str, max_reviews: int
) -> list[Review]:
    reviews_url = _make_reviews_url(card_url)
    navigated = False

    # Build reviews URL from the ACTUAL current page URL (Yandex redirects ru→com)
    current_reviews_url = _make_reviews_url(page.url) or reviews_url

    # Strategy 1: navigate directly to /reviews/ sub-URL (most complete review set)
    if current_reviews_url:
        try:
            await page.goto(current_reviews_url, wait_until="load", timeout=30000)
            try:
                await page.wait_for_selector(".business-review-view", timeout=10000)
            except Exception:
                await asyncio.sleep(3)
            navigated = True
        except Exception as e:
            logger.debug(f"Не удалось перейти на /reviews: {e}")

    # Strategy 2: click the reviews TAB — Yandex uses div[role="tab"], NOT <a>
    if not navigated:
        try:
            tab = page.locator(
                "div[role='tab'][aria-label*='тзыв'], "
                "[class*='tabs-select-view__title'][class*='_name_reviews'], "
                "div[role='tab']:has-text('Отзывы')"
            ).first
            if await tab.count() > 0:
                await tab.click(timeout=4000)
                await asyncio.sleep(3)
                navigated = True
        except Exception:
            pass

    reviews: list[Review] = []
    collected_ids: set[str] = set()
    stale = 0
    max_stale = 10

    while len(reviews) < max_reviews and stale < max_stale:
        new = await _collect_review_items(page, card_id, collected_ids, max_reviews)
        reviews.extend(new)
        stale = 0 if new else stale + 1

        if len(reviews) >= max_reviews:
            break

        # Scroll via mouse.wheel (works on Yandex SPA fixed-height panels)
        # and JS scrollTop fallback for the overflow container
        try:
            rev_el = page.locator(".business-review-view").last
            if await rev_el.count() > 0:
                await rev_el.hover(timeout=2000)
            await page.mouse.wheel(0, 2000)
        except Exception:
            pass

        try:
            await page.evaluate(r"""() => {
                const reviewEl = document.querySelector('.business-review-view');
                if (!reviewEl) return;
                let node = reviewEl.parentElement;
                while (node && node !== document.body) {
                    const s = window.getComputedStyle(node);
                    if (['auto','scroll','overlay'].includes(s.overflowY)
                            && node.scrollHeight > node.clientHeight) {
                        node.scrollTop += 2000;
                        return;
                    }
                    node = node.parentElement;
                }
                window.scrollBy(0, 2000);
            }""")
        except Exception:
            pass

        await async_random_delay(1.2, 2.5)

        # "load more" button — Yandex reviews page uses this pattern
        try:
            more = page.locator(
                "button:has-text('Показать ещё'), "
                "button:has-text('Загрузить ещё'), "
                "button:has-text('Ещё отзывы'), "
                "button:has-text('Следующие'), "
                "[class*='show-more'], [class*='pager']"
            ).first
            if await more.count() > 0:
                await more.click(timeout=3000)
                await async_random_delay(1.5, 2.5)
                stale = 0
        except Exception:
            pass

    return reviews[:max_reviews]


async def _collect_review_items(
    page: Page, card_id: str, collected_ids: set[str], max_reviews: int
) -> list[Review]:
    new_reviews: list[Review] = []

    selectors = [
        # Exact class selector — does NOT match child elements like
        # business-review-view__body / business-review-view__author-name
        ".business-review-view",
        "[class*='ReviewItem']",
        "[class*='review-item']",
        "[class*='ReviewsViewItem']",
        "li[class*='review']",
    ]

    items = None
    for sel in selectors:
        try:
            found = page.locator(sel)
            if await found.count() > 0:
                items = found
                break
        except Exception:
            continue

    if items is None:
        return []

    count = await items.count()
    # Only scan as many items as we still need — avoids iterating 800+ elements on Yandex
    need = max_reviews - len(collected_ids)
    for i in range(min(count, need * 3 + 5)):
        if len(new_reviews) >= need:
            break

        item = items.nth(i)
        try:
            html = await item.inner_html(timeout=2000)
            # Use bytes 200-1000 — the first 200 bytes are an identical wrapper
            # on every Yandex review element; unique content starts later.
            key = hashlib.md5(html[200:1000].encode()).hexdigest()
            if key in collected_ids:
                continue
        except Exception:
            key = str(i)
            if key in collected_ids:
                continue

        author = ""
        for sel in [
            "[class*='business-review-view__author-name']",
            "[class*='business-review-view__author']",
            "[class*='author-name']",
            "[class*='user-name']",
        ]:
            try:
                el = item.locator(sel).first
                if await el.count() > 0:
                    author = (await el.inner_text(timeout=1200)).strip()
                    if author:
                        break
            except Exception:
                pass

        date = ""
        for sel in ["time", "[class*='date']", "[class*='Date']", "[class*='_date_']"]:
            try:
                el = item.locator(sel).first
                if await el.count() > 0:
                    date = (
                        await el.get_attribute("datetime", timeout=800)
                        or await el.inner_text(timeout=800)
                    )
                    date = (date or "").strip()
                    if date:
                        break
            except Exception:
                pass

        # expand truncated review text ("Ещё" / "Читать полностью")
        try:
            expand_btn = item.locator(
                "button:has-text('Ещё'), button:has-text('Читать полностью'), "
                "[class*='spoiler'] button, [class*='expand-text']"
            ).first
            if await expand_btn.count() > 0:
                await expand_btn.click(timeout=1000)
                await asyncio.sleep(0.3)
        except Exception:
            pass

        text = ""
        for sel in [
            "[class*='business-review-view__body']",
            "[class*='business-review-view__comment']",
            "[class*='review-text']",
            "p",
        ]:
            try:
                el = item.locator(sel).first
                if await el.count() > 0:
                    text = (await el.inner_text(timeout=1500)).strip()
                    if len(text) > 10:
                        break
            except Exception:
                pass

        rating = await _extract_review_rating(item)

        if text:
            collected_ids.add(key)
            new_reviews.append(Review(
                card_id=card_id,
                author=author,
                date=date,
                rating=rating,
                text=text,
            ))

    return new_reviews


async def _extract_review_rating(item) -> Optional[float]:
    # aria-label approach
    for sel in ["[class*='star']", "[class*='Star']", "[class*='rating']", "[class*='Rating']"]:
        try:
            el = item.locator(sel).first
            if await el.count() == 0:
                continue
            aria = (await el.get_attribute("aria-label", timeout=800)) or ""
            m = re.search(r"(\d)[^/]*(?:из|/)\s*5", aria)
            if m:
                return float(m.group(1))
            m = re.search(r"([\d.]+)", aria)
            if m:
                v = float(m.group(1))
                if 1 <= v <= 5:
                    return v
        except Exception:
            pass

    # count filled stars
    try:
        filled = await item.evaluate("""el => {
            const stars = el.querySelectorAll('[class*="star"], [class*="Star"]');
            if (stars.length >= 1 && stars.length <= 5) return stars.length;
            const filled = [
                ...el.querySelectorAll('[class*="filled"]'),
                ...el.querySelectorAll('[class*="active"]'),
                ...el.querySelectorAll('[class*="_on_"]'),
            ];
            return Math.min(filled.length, 5);
        }""")
        if isinstance(filled, int) and 1 <= filled <= 5:
            return float(filled)
    except Exception:
        pass

    # data attribute
    for attr in ["data-rating", "data-score", "data-value"]:
        try:
            el = item.locator(f"[{attr}]").first
            if await el.count() > 0:
                v = await el.get_attribute(attr, timeout=800)
                if v:
                    val = float(v.replace(",", "."))
                    if 1 <= val <= 5:
                        return val
        except Exception:
            pass

    return None


# ---------------------------------------------------------------------------
# card parsing
# ---------------------------------------------------------------------------

async def parse_card(
    page: Page,
    url: str,
    city: str,
    category: str,
    max_reviews: int = 15,
) -> tuple[Optional[BusinessCard], list[Review]]:
    card_id = _make_id(url)
    clean = _clean_url(url)

    async def _go():
        await page.goto(url, wait_until="load", timeout=30000)
        # wait for card header or org name — indicates React has rendered
        try:
            await page.wait_for_selector(
                "h1, [class*='orgpage-header'], [class*='business-header']",
                timeout=10000,
            )
        except Exception:
            await asyncio.sleep(3)

    try:
        await retry_async(_go, label=url)
    except Exception as e:
        logger.error(f"Не удалось открыть карточку {url}: {e}")
        return None, []

    content = await page.content()
    if _is_yandex_captcha(content):
        raise CaptchaError("Обнаружена капча Яндекса на карточке")

    # name — h1 is always present on Yandex Maps cards
    name = ""
    for sel in [
        "h1",
        "[class*='orgpage-header-view__name']",
        "[class*='business-header-card__title']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                name = (await el.inner_text(timeout=3000)).strip()
                if name:
                    break
        except Exception:
            pass

    # address — confirmed working selector
    address = ""
    for sel in [
        "[class*='orgpage-header-view__address']",
        "[itemprop='streetAddress']",
        "[class*='business-contacts-view__address']",
        "address",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                address = (await el.inner_text(timeout=2000)).strip()
                if address:
                    break
        except Exception:
            pass

    # phones — Yandex hides numbers behind a "Показать номер" button.
    # Click it first, then intercept the revealed tel: link.
    phones: list[Phone] = []
    try:
        show_btn = page.locator(
            "button:has-text('Показать номер'), "
            "button:has-text('Показать телефон'), "
            "a:has-text('Показать номер'), "
            "[class*='phone-number']:has-text('Показать')"
        ).first
        if await show_btn.count() > 0:
            await show_btn.click(timeout=3000)
            await asyncio.sleep(1)
    except Exception:
        pass

    _phone_re = re.compile(
        r"(\+?[78][\s\-\(\d]{9,20})"  # Russian mobile/landline pattern
    )
    for sel in [
        "a[href^='tel:']",
        "[class*='phone-number']",
        "[class*='business-contacts-view__phone']",
        "[class*='orgpage-contacts__phone']",
    ]:
        try:
            els = page.locator(sel)
            cnt = await els.count()
            for i in range(min(cnt, 5)):
                el = els.nth(i)
                href = (await el.get_attribute("href", timeout=500)) or ""
                if href.startswith("tel:"):
                    raw = href[4:].strip()
                else:
                    # Extract just the phone number from text that may also contain
                    # "Показать телефон" or other UI strings
                    full = (await el.inner_text(timeout=800)).strip()
                    m = _phone_re.search(full)
                    raw = m.group(1).strip() if m else full.split("\n")[0].strip()
                # validate: at least 10 digits total
                digits_only = re.sub(r"\D", "", raw)
                if len(digits_only) >= 10 and raw not in [p.raw for p in phones]:
                    phones.append(Phone(raw=raw))
            if phones:
                break
        except Exception:
            pass

    # rating — '[class*="rating"]' returns many elements; grab the one with a float value
    rating: Optional[float] = None
    try:
        # Try aria-label approach on stars container first
        stars_el = page.locator("[class*='stars']").first
        if await stars_el.count() > 0:
            aria = (await stars_el.get_attribute("aria-label", timeout=1000)) or ""
            t = (await stars_el.inner_text(timeout=1000)).strip()
            # aria or text may contain something like "5,0" or "4.7"
            for src in [aria, t]:
                m = re.search(r"([\d][,.][\d])", src)  # matches "5,0" "4.7" etc.
                if m:
                    v = float(m.group(1).replace(",", "."))
                    if 1 <= v <= 5:
                        rating = v
                        break
    except Exception:
        pass

    if rating is None:
        # Fallback: scan rating-related elements for a float value
        try:
            els = page.locator("[itemprop='ratingValue']")
            cnt = await els.count()
            for i in range(min(cnt, 5)):
                content_attr = await els.nth(i).get_attribute("content", timeout=500)
                if content_attr:
                    try:
                        v = float(content_attr.replace(",", "."))
                        if 1 <= v <= 5:
                            rating = v
                            break
                    except ValueError:
                        pass
        except Exception:
            pass

    # review count
    review_count: Optional[int] = None
    for sel in [
        "a[href*='reviews']",
        "[class*='rating-ranking-view__count']",
        "[class*='reviews-count']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                t = (await el.inner_text(timeout=1500)).strip()
                m = re.search(r"(\d+)", t)
                if m:
                    review_count = int(m.group(1))
                    break
        except Exception:
            pass

    # working hours — confirmed selector
    working_hours = ""
    for sel in [
        "[class*='business-working-status-view']",
        "[class*='orgpage-header-view__schedule']",
        "[itemprop='openingHours']",
        "[class*='schedule']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                working_hours = (await el.inner_text(timeout=2000)).strip()
                if working_hours:
                    break
        except Exception:
            pass

    # website
    website_url: Optional[str] = None
    for sel in [
        "a[class*='business-urls-view__link']",
        "a[class*='business-contacts-view__link'][href^='http']",
        "a[href^='http']:not([href*='yandex']):not([href*='whatsapp']):not([href*='t.me'])",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                website_url = await el.get_attribute("href", timeout=2000)
                if website_url and "yandex" not in website_url:
                    break
                website_url = None
        except Exception:
            pass
    has_website = bool(website_url)

    # coordinates — extracted from JSON-LD (most reliable on Yandex Maps)
    lat: Optional[float] = None
    lon: Optional[float] = None
    try:
        coords = await page.evaluate(r"""() => {
            // 1. JSON-LD structured data (LocalBusiness schema)
            for (const el of document.querySelectorAll('script[type="application/ld+json"]')) {
                try {
                    const d = JSON.parse(el.textContent);
                    const geo = d.geo || (d['@graph'] && d['@graph'].find(n => n.geo) || {}).geo;
                    if (geo && geo.latitude && geo.longitude)
                        return {lat: String(geo.latitude), lon: String(geo.longitude)};
                } catch(e) {}
            }
            // 2. Yandex Maps embeds coords in window.__data or window.Ya
            try {
                const src = document.documentElement.innerHTML;
                const m = src.match(/"coordinates"\s*:\s*\[(-?\d+\.\d+),\s*(-?\d+\.\d+)\]/);
                if (m) return {lat: m[2], lon: m[1]};  // Yandex: [lon, lat]
            } catch(e) {}
            // 3. data-lat attribute
            const el = document.querySelector('[data-lat]');
            if (el) return {lat: el.getAttribute('data-lat'), lon: el.getAttribute('data-lon')};
            // 4. og:url / canonical ?ll=lon,lat
            for (const sel of [
                'meta[property="og:url"]',
                'link[rel="canonical"]',
            ]) {
                const node = document.querySelector(sel);
                const src2 = (node && (node.content || node.href)) || '';
                const m2 = src2.match(/ll=([\d.]+),([\d.]+)/);
                if (m2) return {lat: m2[2], lon: m2[1]};
            }
            return null;
        }""")
        if coords:
            lat = float(coords["lat"])
            lon = float(coords["lon"])
    except Exception:
        pass

    whatsapp, telegram = await _extract_messengers(page)
    has_booking, booking_url = await _detect_booking(page)
    reviews = await _parse_reviews(page, url, card_id, max_reviews)

    card = BusinessCard(
        card_id=card_id,
        name=name,
        address=address,
        city=city,
        category=category,
        phones=phones,
        rating=rating,
        review_count=review_count,
        working_hours=working_hours,
        has_website=has_website,
        website_url=website_url,
        card_url=clean,
        lat=lat,
        lon=lon,
        source="yandex",
        whatsapp=whatsapp,
        telegram=telegram,
        has_booking=has_booking,
        booking_url=booking_url,
    )
    return card, reviews


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------

async def search_cards(
    page: Page,
    city: str,
    category: str,
    min_cards: int,
    delay_min: float,
    delay_max: float,
) -> list[str]:
    url = _search_url(city, category)
    logger.info(f"  Поиск (Яндекс): {url}")

    async def _go():
        await page.goto(url, wait_until="load", timeout=30000)
        # Yandex Maps SPA never reaches networkidle — wait for the sidebar instead
        try:
            await page.wait_for_selector(
                "a[href*='/maps/org/'], [class*='search-result'], [class*='serp-item']",
                timeout=12000,
            )
        except Exception:
            # still try — page may have content even if selector not matched
            await asyncio.sleep(3)

    try:
        await retry_async(_go, label=f"search:{city}/{category}")
    except Exception as e:
        logger.error(f"Не удалось открыть поиск {city}/{category}: {e}")
        return []

    content = await page.content()

    try:
        await page.screenshot(path="debug_yandex_search.png")
        with open("debug_yandex_search.html", "w", encoding="utf-8") as f:
            f.write(content)
        logger.info("  DEBUG: сохранены debug_yandex_search.{png,html}")
    except Exception:
        pass

    if _is_yandex_captcha(content):
        raise CaptchaError("Капча Яндекса на странице поиска")

    card_urls: list[str] = []
    seen: set[str] = set()
    stale = 0
    max_stale = 12
    max_scrolls = 100

    for scroll_n in range(max_scrolls):
        new = await _collect_card_urls(page, seen)
        if new:
            card_urls.extend(new)
            stale = 0
        else:
            stale += 1

        logger.info(
            f"  Карточек: {len(card_urls)}/{min_cards} "
            f"(прокрутка {scroll_n + 1}, stale={stale})"
        )

        if len(card_urls) >= min_cards:
            break
        if stale >= max_stale:
            logger.info("  Стоп: нет новых карточек.")
            break

        await _scroll_panel(page)
        await async_random_delay(delay_min, delay_max)

        # pagination — Yandex sometimes shows page buttons
        try:
            next_btn = page.locator(
                "a[class*='pager__page']:last-of-type, "
                "button:has-text('Следующая'), "
                "a[class*='next']"
            ).first
            if await next_btn.count() > 0:
                await next_btn.click(timeout=3000)
                await asyncio.sleep(3)
                stale = 0
        except Exception:
            pass

    return card_urls[:min_cards]


async def _collect_card_urls(page: Page, seen: set[str]) -> list[str]:
    # Determine base domain after redirect (yandex.ru → yandex.com)
    base = re.match(r"(https://yandex\.[a-z]+)", page.url)
    base_url = base.group(1) if base else "https://yandex.com"

    new: list[str] = []
    selectors = [
        "a[href*='/maps/org/']",
        "[class*='serp-item'] a[href]",
        "[class*='BusinessCard'] a[href]",
        "[class*='search-result'] a[href]",
        "[class*='toponym-card'] a[href]",
    ]
    for sel in selectors:
        try:
            els = await page.locator(sel).all()
            for el in els:
                try:
                    href = (await el.get_attribute("href", timeout=600)) or ""
                    if "/maps/org/" not in href:
                        continue
                    full = href if href.startswith("http") else base_url + href
                    # Normalise to base org URL — strip /reviews/, /gallery/ etc.
                    m = re.match(r"(https://yandex\.[a-z]+/maps/org/[^/]+/\d+)", full)
                    if not m:
                        continue
                    clean = m.group(1)
                    if clean not in seen:
                        seen.add(clean)
                        new.append(clean)
                except Exception:
                    pass
        except Exception:
            pass
    return new


async def _scroll_panel(page: Page):
    try:
        await page.evaluate("""() => {
            const el = document.querySelector('.scroll__container');
            if (el) { el.scrollTop += 1500; return; }
            window.scrollBy(0, 1500);
        }""")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------

class CaptchaError(Exception):
    pass


# ---------------------------------------------------------------------------
# main scraper class
# ---------------------------------------------------------------------------

class ScraperYandex:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.headless = cfg.get("browser", {}).get("headless", True)
        self.slow_mo = cfg.get("browser", {}).get("slow_mo_ms", 0)
        self.delay_min = cfg.get("delays", {}).get("between_cards_min_sec", 2)
        self.delay_max = cfg.get("delays", {}).get("between_cards_max_sec", 5)
        self.task_delay_min = cfg.get("delays", {}).get("between_tasks_min_sec", 15)
        self.task_delay_max = cfg.get("delays", {}).get("between_tasks_max_sec", 30)
        self.max_reviews = cfg.get("reviews_per_card", 15)
        self.retry_attempts = cfg.get("retry", {}).get("max_attempts", 3)
        self.backoff = cfg.get("retry", {}).get("backoff_factor", 2)
        self.rating_min = cfg.get("rating_filter", {}).get("min", 0.0)
        self.rating_max = cfg.get("rating_filter", {}).get("max", 5.0)
        self.pain_keywords = cfg.get("pain_point_keywords", [])
        self.filter_no_booking = cfg.get("filters", {}).get("exclude_has_booking", True)
        self.filter_require_messenger = cfg.get("filters", {}).get("require_messenger", True)

    async def run(self, tasks: list[dict], saved_urls: set[str], on_card, on_reviews):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=self.headless,
                slow_mo=self.slow_mo,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
            )
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                locale="ru-RU",
                timezone_id="Europe/Moscow",
                viewport={"width": 1440, "height": 900},
                java_script_enabled=True,
            )
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )

            page = await context.new_page()

            for idx, task in enumerate(tasks):
                city = task["city"]
                category = task["category"]
                min_cards = task.get("min_cards", 20)

                logger.info(f"\n[{idx+1}/{len(tasks)}] Яндекс: {city} / {category}  (мин. {min_cards})")

                try:
                    urls = await search_cards(
                        page, city, category, min_cards,
                        self.delay_min, self.delay_max,
                    )
                except CaptchaError:
                    logger.warning("[CAPTCHA] Яндекс заблокировал поиск. Прогресс сохранён.")
                    break

                logger.info(f"  Найдено URL карточек: {len(urls)}")

                collected = 0
                skipped_rating = 0
                skipped_booking = 0
                skipped_no_messenger = 0
                skipped_dup = 0

                for url in urls:
                    clean = _clean_url(url)

                    if clean in saved_urls:
                        skipped_dup += 1
                        continue

                    card, reviews = await self._safe_parse(page, url, city, category)
                    if card is None:
                        continue

                    if card.rating is not None:
                        if not (self.rating_min <= card.rating <= self.rating_max):
                            skipped_rating += 1
                            logger.debug(f"  [рейтинг {card.rating}] пропуск: {card.name}")
                            continue

                    if self.filter_no_booking and card.has_booking:
                        skipped_booking += 1
                        logger.info(f"  [онлайн-запись есть] пропуск: {card.name}")
                        continue

                    if self.filter_require_messenger and not card.has_messenger:
                        skipped_no_messenger += 1
                        logger.info(f"  [нет мессенджера] пропуск: {card.name}")
                        continue

                    if self.pain_keywords and reviews:
                        found, quote = find_pain_points(
                            [r.text for r in reviews], self.pain_keywords
                        )
                        card.pain_point = found
                        card.pain_point_quote = quote

                    try:
                        card.review_summary, card.first_message = analyse(card, reviews)
                    except Exception as e:
                        logger.warning(f"  [AI] analyse() failed для {card.name}: {e}")

                    on_card(card)
                    on_reviews(reviews)
                    saved_urls.add(clean)
                    collected += 1

                    logger.info(
                        f"  ✓ [{collected}] {card.name} | "
                        f"рейт={card.rating} | "
                        f"WA={'✓' if card.whatsapp else '—'} "
                        f"TG={'✓' if card.telegram else '—'} | "
                        f"booking={card.has_booking} | "
                        f"pain={card.pain_point}"
                    )

                    await async_random_delay(self.delay_min, self.delay_max)

                logger.info(
                    f"\n  Задача {city}/{category} завершена. "
                    f"Сохранено: {collected}. "
                    f"Пропущено: дубли={skipped_dup}, "
                    f"рейтинг={skipped_rating}, "
                    f"запись={skipped_booking}, "
                    f"нет_мессенджера={skipped_no_messenger}."
                )

                if idx < len(tasks) - 1:
                    wait = random.uniform(self.task_delay_min, self.task_delay_max)
                    logger.info(f"  Пауза {wait:.0f}с перед следующей задачей...")
                    await asyncio.sleep(wait)

            await browser.close()

    async def _safe_parse(
        self, page: Page, url: str, city: str, category: str
    ) -> tuple[Optional[BusinessCard], list[Review]]:
        try:
            return await parse_card(page, url, city, category, self.max_reviews)
        except CaptchaError:
            logger.warning("\n⚠️  КАПЧА Яндекса на карточке! Пауза 90с...\n")
            await asyncio.sleep(90)
            try:
                return await parse_card(page, url, city, category, self.max_reviews)
            except CaptchaError:
                logger.error("⚠️  Капча повторяется. Пропуск карточки.")
                return None, []
        except Exception as e:
            logger.error(f"  Ошибка при парсинге {url}: {e}")
            return None, []
