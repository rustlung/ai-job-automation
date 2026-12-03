import pytest
import logging
import json
import httpx

from app.clients.ollama import OllamaClient, OllamaConnectionError, OllamaHTTPError, OllamaJSONError

from app.schemas.preliminary_filter import PreliminaryDecision
from app.services.preliminary_filter import PreliminaryVacancyFilterService
from tests.test_preliminary_filter_service import FakeOllamaClient, vacancy as preview
from tests.test_vacancy_enrichment_service import filtered, preliminary_result, service, vacancy
from tests.test_pipeline_persistence_service import BatchOrchestratorClient
from app.services.pipeline_persistence import HHCollectFilterEnrichAndPersistService
from app.services.preliminary_outcome_persistence import PreliminaryOutcomePersistenceService


@pytest.mark.anyio
async def test_side_work_preliminary_routes_excel_and_exclusions_to_model():
    client = FakeOllamaClient([{"items": [
        {"item_id": 1, "decision": "keep_main", "score": 80, "short_reason": "Подходит"},
        {"item_id": 2, "decision": "reject", "score": 0, "short_reason": "Холодные звонки"},
        {"item_id": 3, "decision": "reject", "score": 0, "short_reason": "Офис вне Самары"},
        {"item_id": 4, "decision": "uncertain", "score": 40, "short_reason": "Неясно"},
    ]}])
    filtering = PreliminaryVacancyFilterService(client, max_items=10, batch_size=10)
    filtering.configure_search_track("side_work")
    result = await filtering.filter_vacancies([
        preview("1", "Обработка Excel", "Работа с таблицами", "Excel"),
        preview("2", "Менеджер", "Холодные звонки", ""),
        preview("3", "Оператор", "Офис в Москве обязателен", ""),
        preview("4", "Помощник", "Условия уточняются", ""),
    ])
    assert {item.vacancy.external_id: item.assessment.decision for item in result.items} == {
        "1": "keep_main", "2": "reject", "3": "reject", "4": "uncertain"}
    assert result.prompt_version == "side-work-preliminary-v1"
    assert "подработки" in client.calls[0][0][0]["content"]
    rejected = next(item for item in result.items if item.vacancy.external_id == "2")
    assert PreliminaryOutcomePersistenceService._item_payload(rejected)["outcome_source"] == "ai"


@pytest.mark.anyio
@pytest.mark.parametrize("priority", ["SP1", "SP2", "SP3", "P1", "ALT"])
async def test_side_work_enrichment_validates_priority(priority):
    client = FakeOllamaClient([{"items": [{"item_id": 1, "priority": priority, "score": 70,
        "short_reason": "Оценка", "missing_information": []}]}])
    candidate = filtered(vacancy("1"), PreliminaryDecision.KEEP_ALT)
    enrichment = service(preliminary_result([candidate]))
    enrichment.search_track = "side_work"
    enrichment.semantic_service.ollama_client = client
    enrichment.semantic_service.batch_size = 10
    items, errors, *_ = await enrichment._enrich_candidates([candidate], item_index_offset=0)
    if priority.startswith("SP"):
        assert items[0].priority.value == priority
        assert items[0].semantic_assessment.prompt_version == "side-work-full-v1"
        assert not errors
    else:
        assert not items
        assert errors[0].error_code == "side_work_ai_contract_error"
    assert "подработку" in client.calls[0][0][0]["content"]


