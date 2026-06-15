# -*- coding: utf-8 -*-
"""
Новый прогон: 20 лидов, новые города, улучшенный формат.
Запуск теста: python _run_leads_new.py --test   (1 лид)
Полный прогон: python _run_leads_new.py
"""
import asyncio, sys, os, random, textwrap, argparse
from pathlib import Path

sys.path.insert(0, ".")

# -- настройки ----------------------------------------------------------------

# Города: продолжаем с тех, что не исчерпаны + новые провинциальные
CITIES = [
    "Иваново", "Кострома", "Брянск", "Калуга", "Тверь", "Курск",
    "Липецк", "Орёл", "Тамбов", "Белгород", "Владимир", "Ярославль",
    "Псков", "Великий Новгород", "Чебоксары", "Саранск", "Сыктывкар",
]

CATEGORY  = "барбершоп"
RATING_MIN, RATING_MAX = 3.0, 4.6
NEG_THRESHOLD    = 3
NEG_THRESHOLD_EX = 4
MIN_NEG          = 5
MAX_NEG          = 10
MAX_REVIEWS      = 40    # больше отзывов — важно для расширенного набора
LM_HOST          = "http://localhost:1234"
LM_MODEL         = "local-model"

# компании уже найденные в предыдущем прогоне — пропускаем
KNOWN_NAMES = {
    "барбершоп", "5th avenue", "barber blade", "чио чио", "gallant",
    "штучка", "hillman",
}

PAIN_KEYWORDS = [
    "запис", "дозвон", "не берут", "трубку", "долго жд",
    "директ", "вотсап", "whatsapp", "телефон",
    "не могу", "не смогл", "сложно", "опоздал", "ждал",
    "забыл", "перенос", "не предупредил", "закрыт", "не открыт",
    "не позвонили", "не написали", "сбросил", "ждать", "очередь",
]

_BOOKING_SYSTEMS = {
    "yclients": "YClients",
    "dikidi": "Dikidi",
    "altegio": "Altegio",
    "easyweek": "EasyWeek",
    "universeapp": "Universe",
    "wahelp": "WaHelp",
    "sonline": "s-online",
    "bookform": "Bookform",
    "1c-bitrix": "Битрикс",
}


# -- вспомогательные ----------------------------------------------------------

def _pain_score(text: str) -> int:
    tl = text.lower()
    return sum(1 for kw in PAIN_KEYWORDS if kw in tl)


def has_pain(text: str) -> str | None:
    tl = text.lower()
    for kw in PAIN_KEYWORDS:
        if kw in tl:
            idx = tl.index(kw)
            return text[max(0, idx - 50): idx + 150].strip()
    return None


def _collect_neg_reviews(reviews) -> list:
    has_text = [rv for rv in reviews if rv.text.strip() and rv.rating is not None]
    strict = [rv for rv in has_text if rv.rating <= NEG_THRESHOLD]
    pool = strict if len(strict) >= MIN_NEG else [rv for rv in has_text if rv.rating <= NEG_THRESHOLD_EX]
    pool.sort(key=lambda rv: (rv.rating, -_pain_score(rv.text)))
    return pool[:MAX_NEG]


def _booking_found(card) -> list[str]:
    if not card.has_booking:
        return []
    url = (card.booking_url or "").lower()
    for fragment, name in _BOOKING_SYSTEMS.items():
        if fragment in url:
            return [name]
    return ["онлайн-запись"]


def _is_known(name: str) -> bool:
    return name.lower().strip() in KNOWN_NAMES


# -- вывод лида ---------------------------------------------------------------

def _format_lead(c: dict, n: int) -> str:
    wa = c["whatsapp"]
    tg = c["telegram"]
    bf = c.get("booking_found", [])
    booking_line = f"Запись  : {', '.join(bf)}" if bf else "Запись  : только звонки/мессенджеры"

    # метка мессенджера в заголовке
    if wa and tg:
        tag = "[WA+TG]"
    elif wa:
        tag = "[WA]"
    else:
        tag = "[TG]"

    contact_line = f"Тел     : {c['phones']}"
    if wa:
        contact_line += f"\nWA      : {wa}"
    if tg:
        contact_line += f"\nTG      : {tg}"

    lines = [
        f"\n{'─'*72}",
        f"ЛИД #{n}  {tag}  |  {c['name']}  |  {c['city']}  |  *{c['rating']}",
        f"Адрес   : {c['address']}",
        contact_line,
        f"Ссылка  : {c['card_url']}",
        booking_line,
        f"Отзывов негативных: {len(c['neg_reviews'])}  (с болью по записи: {c['pain_count']})",
        "",
        "НЕГАТИВНЫЕ ОТЗЫВЫ (рейтинг ▲, релевантность ▼):",
    ]

    for j, rv in enumerate(c["neg_reviews"], 1):
        pain_mark = " [БОЛЬ]" if rv["pain_score"] > 0 else ""
        lines.append(f"  {j}. *{rv['rating']}  {rv['author']}{pain_mark}")
        # полный текст без обрезки
        lines.append(textwrap.fill(
            rv["text"], width=68,
            initial_indent="     ", subsequent_indent="     ",
        ))

    lines += [
        "",
        f"ГЛАВНАЯ БОЛЬ: {c['main_pain_summary']}",
        "",
        "СКРИПТ ДИАЛОГА (WhatsApp / Telegram):",
        "." * 72,
        c["script"],
        "." * 72,
    ]
    return "\n".join(lines) + "\n"


def _write_lead(block: str, out_path: Path):
    with open(out_path, "a", encoding="utf-8") as f:
        f.write(block)
        f.flush()


