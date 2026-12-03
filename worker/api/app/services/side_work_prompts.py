"""Track-specific Side Work prompt contracts."""

import json
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from app.schemas.hh_collection import HHSearchCollectedVacancy
from app.schemas.vacancy import NormalizedVacancy
from app.schemas.vacancy_enrichment import VacancyDeterministicFeatures
from app.services.preliminary_filter_prompt import _vacancy_payload
from app.services.vacancy_semantic_analysis_prompt import _item_payload

SIDE_WORK_PRELIMINARY_PROMPT_VERSION = "side-work-preliminary-v1"
SIDE_WORK_FULL_PROMPT_VERSION = "side-work-full-v1"


class SideWorkPriority(str, Enum):
    SP1 = "SP1"
    SP2 = "SP2"
    SP3 = "SP3"


class SideWorkFullModelItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: int = Field(ge=1)
    priority: SideWorkPriority
    score: int = Field(ge=0, le=100)
    short_reason: str = Field(min_length=1, max_length=300)
    missing_information: list[str]

SIDE_WORK_PRELIMINARY_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "item_id": {"type": "integer", "minimum": 1},
            "decision": {"type": "string", "enum": ["keep_main", "uncertain", "reject"]},
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
            "short_reason": {"type": "string", "minLength": 1, "maxLength": 300},
        },
        "required": ["item_id", "decision", "score", "short_reason"],
        "additionalProperties": False,
    }}},
    "required": ["items"], "additionalProperties": False,
}

SIDE_WORK_FULL_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "item_id": {"type": "integer", "minimum": 1},
            "priority": {"type": "string", "enum": ["SP1", "SP2", "SP3"]},
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
            "short_reason": {"type": "string", "minLength": 1, "maxLength": 300},
            "missing_information": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["item_id", "priority", "score", "short_reason", "missing_information"],
        "additionalProperties": False,
    }}},
    "required": ["items"], "additionalProperties": False,
}

SIDE_WORK_PRELIMINARY_SYSTEM_PROMPT = """Ты предварительно оцениваешь небольшие удалённые подработки по кратким карточкам.
Верни только JSON по схеме, сопоставляя позиции по item_id. Учитывай выполнимость,
обучаемость, автоматизацию, Python, AI, n8n, ясность результата, асинхронность,
объём, оплату, график и риски. Excel, перенос данных, каталоги и контент допустимы;
отсутствие Python, FastAPI или разработки само по себе не причина для reject.
Отклоняй явно обязательные холодные звонки, активные продажи, колл-центр, постоянную
поддержку, офис вне Самары, релокацию, постоянную доступность по жёсткому графику,
сомнительные схемы, платное обучение и объёмные неоплачиваемые коммерческие тестовые.
Не отклоняй по отдельному слову без контекста: при неоднозначности выбирай uncertain.
Используй keep_main как техническое обозначение подходящей подработки, не keep_alt.
Не выдумывай оплату или сроки. Краткое объяснение пиши на русском."""

SIDE_WORK_FULL_SYSTEM_PROMPT = """Оцени полную вакансию как подработку, а не карьерную IT-вакансию.
Верни только JSON по схеме и используй item_id. Оцени соответствие задачи,
выполнимость, сложность, автоматизацию, ожидаемые трудозатраты, соотношение оплаты
и усилий, гибкость, риски, нехватку информации и практическую привлекательность.
SP1 — выгодная выполнимая задача с понятным результатом; SP2 — возможна, но есть
важные неизвестные или ограничения; SP3 — слабое соответствие, существенный риск
или невыгодность. Не присваивай SP1 только из-за AI. Не выдумывай оплату и сроки:
отрази неизвестные условия в missing_information. Объяснение пиши на русском."""


def build_side_work_preliminary_messages(items: list[HHSearchCollectedVacancy]) -> list[dict[str, str]]:
    payload = {"prompt_version": SIDE_WORK_PRELIMINARY_PROMPT_VERSION, "items": [_vacancy_payload(i, item) for i, item in enumerate(items, start=1)]}
    return [{"role": "system", "content": SIDE_WORK_PRELIMINARY_SYSTEM_PROMPT}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]


def build_side_work_full_messages(items: list[tuple[NormalizedVacancy, VacancyDeterministicFeatures]]) -> list[dict[str, str]]:
    payload = {"prompt_version": SIDE_WORK_FULL_PROMPT_VERSION, "items": [_item_payload(i, vacancy, features) for i, (vacancy, features) in enumerate(items, start=1)]}
    return [{"role": "system", "content": SIDE_WORK_FULL_SYSTEM_PROMPT}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]