@pytest.mark.anyio
async def test_side_work_enrichment_is_serialized_for_orchestrator():
    ai = FakeOllamaClient([{"items": [{"item_id": 1, "priority": "SP1", "score": 88,
        "short_reason": "Подходит", "missing_information": ["Сроки"]}]}])
    candidate = filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN)
    enrichment = service(preliminary_result([candidate]))
    enrichment.search_track = "side_work"
    enrichment.semantic_service.ollama_client = ai
    enrichment.semantic_service.batch_size = 10
    items, errors, *_ = await enrichment._enrich_candidates([candidate], item_index_offset=0)
    assert not errors
    orchestrator = BatchOrchestratorClient()
    pipeline = HHCollectFilterEnrichAndPersistService(enrichment, orchestrator)
    await pipeline._persist_in_batches("side-run", items)
    payload = orchestrator.payloads[0]
    assert payload["run_id"] == "side-run"
    assert payload["items"][0]["priority"] == "SP1"
    assert payload["items"][0]["semantic_assessment"]["prompt_version"] == "side-work-full-v1"


def side_enrichment(client):
    candidate = filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN)
    enrichment = service(preliminary_result([candidate]))
    enrichment.search_track = "side_work"
    enrichment.semantic_service.ollama_client = client
    enrichment.semantic_service.batch_size = 10
    return enrichment, candidate


@pytest.mark.anyio
async def test_invalid_item_does_not_discard_valid_batch_item_and_logs_safely(caplog):
    ai = FakeOllamaClient([{"items": [
        {"item_id": 1, "priority": "SP1", "score": 80, "short_reason": "private text", "missing_information": []},
        {"item_id": 2, "priority": "P1", "score": 70, "short_reason": "secret-response", "missing_information": []},
    ]}])
    enrichment, first = side_enrichment(ai)
    second = filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN)
    with caplog.at_level(logging.WARNING):
        items, errors, *_ = await enrichment._enrich_candidates([first, second], item_index_offset=0, pipeline_run_id="side-run")
    assert [item.priority.value for item in items] == ["SP1"]
    assert errors[0].item_index == 1 and errors[0].error_code == "side_work_ai_contract_error"
    assert "run_id=side-run" in caplog.text and "external_id=2" in caplog.text
    assert "category=validation" in caplog.text and "priority_enum" in caplog.text
    assert "secret-response" not in caplog.text and "private text" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("response,indicator", [
    ({"items": [{"item_id": 1, "priority": "SP1", "score": 70, "short_reason": "ok"}]}, "missing_information_missing"),
    ({"items": "not-array"}, "items_not_array"),
])
async def test_invalid_responses_have_diagnostic_categories(response, indicator, caplog):
    ai = FakeOllamaClient([response])
    enrichment, candidate = side_enrichment(ai)
    with caplog.at_level(logging.WARNING):
        items, errors, *_ = await enrichment._enrich_candidates([candidate], item_index_offset=0, pipeline_run_id="r")
    assert not items and len(errors) == 1 and indicator in caplog.text
    assert errors[0].error_code == ("side_work_ai_parsing_error" if indicator == "items_not_array" else "side_work_ai_contract_error")


@pytest.mark.anyio
@pytest.mark.parametrize("error,expected_calls,code", [
    (OllamaConnectionError("sensitive"), 2, "side_work_ai_provider_error"),
    (OllamaHTTPError(503), 2, "side_work_ai_provider_error"),
    (OllamaHTTPError(400), 1, "side_work_ai_provider_error"),
    (OllamaJSONError("sensitive"), 1, "side_work_ai_parsing_error"),
])
async def test_retry_and_failure_classification(error, expected_calls, code, caplog):
    ai = FakeOllamaClient([error] * expected_calls)
    enrichment, candidate = side_enrichment(ai)
    with caplog.at_level(logging.WARNING):
        items, errors, *_ = await enrichment._enrich_candidates([candidate], item_index_offset=0, pipeline_run_id="r")
    assert not items and errors[0].error_code == code and len(ai.calls) == expected_calls
    assert "sensitive" not in caplog.text


@pytest.mark.anyio
async def test_retryable_failure_can_recover():
    ai = FakeOllamaClient([OllamaConnectionError("down"), {"items": [{"item_id": 1, "priority": "SP2", "score": 60, "short_reason": "ok", "missing_information": []}]}])
    enrichment, candidate = side_enrichment(ai)
    items, errors, *_ = await enrichment._enrich_candidates([candidate], item_index_offset=0)
    assert items[0].priority.value == "SP2" and not errors and len(ai.calls) == 2


