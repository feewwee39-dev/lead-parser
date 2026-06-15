"""
2GIS Playwright scraper.

Flow per task:
  1. search_cards()  — open search page, scroll result panel, collect card URLs
  2. parse_card()    — open each card URL, collect all fields + reviews

Key additions over v1:
  - WhatsApp / Telegram contact extraction (links + text in "social" section)
  - Online-booking detection (booking platform domains + button text)
  - Improved reviews: navigate to /reviews sub-route, scroll to collect N reviews,
    extract per-review star rating reliably
  - Filters: skip cards with booking; skip cards without any messenger contact
"""

import asyncio
import hashlib
import logging
import random
import re
from typing import Optional
from urllib.parse import urlparse, urljoin

from playwright.async_api import Page, BrowserContext, async_playwright, TimeoutError as PWTimeout

from models import (
    BusinessCard, Phone, Review,
    BOOKING_DOMAINS, BOOKING_TEXT_PATTERNS,
    _normalize_wa, _normalize_tg,
)
from utils import async_random_delay, is_captcha_page, retry_async, find_pain_points
from analyzer import analyse

logger = logging.getLogger(__name__)

BASE_URL = "https://2gis.ru"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_id(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:16]


def _clean_url(url: str) -> str:
    """Strip query-string for deduplication."""
    return url.split("?")[0]


def _is_booking_url(href: str) -> bool:
    """True when href points to a known booking platform."""
    if not href:
        return False
    href_lower = href.lower()
    return any(domain in href_lower for domain in BOOKING_DOMAINS)


def _is_booking_text(text: str) -> bool:
    """True when visible link/button text matches a booking pattern."""
    if not text:
        return False
    text_lower = text.lower().strip()
    return any(pat in text_lower for pat in BOOKING_TEXT_PATTERNS)


# ---------------------------------------------------------------------------
# messenger & booking extraction
# ---------------------------------------------------------------------------

async def _extract_messengers(page: Page) -> tuple[Optional[str], Optional[str]]:
    """
    Return (whatsapp_url, telegram_url) or (None, None) for each.

    Strategy:
      1. Scan ALL <a href> for wa.me / t.me patterns.
      2. Scan text content for @username patterns next to "telegram"/"whatsapp" keywords.
      3. Look inside the "Социальные сети" / "Ссылки" accordion section that
         2GIS sometimes hides behind a "Показать все" button — click it first.
    """
    whatsapp: Optional[str] = None
    telegram: Optional[str] = None

    # --- expand hidden "social/links" sections ---
    try:
        expand_btns = page.locator(
            "button:has-text('Показать'), button:has-text('Ещё'), "
            "button[class*='_more_'], a[class*='_more_']"
        )
        btn_count = await expand_btns.count()
        for i in range(min(btn_count, 5)):
            try:
                await expand_btns.nth(i).click(timeout=2000)
                await page.wait_for_timeout(600)
            except Exception:
                pass
    except Exception:
        pass

    # --- scan all <a href> ---
    try:
        all_links = await page.locator("a[href]").all()
        for el in all_links:
            try:
                href = (await el.get_attribute("href", timeout=1000)) or ""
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
        logger.debug(f"_extract_messengers link scan error: {e}")

    # --- fallback: search page text for t.me/@handle and wa.me/number ---
    if not whatsapp or not telegram:
        try:
            body_text = await page.locator("body").inner_text(timeout=5000)

            if not whatsapp:
                # patterns like wa.me/79001234567 or whatsapp.com/send?phone=...
                m = re.search(
                    r"(?:wa\.me|api\.whatsapp\.com/send\?phone=|whatsapp\.com/send\?phone=)"
                    r"[/=]?(\+?[\d]{10,15})",
                    body_text,
                )
                if m:
                    digits = re.sub(r"\D", "", m.group(1))
                    whatsapp = f"https://wa.me/{digits}"

            if not telegram:
                # patterns like t.me/username or @username near "telegram"
                m = re.search(r"t\.me/([A-Za-z0-9_]{4,})", body_text)
                if m:
                    telegram = f"https://t.me/{m.group(1)}"
                else:
                    # @handle preceded by "telegram" within 120 chars
                    m = re.search(
                        r"telegram[^@]{0,80}@([A-Za-z0-9_]{4,})",
                        body_text,
                        re.IGNORECASE,
                    )
                    if m:
                        telegram = f"https://t.me/{m.group(1)}"
        except Exception as e:
            logger.debug(f"_extract_messengers text scan error: {e}")

    return whatsapp, telegram


