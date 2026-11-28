"""Чек-лист и правила расчёта, общие для интерфейса и анализа."""

import re

CRITERIA = [
    {"id": "greeting", "title": "Приветствие и имя клиента",
     "description": "Оператор здоровается и представляется. На входящем уточняет, как обращаться, "
                    "на исходящем уточняет ФИО или подтверждает личность клиента."},
    {"id": "purpose", "title": "Цель звонка",
     "description": "При исходящем звонке по заявке или после акции оператор обозначает, зачем звонит. "
                    "Учитывай фактический сценарий разговора."},
    {"id": "address", "title": "Уточнение адреса",
     "description": "Оцени факт уточнения адреса, когда он нужен для задачи. Ставь met, если "
                    "клиент назвал адрес в ходе уточнения, либо если оператор назвал адрес "
                    "и клиент его подтвердил. Искажённое написание улицы или номера допустимо, "
                    "если по репликам ясно, что адрес получили или сверили. Сошлись на репликах, "
                    "по которым это видно. Если в полном разговоре адрес понадобился, но его не уточнили, ставь missed. "
                    "Если сам факт уточнения невозможно установить по расшифровке, ставь insufficient_data."},
    {"id": "needs", "title": "Выявление потребностей",
     "description": "При подборе тарифа оператор выясняет потребности или уточняет уже названные клиентом."},
    {"id": "offer", "title": "Презентация тарифа",
     "description": "Оператор объясняет предложенный тариф и существенные условия, в том числе "
                    "цену после акции, когда она существенна для предложения. Прямой вопрос клиента о цене "
                    "после акции требует ответа в любом сценарии, включая новое подключение. "
                    "Чтобы засчитать этот ответ, найди во всём разговоре реплику с конкретной суммой, "
                    "явно относящейся к периоду после акции, и укажи сумму и период в reason. "
                    "Цена промопериода, название будущего тарифа и обещание прислать условия оставляют "
                    "вопрос о сумме открытым. Если вопрос понятен и в полном разборчивом разговоре "
                    "сумма после акции отсутствует, ставь missed и добавь замечание со ссылками "
                    "на вопрос и ответ. Если из расшифровки невозможно разобрать потенциально "
                    "существенный ответ, ставь insufficient_data."},
    {"id": "objections", "title": "Отработка возражений",
     "description": "Применимо, если возникло возражение. Оператор реагирует на его содержание."},
    {"id": "equipment", "title": "Совместимость оборудования",
     "description": "Применимо при имеющемся у клиента оборудовании, важном для подключения. "
                    "Оператор проверяет совместимость или уточняет данные для такой проверки."},
    {"id": "appointment", "title": "Дата визита",
     "description": "Применимо, если клиент согласился на подключение и требуется визит. "
                    "Оператор согласовывает дату."},
    {"id": "recap", "title": "Итог разговора",
     "description": "Перед завершением оператор резюмирует существенные договорённости: "
                    "тариф, адрес, оборудование, визит и другие относящиеся к разговору данные."},
]
CRITERION_BY_ID = {item["id"]: item for item in CRITERIA}
CRITERION_STATUSES = ("met", "missed", "not_applicable", "insufficient_data")
FOLLOWUP_STATUSES = ("applied", "missed", "not_applicable", "insufficient_data")
DIRECTIONS = {"incoming": "Входящий", "outgoing": "Исходящий"}
GOALS = {
    "connection": "Новое подключение",
    "website": "Заявка с сайта",
    "renewal": "Тариф после акции",
    "other": "Другой сценарий",
}

_REPLY_NOUN = r"реплик(?:ами|ах|ой|ам|[ауеи])?"
_REPLY_NUMBER = r"(?:[№#]\s*)?\d+(?!\w|:\d)"
_REPLY_CITATION = (
    rf"\b({_REPLY_NOUN})(?:\s*:\s*|\s+|(?=[№#])){_REPLY_NUMBER}"
    rf"(?:\s*(?:[,;/–—-]|\bи\b)\s*{_REPLY_NUMBER})*"
)
_ASIDE = re.compile(rf"\s*[\[(]\s*(?:см\.\s*)?(?:в\s+)?{_REPLY_CITATION}\s*[\])]", re.I)
_NUMBERED_REPLY = re.compile(_REPLY_CITATION, re.I)


def review_text(text):
    """Убирает служебные ссылки из текста отчёта. Цитаты приходят отдельно."""
    if not text:
        return text
    return _NUMBERED_REPLY.sub(r"\1", _ASIDE.sub("", text)).strip()


def score(checklist, critical):
    assessed = sum(item["status"] in ("met", "missed") for item in checklist)
    applicable = len(checklist) - sum(item["status"] == "not_applicable" for item in checklist)
    met = sum(item["status"] == "met" for item in checklist)
    value = met / assessed if assessed else None
    if critical and value is not None:
        value = min(value, 0.59)
    color = "unknown"
    if value is not None:
        color = "green" if value >= 0.85 else "yellow" if value >= 0.60 else "red"
    return {
        "value": round(value, 2) if value is not None else None,
        "color": color,
        "met": met,
        "assessed": assessed,
        "applicable": applicable,
        "critical": critical,
    }