@pytest.mark.anyio
async def test_ollama_malformed_json_has_typed_error():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"message": {"content": "{bad"}}))
    ai = OllamaClient("http://test", "test", 1, "1m", transport=transport)
    with pytest.raises(OllamaJSONError):
        await ai.chat([], {})


def test_career_preliminary_diagnostics_accept_typed_json_error():
    diagnostic = PreliminaryVacancyFilterService._diagnostics_from_exception(OllamaJSONError("Ollama returned invalid JSON content"), 1)
    assert diagnostic.json_parse_status == "failed"
    assert diagnostic.validation_error_type == "malformed_json"


def side_result(item_id, priority):
    return {"item_id": item_id, "priority": priority, "score": 70, "short_reason": "ok", "missing_information": []}


@pytest.mark.anyio
async def test_duplicate_missing_unknown_retry_only_affected_items_without_cross_assignment(caplog):
    ai = FakeOllamaClient([
        {"items": [side_result(2, "SP1"), side_result(1, "SP1"), side_result(2, "SP3"), side_result(99, "SP2")]},
        {"items": [side_result(1, "SP2")]},
        {"items": [side_result(1, "SP3")]},
    ])
    enrichment, first = side_enrichment(ai)
    candidates = [first, filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN), filtered(vacancy("3"), PreliminaryDecision.KEEP_MAIN)]
    with caplog.at_level(logging.WARNING):
        items, errors, *_ = await enrichment._enrich_candidates(candidates, item_index_offset=0, pipeline_run_id="run-side")
    assert not errors
    assert {item.vacancy.external_id: item.priority.value for item in items} == {"1": "SP1", "2": "SP2", "3": "SP3"}
    assert len(ai.calls) == 3
    payloads = [json.loads(call[0][1]["content"])["items"] for call in ai.calls]
    assert [item["item_id"] for item in payloads[0]] == [1, 2, 3]
    assert [[item["item_id"] for item in payload] for payload in payloads[1:]] == [[1], [1]]
    assert "2" in payloads[1][0]["title"] and "3" in payloads[2][0]["title"]
    assert "duplicate_ids=1" in caplog.text and "unknown_ids=1" in caplog.text and "missing_ids=1" in caplog.text
    orchestrator = BatchOrchestratorClient()
    await HHCollectFilterEnrichAndPersistService(enrichment, orchestrator)._persist_in_batches("run-side", items)
    persisted_ids = [item["vacancy"]["external_id"] for payload in orchestrator.payloads for item in payload["items"]]
    assert sorted(persisted_ids) == ["1", "2", "3"] and len(ai.calls) == 3


@pytest.mark.anyio
async def test_reordered_valid_batch_is_matched_by_id_without_retry():
    ai = FakeOllamaClient([{"items": [side_result(2, "SP2"), side_result(1, "SP1")]}])
    enrichment, first = side_enrichment(ai)
    second = filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN)
    items, errors, *_ = await enrichment._enrich_candidates([first, second], item_index_offset=0)
    assert not errors and len(ai.calls) == 1
    assert {item.vacancy.external_id: item.priority.value for item in items} == {"1": "SP1", "2": "SP2"}


@pytest.mark.anyio
async def test_singleton_retry_does_not_accept_duplicate_or_unknown_id():
    ai = FakeOllamaClient([{"items": [side_result(1, "SP1"), side_result(1, "SP2")]}, {"items": [side_result(99, "SP1")]}])
    enrichment, candidate = side_enrichment(ai)
    items, errors, *_ = await enrichment._enrich_candidates([candidate], item_index_offset=0)
    assert not items and len(ai.calls) == 2
    assert errors[0].error_code == "side_work_ai_contract_error"