async def _detect_booking(page: Page) -> tuple[bool, Optional[str]]:
    """
    Return (has_booking, booking_url_or_None).

    Checks:
      1. Any <a href> pointing to a known booking platform domain.
      2. Any <a> or <button> whose visible text matches booking text patterns.
      3. Presence of an <iframe> or <script> from booking platforms.
    """
    # --- scan <a href> ---
    try:
        all_links = await page.locator("a[href]").all()
        for el in all_links:
            try:
                href = (await el.get_attribute("href", timeout=1000)) or ""
            except Exception:
                continue
            if _is_booking_url(href):
                return True, href
            # check visible text even if href isn't booking domain
            try:
                text = await el.inner_text(timeout=1000)
                if _is_booking_text(text):
                    return True, href or None
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"_detect_booking link scan error: {e}")

    # --- scan buttons ---
    try:
        buttons = await page.locator("button").all()
        for el in buttons:
            try:
                text = await el.inner_text(timeout=1000)
                if _is_booking_text(text):
                    return True, None
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"_detect_booking button scan error: {e}")

    # --- scan iframes / scripts for booking platform sources ---
    try:
        frames_and_scripts = await page.evaluate("""() => {
            const srcs = [];
            document.querySelectorAll('iframe[src], script[src]').forEach(el => {
                srcs.push(el.src || el.getAttribute('src'));
            });
            return srcs;
        }""")
        for src in (frames_and_scripts or []):
            if src and _is_booking_url(src):
                return True, src
    except Exception as e:
        logger.debug(f"_detect_booking iframe/script scan error: {e}")

    return False, None


# ---------------------------------------------------------------------------
# reviews
# ---------------------------------------------------------------------------

