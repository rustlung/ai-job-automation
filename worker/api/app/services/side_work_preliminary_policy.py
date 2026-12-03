"""Conservative exclusions based on explicit preview evidence only."""

import re

from app.schemas.hh_collection import HHSearchCollectedVacancy


def exclusion(vacancy: HHSearchCollectedVacancy) -> str | None:
    title = vacancy.title.casefold().replace("ё", "е")
    duties = (vacancy.responsibility_snippet or "").casefold().replace("ё", "е")
    requirements = (vacancy.requirement_snippet or "").casefold().replace("ё", "е")
    # Job titles are evidence of the role; isolated mentions in technical tasks are not.
    if re.search(r"^(?:оператор|специалист|менеджер)\s+(?:контактного|колл[ -]?центра|call[ -]?центра)", title):
        return "phone_support"
    if re.search(r"(?:совершать|совершение|осуществлять|обязательн\w*|выполнять)\s+холодн\w*\s+звонк", duties):
        return "phone_support"
    if re.search(r"(?:активные продажи|активных продаж)", duties) and not re.search(r"(?:автоматизац|разработ|интеграц)", title):
        return "support_role"
    if re.search(r"(?:постоянная|круглосуточная|24/7)\s+(?:клиентская\s+)?поддержка\s+клиентов|поддержка клиентов\s+24/7", duties):
        return "support_role"
    if re.search(r"(?:обязательн\w*\s+)?релокац\w*\s+(?:обязательна|необходима|требуется)", requirements):
        return "relocation_required"
    if re.search(r"(?:обязательн\w*|требуется)\s+(?:оплатить|платное обучение)", requirements):
        return "insufficient_data"
    conditions = f"{duties} {requirements}"
    if re.search(r"(?:офис\s+в\s+(?:москве|санкт-петербурге|казани|новосибирске)\s+обязателен|обязательн\w*\s+работа\s+в\s+офисе\s+в\s+(?:москве|санкт-петербурге|казани|новосибирске))", conditions):
        return "office_outside_samara"
    if re.search(r"(?:обязательная|требуется постоянная)\s+доступность\s+(?:с\s+9\s+до\s+18|полный рабочий день)", conditions):
        return "insufficient_data"
    if re.search(r"(?:гарантированный доход без работы|вступительный взнос для заработка)", conditions):
        return "insufficient_data"
    return None
