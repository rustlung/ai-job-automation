import pytest

from app.clients.ollama import OllamaConnectionError, OllamaHTTPError
from app.services.preliminary_filter import PreliminaryVacancyFilterService
from app.services.preliminary_outcome_persistence import PreliminaryOutcomePersistenceService
from app.services.side_work_preliminary_policy import exclusion
from tests.test_preliminary_filter_service import FakeOllamaClient, vacancy


# Expected decisions describe the dataset, not mock predictions or measured LLM quality.
DATASET = [
    (title, duties, expected)
    for expected, examples in [
        ("reject", [
            ("Оператор колл-центра", "Принимать входящие звонки"),
            ("Оператор колл центра", "Работа на линии"),
            ("Оператор call-центра", "Телефонные обращения"),
            ("Менеджер по продажам", "Совершать холодные звонки клиентам"),
            ("Специалист", "Осуществлять холодные звонки по базе"),
            ("Менеджер", "Активные продажи страховых продуктов"),
            ("Менеджер", "Активных продаж не менее ста в месяц"),
            ("Сотрудник", "Постоянная поддержка клиентов"),
            ("Специалист", "Поддержка клиентов 24/7"),
            ("Администратор", "Офис в Москве обязателен"),
            ("Ассистент", "Офис в Казани обязателен"),
            ("Оператор", "Офис в Новосибирске обязателен"),
            ("Помощник", "Обязательная доступность с 9 до 18"),
            ("Заработок", "Гарантированный доход без работы"),
            ("Агент", "Вступительный взнос для заработка"),
        ]),
        ("keep_main", [
            ("Разработчик Telegram-бота", "Настроить ответы на вопросы"),
            ("Python-разработчик", "Собрать ежедневный отчет из API"),
            ("Интегратор n8n", "Связать CRM и таблицы"),
            ("Создание MVP", "Небольшой веб-сервис заявок"),
            ("Разработчик ПО для колл-центра", "Автоматизация распределения звонков"),
            ("AI-инженер", "Прототип поиска по документам"),
            ("Разработчик", "Разработка чат-бота поддержки"),
            ("Автоматизация продаж", "Выгрузка данных в CRM"),
            ("Скрипт на Python", "Обработать таблицы"),
            ("Разработчик сайта", "Создать форму заявок"),
            ("Интегратор API", "Синхронизировать справочники"),
            ("Создание приложения", "Прототип без обязательного офиса"),
            ("Разработчик", "Сервис записи звонков"),
            ("Внутренние инструменты", "Создать панель поддержки операторов"),
            ("Автоматизация", "Подготовить данные для отдела продаж"),
        ]),
        ("keep_main", [
            ("Оператор Excel", "Очистка таблиц товаров"),
            ("Помощник по данным", "Перенос строк в Google Sheets"),
            ("Контент-менеджер", "Заполнить карточки товаров"),
            ("Исследователь", "Собрать открытые сведения"),
            ("Специалист по каталогам", "Проверка описаний товаров"),
            ("Редактор", "Подготовить публикации"),
            ("Ассистент", "Систематизировать реестр"),
            ("Оператор данных", "Удалить дубли в таблице"),
            ("Контент для сайта", "Добавить готовые фотографии"),
            ("Аналитик данных", "Сверить данные в двух файлах"),
        ]),
        ("uncertain", [
            ("Ассистент руководителя", "Поручения по мере поступления"),
            ("Оператор", "Работа с обращениями"),
            ("Помощник", "Условия уточняются"),
            ("Контент-специалист", "Объем и сроки обсуждаются"),
            ("Менеджер", "Работа с клиентами"),
            ("Специалист", "Возможны звонки"),
            ("Администратор", "Поддержка пользователей"),
            ("Офис-менеджер", "Формат работы обсуждается"),
            ("Исследователь", "Необходимо собрать информацию"),
            ("Помощник по продажам", "Подготовка материалов"),
        ]),
    ]
    for title, duties in examples
]


def response(item_id, decision="keep_main"):
    return {"item_id": item_id, "decision": decision, "score": 60, "short_reason": "Оценка"}


@pytest.mark.parametrize("title,duties,expected", DATASET)
def test_dataset_pre_filter(title, duties, expected):
    actual = exclusion(vacancy("1", title, duties, ""))
    assert bool(actual) == (expected == "reject")


@pytest.mark.parametrize("title,duties", [
    ("Разработчик ПО для колл-центра", "Разработка интерфейса"),
    ("Разработчик", "Разработка чат-бота поддержки"),
    ("Специалист по автоматизации", "Автоматизация отдела продаж"),
])
def test_technical_context_is_not_rejected(title, duties):
    assert exclusion(vacancy("1", title, duties, "")) is None


@pytest.mark.anyio
async def test_duplicate_and_missing_items_retry_only_ambiguous():
    client = FakeOllamaClient([
        {"items": [response(1), response(2), response(2)]},
        {"items": [response(1, "uncertain")]},
        {"items": [response(1, "reject")]},
    ])
    service = PreliminaryVacancyFilterService(client, 10, 10)
    service.configure_search_track("side_work")
    result = await service.filter_vacancies([vacancy(str(i), "Задача", "Условия", "") for i in range(1, 4)])
    assert {item.vacancy.external_id: item.assessment.decision.value for item in result.items} == {
        "1": "keep_main", "2": "uncertain", "3": "reject"}
    assert len(client.calls) == 3
    assert not result.fallback_count


@pytest.mark.anyio
async def test_failed_singleton_is_technical_and_not_uncertain_outcome():
    client = FakeOllamaClient([OllamaConnectionError("failed"), {"items": [response(2)]}])
    service = PreliminaryVacancyFilterService(client, 10, 10)
    service.configure_search_track("side_work")
    result = await service.filter_vacancies([vacancy("1", "Задача", "Условия", "")])
    assert result.fallback_count == 1 and result.uncertain_count == 0
    payload = PreliminaryOutcomePersistenceService._item_payload(result.items[0])
    assert (payload["outcome"], payload["processing_state"], payload["score"]) == (
        "preliminary_failed", "processing_failed", None)


@pytest.mark.anyio
async def test_string_identifier_is_not_coerced_to_another_vacancy():
    client = FakeOllamaClient([
        {"items": [response("1", "reject"), response(2)]},
        {"items": [response(1, "uncertain")]},
    ])
    service = PreliminaryVacancyFilterService(client, 10, 10)
    service.configure_search_track("side_work")
    result = await service.filter_vacancies([
        vacancy("1", "Помощник", "Условия", ""),
        vacancy("2", "Таблицы", "Обработка", ""),
    ])
    assert {item.vacancy.external_id: item.assessment.decision.value for item in result.items} == {
        "1": "uncertain", "2": "keep_main"}
    assert len(client.calls) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("status,expected", [(401, "ollama_auth_failed"), (403, "ollama_auth_failed"), (400, "ollama_provider_non_retryable")])
async def test_non_retryable_provider_failure_is_not_retried(status, expected):
    client = FakeOllamaClient([OllamaHTTPError(status)])
    service = PreliminaryVacancyFilterService(client, 10, 10)
    service.configure_search_track("side_work")
    result = await service.filter_vacancies([vacancy("1", "Задача", "Условия", "")])
    payload = PreliminaryOutcomePersistenceService._item_payload(result.items[0])
    assert payload["error_code"] == expected
    assert payload["outcome"] == "preliminary_failed"
    assert len(client.calls) == 1