async def _parse_reviews(page: Page, card_url: str, card_id: str,
                         max_reviews: int) -> list[Review]:
    """
    Navigate to the /reviews sub-route of the card, scroll until we have
    max_reviews items or no more load, return Review list.

    Falls back to parsing reviews from the current page DOM if navigation
    to /reviews sub-route fails.
    """
    reviews: list[Review] = []

    # Build the /reviews URL: 2GIS card URLs end with /firm/NNNNN[/...] →
    # append /reviews (or replace trailing slash + anchor)
    reviews_url = _make_reviews_url(card_url)

    navigated_to_reviews = False
    if reviews_url and reviews_url != card_url:
        try:
            await page.goto(reviews_url, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_load_state("networkidle", timeout=10000)
            navigated_to_reviews = True
        except Exception as e:
            logger.debug(f"Не удалось перейти на /reviews ({reviews_url}): {e}")

    if not navigated_to_reviews:
        # Try clicking the reviews tab on the card page
        try:
            tab = page.locator(
                "a[href*='reviews'], "
                "button:has-text('Отзывы'), "
                "a:has-text('Отзывы')"
            ).first
            if await tab.count() > 0:
                await tab.click(timeout=3000)
                await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass

    # scroll-and-collect loop
    collected_ids: set[str] = set()
    stale_scrolls = 0
    max_stale = 6

    while len(reviews) < max_reviews and stale_scrolls < max_stale:
        new_found = await _collect_review_items(page, card_id, collected_ids, max_reviews)
        reviews.extend(new_found)

        if not new_found:
            stale_scrolls += 1
        else:
            stale_scrolls = 0

        if len(reviews) >= max_reviews:
            break

        # scroll down to load more
        try:
            # Try scrolling the reviews container first
            scrolled = await page.evaluate("""() => {
                const containers = [
                    document.querySelector('[class*="ReviewsList"]'),
                    document.querySelector('[class*="_reviews_"]'),
                    document.querySelector('[class*="reviews"]'),
                    document.querySelector('[class*="_panel_"]'),
                    document.querySelector('[class*="Panel"]'),
                    document.documentElement,
                ];
                for (const c of containers) {
                    if (c && c.scrollHeight > c.clientHeight) {
                        const before = c.scrollTop;
                        c.scrollTop += 1200;
                        if (c.scrollTop !== before) return true;
                    }
                }
                window.scrollBy(0, 1200);
                return false;
            }""")
        except Exception:
            pass

        await async_random_delay(1.0, 2.0)

        # Click "load more" button if present
        try:
            more = page.locator(
                "button:has-text('Показать ещё'), "
                "button:has-text('Загрузить ещё'), "
                "button:has-text('Ещё отзывы')"
            ).first
            if await more.count() > 0:
                await more.click(timeout=3000)
                await async_random_delay(1.0, 2.0)
                stale_scrolls = 0  # reset — new content incoming
        except Exception:
            pass

    return reviews[:max_reviews]


def _make_reviews_url(card_url: str) -> Optional[str]:
    """
    Construct the /reviews URL from a card URL.
    2GIS card URL patterns:
      https://2gis.ru/city/firm/123456789
      https://2gis.ru/city/firm/123456789/tab/reviews
    """
    clean = _clean_url(card_url)
    if "/tab/reviews" in clean:
        return clean
    if "/firm/" in clean:
        # strip any trailing sub-path after firm id
        m = re.match(r"(https://2gis\.ru/[^/]+/firm/\d+)", clean)
        if m:
            return m.group(1) + "/tab/reviews"
    return None


async def _collect_review_items(
    page: Page, card_id: str,
    collected_ids: set[str], max_reviews: int
) -> list[Review]:
    """Extract visible review items not yet in collected_ids."""
    new_reviews: list[Review] = []

    # Multiple selector strategies for review containers
    selectors = [
        "[class*='ReviewItem']",
        "[class*='_review_']",
        "[class*='review-item']",
        "div[data-name*='ReviewItem']",
        "div[data-testid*='review']",
        # fallback: any div that contains a rating + long text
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
    for i in range(count):
        if len(collected_ids) + len(new_reviews) >= max_reviews:
            break

        item = items.nth(i)

        # Build a dedup key from position + partial text
        try:
            item_html = await item.inner_html(timeout=2000)
            item_key = hashlib.md5(item_html[:200].encode()).hexdigest()
            if item_key in collected_ids:
                continue
        except Exception:
            item_key = str(i)
            if item_key in collected_ids:
                continue

        # author
        author = ""
        for sel in ["[class*='author']", "[class*='_name_']", "[class*='userName']"]:
            try:
                el = item.locator(sel).first
                if await el.count() > 0:
                    author = (await el.inner_text(timeout=1500)).strip()
                    break
            except Exception:
                pass

        # date
        date = ""
        for sel in ["time", "[class*='date']", "[class*='Date']", "[class*='_date_']"]:
            try:
                el = item.locator(sel).first
                if await el.count() > 0:
                    date = (
                        await el.get_attribute("datetime", timeout=1000)
                        or await el.inner_text(timeout=1000)
                    )
                    date = (date or "").strip()
                    break
            except Exception:
                pass

        # text
        text = ""
        for sel in [
            "[class*='_text_']",
            "[class*='reviewText']",
            "[class*='comment']",
            "p",
        ]:
            try:
                el = item.locator(sel).first
                if await el.count() > 0:
                    text = (await el.inner_text(timeout=2000)).strip()
                    if len(text) > 10:
                        break
            except Exception:
                pass

        # rating — try multiple approaches
        r_val: Optional[float] = None
        r_val = await _extract_review_rating(item)

        if text:
            collected_ids.add(item_key)
            new_reviews.append(Review(
                card_id=card_id,
                author=author,
                date=date,
                rating=r_val,
                text=text,
            ))

    return new_reviews


async def _extract_review_rating(item) -> Optional[float]:
    """
    Try several strategies to extract the numeric star rating from a review item.
    Returns float 1–5 or None.
    """
    # Strategy 1: aria-label on a stars container, e.g. "Оценка: 4 из 5"
    for sel in [
        "[class*='star']",
        "[class*='Star']",
        "[class*='rating']",
        "[class*='Rating']",
    ]:
        try:
            el = item.locator(sel).first
            if await el.count() == 0:
                continue
            aria = (await el.get_attribute("aria-label", timeout=1000)) or ""
            m = re.search(r"(\d)[^/]*(?:из|/)\s*5", aria)
            if m:
                return float(m.group(1))
            # simple digit in aria-label
            m = re.search(r"([\d.]+)", aria)
            if m:
                val = float(m.group(1))
                if 1 <= val <= 5:
                    return val
        except Exception:
            pass

    # Strategy 2: count filled star elements (SVG use / span with filled class)
    try:
        filled = await item.evaluate("""el => {
            // Count elements that look like filled stars
            const candidates = [
                ...el.querySelectorAll('[class*="filled"]'),
                ...el.querySelectorAll('[class*="active"]'),
                ...el.querySelectorAll('[class*="_on_"]'),
                ...el.querySelectorAll('svg use[href*="star-filled"]'),
                ...el.querySelectorAll('svg use[xlink\\:href*="star-filled"]'),
            ];
            // deduplicate by closest star container
            const stars = el.querySelectorAll('[class*="star"], [class*="Star"]');
            return stars.length > 0 ? Math.min(stars.length, 5) : candidates.length;
        }""")
        if isinstance(filled, int) and 1 <= filled <= 5:
            return float(filled)
    except Exception:
        pass

    # Strategy 3: data attribute
    for attr in ["data-rating", "data-score", "data-value"]:
        try:
            el = item.locator(f"[{attr}]").first
            if await el.count() > 0:
                val_str = await el.get_attribute(attr, timeout=1000)
                if val_str:
                    val = float(val_str.replace(",", "."))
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
) -> tuple[Optional["BusinessCard"], list[Review]]:
    """
    Open a 2GIS card URL and scrape all required fields.
    Returns (BusinessCard, reviews) or (None, []) on failure.
    """
    card_id = _make_id(url)
    clean = _clean_url(url)

    async def _go():
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_load_state("networkidle", timeout=15000)

    try:
        await retry_async(_go, label=url)
    except Exception as e:
        logger.error(f"Не удалось открыть карточку {url}: {e}")
        return None, []

    content = await page.content()
    if is_captcha_page(content):
        raise CaptchaError("Обнаружена капча на странице карточки")

    # ------------------------------------------------------------------ name
    name = ""
    for sel in [
        "h1[itemprop='name']",
        "h1[class*='_name_']",
        "h1[class*='title']",
        "h1",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                name = (await el.inner_text(timeout=5000)).strip()
                if name:
                    break
        except Exception:
            pass

    # --------------------------------------------------------------- address
    address = ""
    for sel in [
        "[itemprop='streetAddress']",
        "address",
        "[class*='_address_']",
        "[class*='address']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                address = (await el.inner_text(timeout=5000)).strip()
                if address:
                    break
        except Exception:
            pass

    # ---------------------------------------------------------------- phones
    phones: list[Phone] = []
    try:
        phone_els = page.locator("a[href^='tel:']")
        for i in range(await phone_els.count()):
            try:
                raw = (await phone_els.nth(i).inner_text(timeout=2000)).strip()
                if raw and raw not in [p.raw for p in phones]:
                    phones.append(Phone(raw=raw))
            except Exception:
                pass
    except Exception:
        pass

    # also try span elements with phone-like text as fallback
    if not phones:
        try:
            spans = page.locator("[class*='_phoneNumber_'], [class*='phone']")
            for i in range(await spans.count()):
                try:
                    raw = (await spans.nth(i).inner_text(timeout=1500)).strip()
                    if re.search(r"\d{5,}", raw) and raw not in [p.raw for p in phones]:
                        phones.append(Phone(raw=raw))
                except Exception:
                    pass
        except Exception:
            pass

    # ------------------------------------------------------- rating + count
    rating: Optional[float] = None
    review_count: Optional[int] = None

    for sel in [
        "[itemprop='ratingValue']",
        "[class*='_stars_'] [class*='_label_']",
        "[class*='_rating_'] [class*='_value_']",
        "[class*='ratingValue']",
        "[class*='Stars'] span",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                t = (await el.inner_text(timeout=3000)).strip()
                m = re.search(r"([\d,.]+)", t)
                if m:
                    rating = float(m.group(1).replace(",", "."))
                    if rating > 5:
                        rating = None  # probably review count, not rating
                    else:
                        break
        except Exception:
            pass

    for sel in [
        "[itemprop='reviewCount']",
        "[class*='_reviewCount_']",
        "[class*='reviewsCount']",
        "a[href*='reviews'] span",
        "a[href*='reviews']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                t = (await el.inner_text(timeout=3000)).strip()
                m = re.search(r"(\d+)", t)
                if m:
                    review_count = int(m.group(1))
                    break
        except Exception:
            pass

    # --------------------------------------------------------- working hours
    working_hours = ""
    for sel in [
        "[itemprop='openingHours']",
        "[class*='_schedule_']",
        "[class*='workingHours']",
        "[class*='schedule']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                working_hours = (await el.inner_text(timeout=3000)).strip()
                if working_hours:
                    break
        except Exception:
            pass

    # ---------------------------------------------------------------- website
    website_url: Optional[str] = None
    for sel in [
        "a[class*='_site_']",
        "a[data-name='Link'][href^='http']:not([href*='2gis'])",
        "a[href^='http']:not([href*='2gis']):not([href*='whatsapp']):not([href*='t.me'])",
    ]:
        try:
            el = page.locator(sel).first
            if await el.count() > 0:
                website_url = await el.get_attribute("href", timeout=2000)
                if website_url:
                    break
        except Exception:
            pass
    has_website = bool(website_url)

    # ------------------------------------------------------------- coordinates
    lat: Optional[float] = None
    lon: Optional[float] = None
    try:
        coords = await page.evaluate("""() => {
            const el = document.querySelector('[data-lat]');
            if (el) return {lat: el.getAttribute('data-lat'), lon: el.getAttribute('data-lon')};
            const meta = document.querySelector('meta[name="geo.position"]');
            if (meta) {
                const parts = (meta.content || '').split(';');
                if (parts.length >= 2) return {lat: parts[0].trim(), lon: parts[1].trim()};
            }
            return null;
        }""")
        if coords:
            lat = float(coords["lat"])
            lon = float(coords["lon"])
    except Exception:
        pass

    # ---------------------------------------------------------- messengers
    whatsapp, telegram = await _extract_messengers(page)

    # -------------------------------------------------------- online booking
    has_booking, booking_url = await _detect_booking(page)

    # ---------------------------------------------------------------- reviews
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
        source="2gis",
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
    """
    Open 2GIS search, scroll result panel, return list of card URLs (up to min_cards).

    2GIS city slug rules:
      - lowercase
      - spaces → underscores
      - special characters transliterated (only the most common cities handled;
        the rest pass through as-is and usually still work)
    """
    city_slug = _city_to_slug(city)
    query_enc = category.replace(" ", "%20")
    url = f"{BASE_URL}/{city_slug}/search/{query_enc}"

    logger.info(f"  Поиск: {url}")

    async def _go():
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_load_state("networkidle", timeout=15000)

    try:
        await retry_async(_go, label=f"search:{city}/{category}")
    except Exception as e:
        logger.error(f"Не удалось открыть поиск {city}/{category}: {e}")
        return []

    content = await page.content()

    # save debug snapshot on first call
    try:
        await page.screenshot(path="debug_search_page.png")
        with open("debug_search_page.html", "w", encoding="utf-8") as f:
            f.write(content)
        logger.info("  DEBUG: сохранены debug_search_page.{png,html}")
    except Exception:
        pass

    if is_captcha_page(content):
        raise CaptchaError("Капча на странице поиска")

    card_urls: list[str] = []
    seen: set[str] = set()
    stale_scrolls = 0
    max_stale = 10   # stop if 10 scrolls yield no new cards
    max_total_scrolls = 80

    for scroll_n in range(max_total_scrolls):
        new = await _collect_card_urls(page, seen)
        if new:
            card_urls.extend(new)
            stale_scrolls = 0
        else:
            stale_scrolls += 1

        logger.info(
            f"  Карточек: {len(card_urls)}/{min_cards} "
            f"(прокрутка {scroll_n + 1}, stale={stale_scrolls})"
        )

        if len(card_urls) >= min_cards:
            break
        if stale_scrolls >= max_stale:
            logger.info("  Стоп: нет новых карточек после нескольких прокруток.")
            break

        # scroll the result panel
        await _scroll_panel(page)
        await async_random_delay(delay_min, delay_max)

        # click "show more" if visible
        try:
            more = page.locator(
                "button:has-text('Показать ещё'), "
                "button:has-text('Загрузить ещё'), "
                "button:has-text('Ещё')"
            ).first
            if await more.count() > 0:
                await more.click(timeout=2000)
                await async_random_delay(1.0, 2.0)
                stale_scrolls = 0
        except Exception:
            pass

    return card_urls[:min_cards]


async def _collect_card_urls(page: Page, seen: set[str]) -> list[str]:
    """Collect new firm card URLs from the current DOM."""
    new: list[str] = []
    selectors = [
        "a[href*='/firm/']",
        "[data-testid*='card'] a[href]",
        "[data-name*='Card'] a[href]",
        ".list__item a[href]",
        "[class*='_item_'] a[href*='/firm/']",
    ]
    for sel in selectors:
        try:
            els = await page.locator(sel).all()
            for el in els:
                try:
                    href = (await el.get_attribute("href", timeout=800)) or ""
                    if "/firm/" not in href:
                        continue
                    full = href if href.startswith("http") else BASE_URL + href
                    clean = _clean_url(full)
                    if clean not in seen:
                        seen.add(clean)
                        new.append(full)
                except Exception:
                    pass
        except Exception:
            pass
    return new


async def _scroll_panel(page: Page):
    """Scroll the search result panel or fall back to window scroll."""
    try:
        await page.evaluate("""() => {
            const selectors = [
                '[class*="_panel_"]',
                '[class*="SearchPanel"]',
                '[class*="ResultList"]',
                '[class*="result"]',
                '[class*="list"]',
            ];
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (el && el.scrollHeight > el.clientHeight) {
                    el.scrollTop += 1200;
                    return;
                }
            }
            window.scrollBy(0, 1200);
        }""")
    except Exception:
        pass


def _city_to_slug(city: str) -> str:
    """
    Convert Russian city name to 2GIS URL slug.
    2GIS uses lowercase Russian words with underscores.
    No transliteration needed — 2GIS accepts Cyrillic slugs.
    """
    return city.lower().replace(" ", "_")


# ---------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------

class CaptchaError(Exception):
    pass


# ---------------------------------------------------------------------------
# main scraper class
# ---------------------------------------------------------------------------

class Scraper2GIS:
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
        # filter flags — configurable but default ON per requirements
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
                # make navigator.webdriver undefined
                java_script_enabled=True,
            )
            # Hide webdriver flag
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )

            page = await context.new_page()

            for idx, task in enumerate(tasks):
                city = task["city"]
                category = task["category"]
                min_cards = task.get("min_cards", 20)

                logger.info(f"\n[{idx+1}/{len(tasks)}] {city} / {category}  (мин. {min_cards})")

                try:
                    urls = await search_cards(
                        page, city, category, min_cards,
                        self.delay_min, self.delay_max,
                    )
                except CaptchaError:
                    logger.warning("[CAPTCHA] Блокировка поиска. Прогресс сохранён.")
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

                    # parse with retry on captcha
                    card, reviews = await self._safe_parse(page, url, city, category)
                    if card is None:
                        continue

                    # --- rating filter ---
                    if card.rating is not None:
                        if not (self.rating_min <= card.rating <= self.rating_max):
                            skipped_rating += 1
                            logger.debug(
                                f"  [рейтинг {card.rating}] пропуск: {card.name}"
                            )
                            continue

                    # --- booking filter ---
                    if self.filter_no_booking and card.has_booking:
                        skipped_booking += 1
                        logger.info(
                            f"  [онлайн-запись есть] пропуск: {card.name} "
                            f"({card.booking_url})"
                        )
                        continue

                    # --- messenger filter ---
                    if self.filter_require_messenger and not card.has_messenger:
                        skipped_no_messenger += 1
                        logger.info(
                            f"  [нет мессенджера] пропуск: {card.name}"
                        )
                        continue

                    # --- pain-point keyword match ---
                    if self.pain_keywords and reviews:
                        found, quote = find_pain_points(
                            [r.text for r in reviews], self.pain_keywords
                        )
                        card.pain_point = found
                        card.pain_point_quote = quote

                    # --- Stage 2: AI review summary + first message ---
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
        """Parse a card, handle captcha with a single retry after 60s pause."""
        try:
            return await parse_card(page, url, city, category, self.max_reviews)
        except CaptchaError:
            logger.warning(
                "\n⚠️  КАПЧА на карточке! Пауза 60с...\n"
            )
            await asyncio.sleep(60)
            try:
                return await parse_card(page, url, city, category, self.max_reviews)
            except CaptchaError:
                logger.error("⚠️  Капча повторяется после паузы. Пропуск карточки.")
                return None, []
        except Exception as e:
            logger.error(f"  Ошибка при парсинге {url}: {e}")
            return None, []
