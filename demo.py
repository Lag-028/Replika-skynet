"""Учебные диалоги и подготовленные результаты без доступа к внешней модели."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from analyze import validate_draft
from settings import ROOT
from store import Conflict, iso, new_id
from transcripts import normalize

RENEWAL = [
    ("operator", "Здравствуйте, меня зовут Алина, компания Скайнет. Я разговариваю с Иваном Петровым?"),
    ("client", "Да, это я."),
    ("operator", "Звоню, потому что у вас заканчивается акция. Скорости сейчас хватает для работы из дома?"),
    ("client", "Хватает. Хочется оставить тот же тариф. Сколько он будет стоить после акции?"),
    ("operator", "До конца акции цена остаётся прежней. Скорость я оставлю как есть."),
    ("client", "Я бы согласился, если бы знал сумму за следующий месяц."),
    ("operator", "Тогда отправлю условия в сообщении, чтобы вы посмотрели их сегодня."),
    ("client", "Хорошо, жду сообщение."),
    ("operator", "Спасибо за разговор. До свидания!"),
]
CONNECTION = [
    ("operator", "Добрый день, компания Скайнет, Илья. Как к вам обращаться?"),
    ("client", "Меня зовут Мария. Хочу подключить интернет по адресу Садовая, дом двадцать."),
    ("operator", "Сколько устройств будут одновременно пользоваться интернетом?"),
    ("client", "Три. Мне нужно работать из дома. У меня уже есть свой роутер."),
    ("operator", "Подойдёт тариф на триста мегабит. Стоимость шестьсот рублей в месяц."),
    ("client", "Хорошо. Можно в субботу?"),
    ("operator", "Да, мастер придёт в субботу с десяти до двенадцати. До свидания."),
]
GOOD = [
    ("operator", "Добрый день, компания Скайнет, Алина. Как к вам обращаться?"),
    ("client", "Анна. Хочу провести интернет."),
    ("operator", "Подключаем на Лесной, дом восемь, квартира три?"),
    ("client", "Да, всё верно."),
    ("operator", "Что важнее: скорость для работы или интернет для нескольких устройств?"),
    ("client", "Для работы и видеозвонков. Своего роутера нет."),
    ("operator", "Подойдёт триста мегабит за шестьсот рублей в месяц. Роутер возьмёте в аренду за сто рублей?"),
    ("client", "Да, согласна. Можно в пятницу?"),
    ("operator", "Записываю на пятницу с двух до четырёх. Итак, Анна, Лесная, восемь, квартира три. Тариф шестьсот плюс сто рублей за роутер, визит в пятницу с двух до четырёх."),
    ("client", "Всё верно, спасибо."),
]
FOLLOWUPS = {
    "applied": [
        ("operator", "Добрый день, компания Скайнет, Алина. Это Иван Петров? Звоню по условиям после акции."),
        ("client", "Да. Сколько мне нужно платить со следующего месяца?"),
        ("operator", "Акция действует до конца месяца. Со следующего месяца — шестьсот рублей."),
        ("client", "Понятно, согласен."),
        ("operator", "Итак, скорость и тариф сохраняем, со следующего месяца шестьсот рублей."),
    ],
    "missed": [
        ("operator", "Добрый день, компания Скайнет, Алина. Это Иван Петров? Звоню по условиям после акции."),
        ("client", "Да. Сколько мне нужно платить со следующего месяца?"),
        ("operator", "Пока ничего не меняется. Подробности будут в сообщении."),
        ("client", "Хорошо, жду сообщение."),
        ("operator", "Спасибо, до свидания."),
    ],
    "not_applicable": [
        ("operator", "Добрый день, компания Скайнет, Алина. Как к вам обращаться?"),
        ("client", "Иван. Интернет пропал, можете проверить аварию?"),
        ("operator", "Да, работы в вашем доме до семнадцати часов. После этого связь восстановится."),
        ("client", "Хорошо, подожду. Спасибо."),
    ],
    "insufficient_data": [
        ("unknown", "Добрый день. Алло, меня слышно?"),
        ("unknown", "Я хотел узнать, сколько… Алло?"),
    ],
}
ASSETS = {"renewal": RENEWAL, "connection": CONNECTION, "good": GOOD, **FOLLOWUPS}
SYNTHETIC = "Синтетический · "
DEMO_ACTION = "Назвать точную ежемесячную цену после акции."
DEMO_CONTEXT = "Клиент уточняет будущую стоимость или оператор предлагает сохранить тариф после акции."
DEMO_SUCCESS = "В разговоре звучат новая сумма за месяц и момент, с которого она действует."

SEEDS = [
    ("renewal", "op_01", "Тариф после акции", "outgoing", "renewal", 0),
    ("good", "op_01", "Новая заявка на подключение", "incoming", "website", -8),
    ("connection", "op_02", "Подключение на Садовой", "incoming", "connection", -16),
]
ORGANIZER_SEEDS = [
    ("organizer-post-promo", "op_02", "Стоимость после акции", "incoming", "connection", -2),
    ("organizer-address", "op_02", "Трактовка адреса", "outgoing", "renewal", -4),
    ("organizer-good", "op_02", "Хороший", "outgoing", "website", -6),
]
TITLES = {
    "applied": "Следующий звонок · точную цену назвали",
    "missed": "Следующий звонок · вопрос остался",
    "not_applicable": "Следующий звонок · другая тема",
    "insufficient_data": "Следующий звонок · обрыв записи",
}
FOLLOWUP_REASONS = {
    "applied": ("Клиент спросил о цене. Оператор назвал сумму и срок её применения.", [2, 3]),
    "missed": ("Клиент спросил о цене, но услышал только обещание прислать условия.", [2, 3]),
    "not_applicable": ("Клиент обратился из-за отключения интернета. Условия акции не обсуждали.", [2, 3]),
    "insufficient_data": ("Запись обрывается в начале вопроса. Сценарий и ответ неизвестны.", [2]),
}


def _criterion(key, status="not_applicable", refs=(), reason="Ситуация не возникла."):
    return {"criterion_id": key, "status": status, "reply_ids": list(refs), "reason": reason}


def _comment(key, refs, finding, action, context, success, critical=False):
    return {
        "criterion_id": key, "reply_ids": refs, "finding": finding, "action": action,
        "when": context, "success": success, "critical": critical,
    }


def _draft(asset, followups=()):
    if asset == "renewal":
        criteria = [
            _criterion("greeting", "met", (1, 2), "Оператор представилась и получила подтверждение ФИО."),
            _criterion("purpose", "met", (3,), "Оператор объяснила, что акция заканчивается."),
            _criterion("address"),
            _criterion("needs", "met", (3, 4), "Обсудили скорость для работы."),
            _criterion("offer", "missed", (4, 5, 6), "В разговоре не прозвучала цена после акции."),
            _criterion("objections", "missed", (6, 7), "Возражение возникло из-за неизвестной суммы."),
            _criterion("equipment"), _criterion("appointment"),
            _criterion("recap", "met", (7, 8), "Договорились получить условия в сообщении в тот же день."),
        ]
        comments = [
            _comment("offer", [4, 5, 6], "Клиент не услышал цену после окончания акции.",
                     DEMO_ACTION, DEMO_CONTEXT, DEMO_SUCCESS),
            _comment("objections", [6, 7], "Клиент связал решение с ценой. Оператор предложила сообщение.",
                     "Уточнить, какой бюджет устроит клиента, и предложить подходящие условия.",
                     "Клиент сомневается из-за стоимости.",
                     "Оператор выясняет ожидания по цене и отвечает по существу."),
        ]
    elif asset in ("good", "connection"):
        criteria = [
            _criterion("greeting", "met", (1, 2), "Есть приветствие и обращение по имени."),
            _criterion("purpose"),
            _criterion("address", "met", (3, 4) if asset == "good" else (2,), "Адрес подтверждён в диалоге."),
            _criterion("needs", "met", (5, 6) if asset == "good" else (3, 4), "Уточнили потребности."),
            _criterion("offer", "met", (7,) if asset == "good" else (5,), "Предложили тариф и назвали цену."),
            _criterion("objections"),
            _criterion("equipment") if asset == "good" else _criterion(
                "equipment", "missed", (4, 7), "У клиента есть роутер, совместимость не уточнили."),
            _criterion("appointment", "met", (8, 9) if asset == "good" else (6, 7), "Время согласовано."),
            _criterion("recap", "met", (9, 10), "Клиент подтвердил итог разговора.")
            if asset == "good" else _criterion("recap", "missed", (7,), "Оператор назвал только дату визита."),
        ]
        comments = [] if asset == "good" else [
            _comment("equipment", [4, 7], "Оператор не уточнил совместимость роутера клиента.",
                     "Уточнить модель роутера и проверить совместимость до согласования визита.",
                     "У клиента уже есть роутер.", "В записи звучат модель и результат проверки."),
            _comment("recap", [7], "В финале прозвучал только интервал визита.",
                     "В конце повторить адрес, тариф, оборудование и дату.",
                     "Клиент согласился на установку.", "Клиент подтвердил существенные договорённости."),
        ]
    else:
        criteria = []
        comments = []
        for key in ("greeting", "purpose", "address", "needs", "offer", "objections",
                    "equipment", "appointment", "recap"):
            if asset == "insufficient_data":
                row = _criterion(key, "insufficient_data", (2,), "Обрыв записи.")
            elif key == "greeting":
                row = _criterion(key, "met", (1, 2), "Начали разговор и уточнили имя.")
            elif asset in ("applied", "missed") and key in ("purpose", "offer", "recap"):
                status = "missed" if asset == "missed" and key == "offer" else "met"
                refs = {"purpose": (1,), "offer": (2, 3), "recap": (4, 5)}[key]
                reason = {
                    "purpose": "Назвали цель звонка.",
                    "offer": FOLLOWUP_REASONS[asset][0],
                    "recap": "Оператор обозначил итог разговора.",
                }[key]
                row = _criterion(key, status, refs, reason)
            else:
                row = _criterion(key)
            criteria.append(row)
        if asset == "missed":
            comments.append(_comment(
                "offer", [2, 3], "Цена после акции не прозвучала.",
                DEMO_ACTION, DEMO_CONTEXT, DEMO_SUCCESS,
            ))
    return {"criteria": criteria, "comments": comments, "recommendation_checks": list(followups)}


def read_asset(asset):
    timings = ROOT / "demo_audio" / f"{asset}.json"
    audio = ROOT / "demo_audio" / f"{asset}.mp3"
    if timings.is_file() and audio.is_file():
        data = json.loads(timings.read_text(encoding="utf-8"))
        return normalize(data["replies"]), f"demo:{audio.name}", data["duration"], data.get("draft")
    transcript = normalize([{"text": text, "role": role} for role, text in ASSETS[asset]])
    return transcript, None, None, None


def seed(store):
    base = datetime.now(timezone.utc) - timedelta(minutes=30)
    with store.connect(write=True) as db:
        db.executemany(
            "UPDATE calls SET title=? WHERE title=? AND source='demo'",
            [(SYNTHETIC + title, title) for title in TITLES.values()],
        )
        for asset, operator, label, direction, goal, shift in SEEDS + ORGANIZER_SEEDS:
            call_id = f"demo-{asset}"
            prefix = SYNTHETIC if asset in ASSETS else "От организаторов · "
            title = prefix + label
            existing = db.execute("SELECT title FROM calls WHERE id=?", (call_id,)).fetchone()
            if existing:
                if existing["title"] == label:
                    db.execute("UPDATE calls SET title=? WHERE id=? AND source='demo'", (title, call_id))
                continue
            replies, audio, duration, prepared = read_asset(asset)
            call = {
                "id": call_id, "operator_id": operator, "title": title,
                "started_at": iso(base + timedelta(minutes=shift)), "direction": direction,
                "goal": goal, "channel": "unknown", "source": "demo", "transcript_source": "demo",
                "audio_name": audio, "duration": duration, "status": "ready",
            }
            store._insert_call(db, call, replies)
            draft = validate_draft(prepared if prepared is not None else _draft(asset), replies, [])
            store._save_draft(db, call, draft)


def has_demo_scenarios(rec):
    return (
        rec["call_id"] in ("demo-renewal", "demo-organizer-post-promo") and rec["action"] == DEMO_ACTION
        and rec["when"] == DEMO_CONTEXT and rec["success"] == DEMO_SUCCESS
    )


def add_followup(store, rec_id, scenario):
    with store.connect(write=True) as db:
        found = db.execute(
            """SELECT r.*,c.id AS initial_call FROM recommendations r JOIN remarks m ON m.id=r.remark_id
               JOIN calls c ON c.id=m.call_id WHERE r.id=? AND c.source='demo'""", (rec_id,),
        ).fetchone()
        if not found or not found["opened_at"] or found["closed_at"]:
            raise Conflict("Оператор должен открыть действующую учебную рекомендацию.")
        if not has_demo_scenarios({**dict(found), "when": found["context"], "call_id": found["initial_call"]}):
            raise Conflict("Учебные звонки подготовлены для рекомендации о цене после акции.")
        replies, audio, duration, _ = read_asset(scenario)
        goal = "other" if scenario == "not_applicable" else "renewal"
        call = {
            "id": new_id(), "operator_id": found["operator_id"], "title": SYNTHETIC + TITLES[scenario],
            "started_at": iso(datetime.now(timezone.utc)),
            "direction": "incoming" if scenario == "not_applicable" else "outgoing",
            "goal": goal, "channel": "unknown", "source": "demo", "transcript_source": "demo",
            "audio_name": audio, "duration": duration, "status": "ready",
        }
        store._insert_call(db, call, replies)
        eligible = store._eligible(db, call)
        reason, refs = FOLLOWUP_REASONS[scenario]
        followups = [{"recommendation_id": rec_id, "status": scenario, "reason": reason, "reply_ids": refs}]
        draft = validate_draft(_draft(scenario, followups), replies, eligible)
        store._save_draft(db, call, draft)
        return call["id"]
