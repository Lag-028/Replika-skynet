"""Чек-лист и правила расчёта, общие для интерфейса и анализа."""

CRITERIA = [
    {"id": "greeting", "title": "Приветствие и имя клиента",
     "description": "Оператор здоровается и представляется. На входящем уточняет, как обращаться, "
                    "на исходящем уточняет ФИО или подтверждает личность клиента."},
    {"id": "purpose", "title": "Цель звонка",
     "description": "При исходящем звонке по заявке или после акции оператор обозначает, зачем звонит. "
                    "Учитывай фактический сценарий разговора."},
    {"id": "address", "title": "Уточнение адреса",
     "description": "Когда для задачи нужен адрес, клиент сообщает его или подтверждает адрес, "
                    "который оператор назвал вопросом. Подтверждённый адрес засчитывается."},
    {"id": "needs", "title": "Выявление потребностей",
     "description": "При подборе тарифа оператор выясняет потребности или уточняет уже названные клиентом."},
    {"id": "offer", "title": "Презентация тарифа",
     "description": "Оператор объясняет предложенный тариф и существенные для клиента условия. "
                    "В том числе цену после акции, если она относится к сценарию. "
                    "Учитывай ответы, которые прозвучали позже."},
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
