from contextlib import contextmanager
from datetime import date

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.api.routes.discovered_vacancies import get_discovered_vacancy_service
from app.api.routes.preliminary_outcomes import get_preliminary_outcome_service
from app.api.routes.web import get_web_vacancy_list_service
from app.core.config import get_settings
from app.main import app
from app.models.vacancy_preliminary_outcome import VacancyPreliminaryOutcome
from app.models.pipeline_run import PipelineRun
from app.schemas.discovered_vacancy import DiscoveredVacanciesCreate
from app.schemas.pipeline_result import PipelineResultsCreate
from app.schemas.vacancy_preliminary_outcome import PRELIMINARY_OUTCOME_BATCH_MAX_ITEMS, PreliminaryOutcomesCreate
from app.services.discovered_vacancy import DiscoveredVacancyService
from app.services.pipeline_result import PipelineResultService
from app.services.vacancy_preliminary_outcome import PreliminaryOutcomeDatabaseError, PreliminaryOutcomeService
from app.services.web_vacancies import WebVacancyListService
from app.schemas.web import SortDirection, VacancyListSort, VacancyProcessingFilter
from tests.test_discovered_vacancy import discovery_item, discovery_payload
from tests.test_pipeline_result_api import pipeline_payload


def outcome_item(external_id: str = "123", *, outcome: str = "rejected_by_ai", state: str = "preliminary_rejected") -> dict:
    return {
        "source": "hh",
        "external_id": external_id,
        "outcome": outcome,
        "outcome_source": "ai",
        "processing_state": state,
        "score": 12,
        "confidence": 0.8,
        "summary": "Не соответствует текущему поиску.",
        "provider": "ollama",
        "model": "qwen3:4b-instruct",
        "prompt_version": "preliminary-v1",
    }


def outcome_payload(*items: dict, run_id: str = "run-001") -> dict:
    return {"run_id": run_id, "items": list(items or (outcome_item(),))}


@contextmanager
def make_client(db_session):
    app.dependency_overrides[get_discovered_vacancy_service] = lambda: DiscoveredVacancyService(db_session)
    app.dependency_overrides[get_preliminary_outcome_service] = lambda: PreliminaryOutcomeService(db_session)
    app.dependency_overrides[get_web_vacancy_list_service] = lambda: WebVacancyListService(db_session)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def persist_discovered(db_session, *external_ids: str) -> None:
    if db_session.scalar(select(PipelineRun).where(PipelineRun.run_id == "run-001")) is None:
        db_session.add(PipelineRun(run_id="run-001", trigger_source="web_ui", status="running", profile_ids=["python_expanded_search"], config_snapshot={"search_track": "career"}))
        db_session.commit()
    DiscoveredVacancyService(db_session).persist(
        DiscoveredVacanciesCreate(**discovery_payload(*(discovery_item(external_id) for external_id in external_ids)))
    )


