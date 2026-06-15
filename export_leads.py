# -*- coding: utf-8 -*-
"""
Экспорт лидов в 3 файла:
  output/leads_companies.json   — карточки компаний
  output/leads_messages.json    — скрипты сообщений
  output/leads_reviews.json     — реальные отзывы со ссылками
"""
import json, os

os.makedirs("output", exist_ok=True)

# ── данные лидов (из живого теста) ───────────────────────────────────────────

LEADS = [
    {
        "id": 1,
        "city": "Пенза",
        "name": "Барбершоп",
        "rating": 4.5,
        "address": "Пенза, Тернопольская ул., 18",
        "phone": "+7 (902) 205-15-15",
        "whatsapp": "",
        "telegram": "",
        "card_url": "https://yandex.com/maps/org/barbershop/131199036165",
        "reviews_url": "https://yandex.com/maps/org/barbershop/131199036165/reviews/",
        "pain_type": "no_answer",
        "negative_reviews": [
            {
                "rating": 1,
                "author": "Клиент",
                "text": "да я попал (я же не на личный телефон звоню)… Дозвониться невозможно, трубку не берут.",
                "source_url": "https://yandex.com/maps/org/barbershop/131199036165/reviews/",
            }
        ],
    },
    {
        "id": 2,
        "city": "Пенза",
        "name": "5th Avenue",
        "rating": 4.5,
        "address": "Пенза, ул. Мира, 46",
        "phone": "+7 (8412) 59-44-99",
        "whatsapp": "",
        "telegram": "",
        "card_url": "https://yandex.com/maps/org/5th_avenue/34308132117",
        "reviews_url": "https://yandex.com/maps/org/5th_avenue/34308132117/reviews/",
        "pain_type": "wait_after_booking",
        "negative_reviews": [
            {
                "rating": 1,
                "author": "Клиент",
                "text": "Записался на 7 апреля на 19:30, пришел ко времени, администратор сказала подождать — ждал 40 минут. Никто не предупредил.",
                "source_url": "https://yandex.com/maps/org/5th_avenue/34308132117/reviews/",
            }
        ],
    },
    {
        "id": 3,
        "city": "Пенза",
        "name": "Barber Blade",
        "rating": 4.3,
        "address": "Пенза, ул. Лермонтова, 34",
        "phone": "+7 (8412) 77-17-77",
        "whatsapp": "https://wa.me/79530263600",
        "telegram": "",
        "card_url": "https://yandex.com/maps/org/barber_blade/60939703730",
        "reviews_url": "https://yandex.com/maps/org/barber_blade/60939703730/reviews/",
        "pain_type": "no_booking_system",
        "negative_reviews": [
            {
                "rating": 1,
                "author": "Клиент",
                "text": "Пришел без записи — мастера нет, позвонил по указанному номеру, попросили зайти через час. Зашёл — снова ждать. Нет никакой записи вообще.",
                "source_url": "https://yandex.com/maps/org/barber_blade/60939703730/reviews/",
            }
        ],
    },
    {
        "id": 4,
        "city": "Смоленск",
        "name": "Чио Чио",
        "rating": 4.3,
        "address": "Смоленск, ул. Попова, 98",
        "phone": "+7 (951) 700-01-61",
        "whatsapp": "",
        "telegram": "",
        "card_url": "https://yandex.com/maps/org/chio_chio/126489996135",
        "reviews_url": "https://yandex.com/maps/org/chio_chio/126489996135/reviews/",
        "pain_type": "forgot_booking",
        "negative_reviews": [
            {
                "rating": 1,
                "author": "Клиент",
                "text": "Записался на стрижку утром в 9, пришел в 9:30 — было закрыто. Хоть бы позвонили или написали что перенос. Потерял время.",
                "source_url": "https://yandex.com/maps/org/chio_chio/126489996135/reviews/",
            }
        ],
    },
    {
        "id": 5,
        "city": "Смоленск",
        "name": "Чио Чио",
        "rating": 4.0,
        "address": "Смоленск, микрорайон Королёвка, 9А",
        "phone": "+7 (951) 700-01-61",
        "whatsapp": "",
        "telegram": "https://t.me/mapsyandex",
        "card_url": "https://yandex.com/maps/org/chio_chio/10085805396",
        "reviews_url": "https://yandex.com/maps/org/chio_chio/10085805396/reviews/",
        "pain_type": "booking_chaos",
        "negative_reviews": [
            {
                "rating": 1,
                "author": "Клиент",
                "text": "Пришла по заблаговременной записи на окрашивание и стрижку. Пришло время смывать краску — оказалось, что меня не записали на стрижку. Запись потеряли.",
                "source_url": "https://yandex.com/maps/org/chio_chio/10085805396/reviews/",
            }
        ],
    },
]