# -- главный цикл -------------------------------------------------------------

async def main(need: int, out_path: Path):
    from playwright.async_api import async_playwright
    from scraper_yandex import search_cards, parse_card
    from dialog_gen import generate_dialog
    from card_cache import CardCache

    cache = CardCache()
    print(f"Кэш: {cache.size()} карточек")

    results = []

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("=" * 72 + "\n")
        f.write(f"ЛИДЫ -- {CATEGORY.upper()}  |  рейтинг {RATING_MIN}--{RATING_MAX}  |  нужно: {need}\n")
        f.write(f"Города: {', '.join(CITIES[:10])}{'...' if len(CITIES) > 10 else ''}\n")
        f.write("=" * 72 + "\n")
        f.write("(файл обновляется в реальном времени)\n")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        ctx = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="ru-RU", timezone_id="Europe/Moscow",
            viewport={"width": 1440, "height": 900},
        )
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
        )
        page = await ctx.new_page()

        for city in CITIES:
            if len(results) >= need:
                break
            print(f"\n=== {city} ===")
            urls = await search_cards(page, city, CATEGORY, 60, 0.5, 1)
            print(f"  URL: {len(urls)}")

            for url in urls:
                if len(results) >= need:
                    break
                await asyncio.sleep(random.uniform(0.8, 1.8))

                cached = cache.get(url)
                if cached:
                    card, reviews = cached
                    print(f"  [кэш] {card.name}")
                else:
                    card, reviews = await parse_card(
                        page, url, city, CATEGORY, max_reviews=MAX_REVIEWS
                    )
                    if card is None:
                        continue
                    cache.put(url, card, reviews)

                if card is None:
                    continue
                if _is_known(card.name):
                    print(f"  [знаем] {card.name}")
                    continue

                r = card.rating
                if r is None or not (RATING_MIN <= r <= RATING_MAX):
                    continue

                # только лиды с мессенджером (WA приоритет, TG допустим)
                if not card.whatsapp and not card.telegram:
                    print(f"  нет мессенджера  *{r}  {card.name}")
                    continue

                neg_reviews_obj = _collect_neg_reviews(reviews)
                if not neg_reviews_obj:
                    print(f"  нет негативных  *{r}  {card.name}")
                    continue

                pain_count = sum(1 for rv in neg_reviews_obj if _pain_score(rv.text) > 0)
                if pain_count == 0:
                    print(f"  нет боли  *{r}  {card.name}")
                    continue

                messenger_tag = "[WA+TG]" if (card.whatsapp and card.telegram) else ("[WA]" if card.whatsapp else "[TG]")
                print(f"  OK *{r}  {card.name}  {messenger_tag}  neg:{len(neg_reviews_obj)} боль:{pain_count}")

                top_pain_rv = next(rv for rv in neg_reviews_obj if _pain_score(rv.text) > 0)
                card.pain_point_match = True
                card.pain_point_evidence = has_pain(top_pain_rv.text) or ""

                # резюме главной боли своими словами (из топ-боли)
                pain_excerpt = card.pain_point_evidence
                main_pain_summary = (
                    f"Клиенты пишут о проблемах с записью/обслуживанием: «{pain_excerpt[:120]}»"
                    if pain_excerpt else
                    "Негативные отзывы об организации — уточнить паттерн боли."
                )

                neg_dicts = [
                    {
                        "rating": rv.rating,
                        "author": rv.author,
                        "text": rv.text,
                        "pain_score": _pain_score(rv.text),
                    }
                    for rv in neg_reviews_obj
                ]
                review_texts = [rv.text for rv in neg_reviews_obj]
                bf = _booking_found(card)

                print(f"    -> диалог...")
                try:
                    script = generate_dialog(
                        card,
                        reviews=review_texts,
                        booking_found=bf,
                        endpoint=LM_HOST,
                        model=LM_MODEL,
                    )
                except Exception as e:
                    script = f"(ошибка: {e})"

                lead = {
                    "city": city,
                    "name": card.name,
                    "rating": r,
                    "address": card.address,
                    "phones": card.phones_str,
                    "whatsapp": card.whatsapp or "",
                    "telegram": card.telegram or "",
                    "card_url": card.card_url,
                    "neg_reviews": neg_dicts,
                    "pain_count": pain_count,
                    "booking_found": bf,
                    "main_pain_summary": main_pain_summary,
                    "script": script,
                }
                results.append(lead)
                block = _format_lead(lead, len(results))
                _write_lead(block, out_path)
                print(f"    >> лид #{len(results)} -> {out_path}")

        await browser.close()

    with open(out_path, "a", encoding="utf-8") as f:
        f.write(f"\n{'='*72}\n")
        f.write(f"ИТОГО: {len(results)} лидов\n")
        f.write(f"{'='*72}\n")

    print(f"\nГотово! {len(results)} лидов -> {out_path}")
    for i, c in enumerate(results, 1):
        bf_str = f"  [{c['booking_found'][0]}]" if c["booking_found"] else ""
        print(f"  #{i} *{c['rating']}  {c['name']}  [{c['city']}]{bf_str}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", action="store_true", help="один тестовый лид")
    parser.add_argument("--need", type=int, default=20, help="сколько лидов (по умолч. 20)")
    args = parser.parse_args()

    need = 1 if args.test else args.need
    out_name = "output/test_lead.txt" if args.test else "output/leads_new_20.txt"
    out_path = Path(out_name)
    out_path.parent.mkdir(exist_ok=True)

    asyncio.run(main(need, out_path))