def test_side_work_preliminary_failure_is_persisted_and_reported_by_diagnostics(db_session) -> None:
    from app.models.vacancy_processing_state import VacancyProcessingState
    from app.services.run_diagnostics import RunDiagnosticsService

    db_session.add(PipelineRun(run_id="run-001", trigger_source="web_ui", status="running", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    DiscoveredVacancyService(db_session).persist(DiscoveredVacanciesCreate(**discovery_payload(discovery_item("failed"), discovery_item("uncertain"), run_id="run-001")))
    failure = outcome_item("failed", outcome="preliminary_failed", state="processing_failed")
    failure.update(outcome_source="error", score=None, confidence=None, error_code="ollama_timeout", summary="Ошибка предварительного анализа.")
    uncertain = outcome_item("uncertain", outcome="uncertain", state="preliminary_kept")
    PreliminaryOutcomeService(db_session).persist(PreliminaryOutcomesCreate(**outcome_payload(failure, uncertain)))
    states = {state.vacancy_id: state for state in db_session.scalars(select(VacancyProcessingState)).all()}
    assert {state.state for state in states.values()} == {"processing_failed", "enrichment_pending"}
    diagnostics = RunDiagnosticsService(db_session).get("run-001")
    assert diagnostics["preliminary"]["outcome_counts"]["preliminary_failed"] == 1
    assert diagnostics["preliminary"]["outcome_counts"]["uncertain"] == 1
    assert diagnostics["preliminary"]["enrichment_selected_count"] == 1
    assert diagnostics["failures"]["ollama_timeout"]["count"] == 1
    db_session.add(PipelineRun(run_id="new-run", trigger_source="web_ui", status="running", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    DiscoveredVacancyService(db_session).persist(DiscoveredVacanciesCreate(**discovery_payload(discovery_item("failed"), run_id="new-run")))
    retry = outcome_item("failed", outcome="uncertain", state="preliminary_kept")
    PreliminaryOutcomeService(db_session).persist(PreliminaryOutcomesCreate(**outcome_payload(retry, run_id="new-run")))
    original = RunDiagnosticsService(db_session).get("run-001")
    fresh = RunDiagnosticsService(db_session).get("new-run")
    assert original["preliminary"]["outcome_counts"]["preliminary_failed"] == 1
    assert fresh["preliminary"]["outcome_counts"]["uncertain"] == 1
    assert fresh["preliminary"]["enrichment_selected_count"] == 1


def test_preliminary_outcome_is_idempotent_per_vacancy_and_run(db_session) -> None:
    persist_discovered(db_session, "123")
    service = PreliminaryOutcomeService(db_session)

    created = service.persist(PreliminaryOutcomesCreate(**outcome_payload()))
    replayed_payload = outcome_payload()
    replayed_payload["items"][0]["summary"] = "Обновлённая безопасная причина."
    replayed = service.persist(PreliminaryOutcomesCreate(**replayed_payload))

    records = list(db_session.scalars(select(VacancyPreliminaryOutcome)).all())
    assert created.stats.created_count == 1
    assert replayed.stats.updated_count == 1
    assert len(records) == 1
    assert records[0].summary == "Обновлённая безопасная причина."


def test_preliminary_outcomes_api_requires_internal_token_and_enforces_batch_limit(db_session, monkeypatch) -> None:
    persist_discovered(db_session, *(str(index) for index in range(PRELIMINARY_OUTCOME_BATCH_MAX_ITEMS)))
    persist_discovered(db_session, str(PRELIMINARY_OUTCOME_BATCH_MAX_ITEMS))
    monkeypatch.setenv("ORCHESTRATOR_INTERNAL_API_TOKEN", "secret")
    get_settings.cache_clear()
    try:
        with make_client(db_session) as client:
            unauthorized = client.post("/internal/preliminary-outcomes", json=outcome_payload(outcome_item("0")))
            accepted = client.post(
                "/internal/preliminary-outcomes",
                json=outcome_payload(outcome_item("0")),
                headers={"X-Orchestrator-Internal-Token": "secret"},
            )
            oversized = client.post(
                "/internal/preliminary-outcomes",
                json=outcome_payload(*[outcome_item(str(index)) for index in range(PRELIMINARY_OUTCOME_BATCH_MAX_ITEMS + 1)]),
                headers={"X-Orchestrator-Internal-Token": "secret"},
            )
    finally:
        get_settings.cache_clear()

    assert unauthorized.status_code == 401
    assert accepted.status_code == 201
    assert accepted.json()["stats"] == {
        "run_id": "run-001",
        "input_count": 1,
        "created_count": 1,
        "updated_count": 0,
        "failed_count": 0,
    }
    assert oversized.status_code == 422


def test_preliminary_outcome_state_is_visible_to_web_filters(db_session) -> None:
    persist_discovered(db_session, "rejected", "kept", "failed", "legacy")
    service = PreliminaryOutcomeService(db_session)
    service.persist(
        PreliminaryOutcomesCreate(
            **outcome_payload(
                outcome_item("rejected", outcome="rejected_by_policy", state="preliminary_rejected"),
                outcome_item("kept", outcome="keep_main", state="preliminary_kept"),
                outcome_item("failed", outcome="preliminary_failed", state="processing_failed"),
            )
        )
    )
    web = WebVacancyListService(db_session)
    common = {"date_from": None, "date_to": None, "priorities": None, "track": None, "profile_id": None, "application_status": None, "vacancy_status": None, "user_priority": None, "run_id": None, "search": None, "limit": 100, "offset": 0, "sort": VacancyListSort.FIRST_SEEN, "sort_direction": SortDirection.DESC}

    working = web.list(**common, processing=VacancyProcessingFilter.WORKING)
    rejected = web.list(**common, processing=VacancyProcessingFilter.REJECTED)
    errors = web.list(**common, processing=VacancyProcessingFilter.ERRORS)
    all_items = web.list(**common, processing=VacancyProcessingFilter.ALL)

    assert [item.external_id for item in working.items] == ["kept"]
    assert [item.external_id for item in rejected.items] == ["rejected"]
    assert [item.external_id for item in errors.items] == ["failed"]
    assert {item.external_id for item in all_items.items} == {"rejected", "kept", "failed", "legacy"}


def test_processing_filter_combines_with_date_and_pagination(db_session) -> None:
    persist_discovered(db_session, "kept", "legacy")
    PreliminaryOutcomeService(db_session).persist(
        PreliminaryOutcomesCreate(**outcome_payload(outcome_item("kept", outcome="keep_alt", state="preliminary_kept")))
    )
    web = WebVacancyListService(db_session)
    common = {"date_from": date(2026, 11, 8), "date_to": date(2026, 11, 8), "priorities": None, "track": None, "profile_id": None, "application_status": None, "vacancy_status": None, "user_priority": None, "run_id": None, "search": None, "sort": VacancyListSort.FIRST_SEEN, "sort_direction": SortDirection.DESC}

    working = web.list(**common, processing=VacancyProcessingFilter.WORKING, limit=25, offset=0)
    all_page = web.list(**common, processing=VacancyProcessingFilter.ALL, limit=1, offset=1)

    assert [item.external_id for item in working.items] == ["kept"]
    assert all_page.total == 2
    assert len(all_page.items) == 1


def test_final_persistence_marks_same_run_kept_outcome_enriched(db_session) -> None:
    persist_discovered(db_session, "123")
    PreliminaryOutcomeService(db_session).persist(
        PreliminaryOutcomesCreate(**outcome_payload(outcome_item("123", outcome="keep_main", state="preliminary_kept")))
    )

    PipelineResultService(db_session).persist(PipelineResultsCreate(**pipeline_payload()))

    outcome = db_session.scalar(select(VacancyPreliminaryOutcome))
    assert outcome is not None
    assert outcome.processing_state == "enriched"


def test_processing_filters_are_isolated_by_persisted_search_track(db_session):
    persist_discovered(db_session, "123", "456", "789")
    db_session.add(PipelineRun(run_id="side", trigger_source="web_ui", status="running", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    service = PreliminaryOutcomeService(db_session)
    service.persist(PreliminaryOutcomesCreate(**outcome_payload(outcome_item("123"), outcome_item("456"))))
    service.persist(PreliminaryOutcomesCreate(**outcome_payload(outcome_item("123", outcome="keep_main", state="preliminary_kept"), outcome_item("789", outcome="preliminary_failed", state="processing_failed"), run_id="side")))
    with make_client(db_session) as client:
        career = client.get("/api/vacancies?processing=rejected&search_track=career&limit=1&offset=0").json()
        side_working = client.get("/api/vacancies?processing=working&search_track=side_work").json()
        side_rejected = client.get("/api/vacancies?processing=rejected&search_track=side_work").json()
        side_all = client.get("/api/vacancies?processing=all&search_track=side_work").json()
        side_errors = client.get("/api/vacancies?processing=errors&search_track=side_work").json()
        career_errors = client.get("/api/vacancies?processing=errors&search_track=career").json()
    assert career["total"] == 2 and len(career["items"]) == 1
    assert side_working["total"] == 1 and side_working["items"][0]["external_id"] == "123"
    assert side_rejected["total"] == 0
    assert side_all["total"] == 2
    assert side_errors["total"] == 1 and side_errors["items"][0]["external_id"] == "789"
    assert career_errors["total"] == 0
    side_outcome = db_session.scalar(select(VacancyPreliminaryOutcome).where(VacancyPreliminaryOutcome.run_id == "side"))
    assert side_outcome.search_track == "side_work"
    service.persist(PreliminaryOutcomesCreate(**outcome_payload(outcome_item("123", outcome="keep_main", state="preliminary_kept"), run_id="side")))
    assert side_outcome.search_track == "side_work"


def test_unclassified_outcome_is_not_assigned_to_career_or_side_work(db_session):
    persist_discovered(db_session, "unknown")
    from app.models.vacancy import Vacancy
    vacancy = db_session.scalar(select(Vacancy).where(Vacancy.external_id == "unknown"))
    db_session.add(VacancyPreliminaryOutcome(vacancy_id=vacancy.id, run_id="missing-run", outcome="keep_main", outcome_source="ai", processing_state="preliminary_kept"))
    db_session.commit()
    with make_client(db_session) as client:
        career = client.get("/api/vacancies?processing=working&search_track=career").json()
        side = client.get("/api/vacancies?processing=working&search_track=side_work").json()
        career_all = client.get("/api/vacancies?processing=all&search_track=career").json()
        side_all = client.get("/api/vacancies?processing=all&search_track=side_work").json()
    assert career["total"] == side["total"] == 0
    assert career_all["total"] == side_all["total"] == 0


def test_side_work_all_includes_discovered_pending_vacancy(db_session):
    db_session.add(PipelineRun(run_id="side-pending", trigger_source="web_ui", status="running", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    DiscoveredVacancyService(db_session).persist(DiscoveredVacanciesCreate(**discovery_payload(discovery_item("pending"), run_id="side-pending")))
    with make_client(db_session) as client:
        side = client.get("/api/vacancies?processing=all&search_track=side_work").json()
        career = client.get("/api/vacancies?processing=all&search_track=career").json()
    assert side["total"] == 1 and side["items"][0]["external_id"] == "pending"
    assert career["total"] == 0


def test_new_outcome_without_a_valid_run_is_not_assigned_career(db_session):
    persist_discovered(db_session, "missing-run")
    with pytest.raises(PreliminaryOutcomeDatabaseError):
        PreliminaryOutcomeService(db_session).persist(PreliminaryOutcomesCreate(**outcome_payload(outcome_item("missing-run"), run_id="unknown-run")))
    assert db_session.scalar(select(VacancyPreliminaryOutcome).where(VacancyPreliminaryOutcome.run_id == "unknown-run")) is None