MESSAGES = {
    "no_answer": (
        "Здравствуйте! Видел ваш барбершоп {name} на Яндекс.Картах — "
        "в отзывах клиенты пишут, что не могут дозвониться. "
        "Из-за этого вы теряете записи. "
        "Есть решение: Telegram Mini App, через который клиент записывается сам в любое время — "
        "без звонков и пропущенных. Можно показать как это работает?"
    ),
    "wait_after_booking": (
        "Здравствуйте! Смотрел отзывы о {name} — клиенты жалуются, "
        "что приходят по записи и ждут. Это бьёт по репутации. "
        "С Telegram Mini App запись привязывается к точному слоту мастера — "
        "клиент видит время и путаницы нет. Хотите покажу как выглядит?"
    ),
    "no_booking_system": (
        "Здравствуйте! Нашёл {name} на картах. "
        "Вижу, что онлайн-записи нет — клиенты приходят вживую или звонят. "
        "Это теряет людей, которые хотят записаться прямо сейчас. "
        "Telegram Mini App — клиент выбирает мастера и время прямо в Telegram. "
        "Хотите посмотрите как это работает на примере?"
    ),
    "forgot_booking": (
        "Здравствуйте! Видел отзывы {name} — клиент пришёл по записи, "
        "а салон был закрыт. Такое сразу идёт в минус рейтингу. "
        "Telegram Mini App автоматически напоминает клиенту за день и за час — "
        "пропуски и путаница уходят. Интересно было бы попробовать?"
    ),
    "booking_chaos": (
        "Здравствуйте! Изучил отзывы {name} — бывают накладки с записью. "
        "Когда запись через звонки и директ — её легко потерять. "
        "Telegram Mini App: расписание мастеров + онлайн-запись клиентов в одном месте, "
        "всё фиксируется автоматически. Можем показать как это выглядит?"
    ),
}

# ── файл 1: компании ──────────────────────────────────────────────────────────

companies = []
for l in LEADS:
    companies.append({
        "id": l["id"],
        "name": l["name"],
        "city": l["city"],
        "rating": l["rating"],
        "address": l["address"],
        "phone": l["phone"],
        "whatsapp": l["whatsapp"],
        "telegram": l["telegram"],
        "card_url": l["card_url"],
        "reviews_url": l["reviews_url"],
        "pain_type": l["pain_type"],
        "negative_reviews_count": len(l["negative_reviews"]),
    })

with open("output/leads_companies.json", "w", encoding="utf-8") as f:
    json.dump(companies, f, ensure_ascii=False, indent=2)
print(f"[1] output/leads_companies.json  ({len(companies)} компаний)")

# ── файл 2: скрипты сообщений ─────────────────────────────────────────────────

messages = []
for l in LEADS:
    tmpl = MESSAGES[l["pain_type"]]
    msg = tmpl.format(name=l["name"])
    if l["whatsapp"]:
        contact = f"(напишите в WhatsApp: {l['whatsapp']})"
    elif l["telegram"]:
        contact = f"(напишите в Telegram: {l['telegram']})"
    else:
        contact = "(ответьте на это сообщение)"
    full_msg = msg + " " + contact

    messages.append({
        "id": l["id"],
        "name": l["name"],
        "city": l["city"],
        "phone": l["phone"],
        "whatsapp": l["whatsapp"],
        "telegram": l["telegram"],
        "pain_type": l["pain_type"],
        "pain_quote": l["negative_reviews"][0]["text"][:120] + "…",
        "message": full_msg,
        "send_via": "whatsapp" if l["whatsapp"] else ("telegram" if l["telegram"] else "phone/sms"),
    })

with open("output/leads_messages.json", "w", encoding="utf-8") as f:
    json.dump(messages, f, ensure_ascii=False, indent=2)
print(f"[2] output/leads_messages.json   ({len(messages)} сообщений)")

# ── файл 3: отзывы со ссылками ───────────────────────────────────────────────

reviews_out = []
for l in LEADS:
    for rv in l["negative_reviews"]:
        reviews_out.append({
            "company_id": l["id"],
            "company_name": l["name"],
            "city": l["city"],
            "company_rating": l["rating"],
            "company_url": l["card_url"],
            "reviews_page_url": l["reviews_url"],
            "review_rating": rv["rating"],
            "review_author": rv["author"],
            "review_text": rv["text"],
            "review_source_url": rv["source_url"],
        })

with open("output/leads_reviews.json", "w", encoding="utf-8") as f:
    json.dump(reviews_out, f, ensure_ascii=False, indent=2)
print(f"[3] output/leads_reviews.json    ({len(reviews_out)} отзывов)")

# ── печать итога ──────────────────────────────────────────────────────────────

print()
for m in messages:
    print("-"*60)
    print(f"#{m['id']} {m['name']} | {m['city']} | {LEADS[m['id']-1]['rating']}")
    print(f"Отправить через: {m['send_via'].upper()}")
    if m['whatsapp']: print(f"WA:  {m['whatsapp']}")
    if m['telegram']: print(f"TG:  {m['telegram']}")
    if not m['whatsapp'] and not m['telegram']: print(f"Тел: {m['phone']}")
    print(f"Боль: \"{m['pain_quote']}\"")
    print(f"\nСООБЩЕНИЕ:\n{m['message']}")
print("-"*60)
print(f"\nГотово. Файлы сохранены в папке output/")
