from types import SimpleNamespace

import pytest

from app.schemas.hh_collection import HHSearchCollectedVacancy, HHSearchVacancyProvenance, SearchProfileTrack
from app.schemas.preliminary_filter import (
    PreliminaryDecision,
    PreliminaryFilteredVacancy,
    PreliminaryRecommendedTrack,
    PreliminaryVacancyAssessment,
)
from app.services.pipeline_resume import WorkerPipelineResumeService, WorkerResumeSearchTrackError, validate_persisted_search_track
from app.schemas.hh_collection import SearchTrack


def test_persisted_search_track_validation_and_legacy_fallback() -> None:
    class Registry:
        def get_profiles(self, ids):
            return [SimpleNamespace(search_track=SearchTrack.CAREER if value == "career" else SearchTrack.SIDE_WORK) for value in ids]

    registry = Registry()
    assert validate_persisted_search_track({"profile_ids": ["career"], "config_snapshot": {}}, registry) == "career"
    assert validate_persisted_search_track({"profile_ids": ["side"], "config_snapshot": {"search_track": "side_work", "profile_ids": ["side"]}}, registry) == "side_work"
    for run in [
        {"profile_ids": ["career", "side"], "config_snapshot": {}},
        {"profile_ids": ["side"], "config_snapshot": {}},
        {"profile_ids": ["career"], "config_snapshot": {"profile_ids": ["side"], "search_track": "career"}},
    ]:
        with pytest.raises(WorkerResumeSearchTrackError):
            validate_persisted_search_track(run, registry)


def vacancy(external_id: str) -> HHSearchCollectedVacancy:
    return HHSearchCollectedVacancy(
        external_id=external_id,
        url=f"https://hh.ru/vacancy/{external_id}",
        title="Python Backend Developer",
        company="Example",
        location="Самара",
        salary_text="200000",
        is_remote=True,
        responsibility_snippet="Разрабатывать API и LLM-интеграции",
        requirement_snippet="Python, FastAPI",
        provenance=HHSearchVacancyProvenance(
            profile_ids=["python"],
            query_variant_ids=["python-main"],
            tracks=[SearchProfileTrack.MAIN],
            first_profile_id="python",
            first_query_variant_id="python-main",
            occurrence_count=2,
        ),
    )


def filtered(item: HHSearchCollectedVacancy) -> PreliminaryFilteredVacancy:
    return PreliminaryFilteredVacancy(
        vacancy=item,
        profile_ids=item.provenance.profile_ids,
        query_variant_ids=item.provenance.query_variant_ids,
        tracks=["main"],
        first_profile_id=item.provenance.first_profile_id,
        first_query_variant_id=item.provenance.first_query_variant_id,
        occurrence_count=item.provenance.occurrence_count,
        assessment=PreliminaryVacancyAssessment(
            source="hh",
            external_id=item.external_id,
            decision=PreliminaryDecision.KEEP_MAIN,
            recommended_track=PreliminaryRecommendedTrack.PYTHON,
            score=80,
            confidence=0.9,
            short_reason="Подходит для backend-разработки.",
            model="qwen3:4b-instruct",
            prompt_version="preliminary-v1",
        ),
    )


def summary(**values):
    base = {
        "total": 1,
        "preliminary_pending": 0,
        "preliminary_running": 0,
        "preliminary_rejected": 0,
        "enrichment_pending": 0,
        "enrichment_running": 0,
        "enriched": 1,
        "processing_failed": 0,
    }
    base.update(values)
    return base


class FakeClient:
    def __init__(self, preliminary_items: list[dict], enrichment_items: list[dict] | None = None, *, active_preliminary=False) -> None:
        self.items = {"preliminary": [preliminary_items], "enrichment": [enrichment_items or []]}
        self.active_preliminary = active_preliminary
        self.claims: list[str] = []
        self.renewals: list[tuple[str, list[int]]] = []

    async def get_pipeline_run(self, _run_id: str):
        return {"config_snapshot": {"max_filter_items_override": 100, "max_enrich_items_override": 50}}

    async def get_processing_backlog(self, _run_id: str, **_kwargs):
        return {"summary": summary(preliminary_running=1 if self.active_preliminary else 0)}

    async def claim_processing_work(self, _run_id: str, payload: dict):
        stage = payload["stage"]
        self.claims.append(stage)
        queue = self.items[stage]
        return {"items": queue.pop(0) if queue else []}

    async def renew_processing_claims(self, _run_id: str, payload: dict):
        self.renewals.append((payload["stage"], payload["work_item_ids"]))
        return {"renewed_count": len(payload["work_item_ids"])}


@pytest.mark.anyio
@pytest.mark.parametrize("resume_kind", ["c2", "c3"])
async def test_resume_uses_persisted_side_work_policy(resume_kind):
    class SideClient(FakeClient):
        async def get_pipeline_run(self, _run_id):
            return {"profile_ids": ["side"], "config_snapshot": {"search_track": "side_work", "profile_ids": ["side"]}}

    class Registry:
        def get_profiles(self, ids):
            return [SimpleNamespace(search_track=SearchTrack.SIDE_WORK) for _ in ids]

    item = {"id": 1, "preview_snapshot": vacancy("123").model_dump(mode="json")}
    client = SideClient([item])
    outcomes = FakeOutcomePersistence()
    service_pipeline = pipeline(outcomes)
    selected = []
    from app.services.preliminary_filter import PreliminaryVacancyFilterService
    from tests.test_preliminary_filter_service import FakeOllamaClient
    ai = FakeOllamaClient([{"items": [{"item_id": 1, "decision": "keep_main", "score": 80, "short_reason": "Подходит"}]}])
    filtering = PreliminaryVacancyFilterService(ai, max_items=100, batch_size=10)
    service_pipeline.enrichment_service.collect_and_filter_service.filter_service = filtering
    def configure(track):
        selected.append(track)
        filtering.configure_search_track(track)
    service_pipeline.enrichment_service.configure_search_track = configure
    runner = WorkerPipelineResumeService(service_pipeline, client, worker_id=resume_kind, lease_seconds=60, profile_registry=Registry())
    result = await runner.resume("run-001")
    assert result.summary.resume_status == "completed"
    assert selected == ["side_work"]
    assert outcomes.persisted[0][0].assessment.prompt_version == "side-work-preliminary-v1"


@pytest.mark.anyio
@pytest.mark.parametrize("resume_kind", ["c2", "c3"])
async def test_resume_side_work_enrichment_uses_side_work_prompt(resume_kind):
    from app.services.preliminary_filter import PreliminaryVacancyFilterService
    from tests.test_preliminary_filter_service import FakeOllamaClient
    from tests.test_vacancy_enrichment_service import service, preliminary_result, filtered as enrichment_filtered, vacancy as enrichment_vacancy

    class SideClient(FakeClient):
        async def get_pipeline_run(self, _run_id):
            return {"profile_ids": ["side"], "config_snapshot": {"search_track": "side_work", "profile_ids": ["side"]}}

    class Registry:
        def get_profiles(self, ids):
            return [SimpleNamespace(search_track=SearchTrack.SIDE_WORK) for _ in ids]

    item = {"id": 1, "preview_snapshot": enrichment_vacancy("123").model_dump(mode="json"),
            "preliminary_outcome": {"outcome": "keep_main", "prompt_version": "side-work-preliminary-v1"}}
    client = SideClient([], [item])
    candidate = enrichment_filtered(enrichment_vacancy("123"), PreliminaryDecision.KEEP_MAIN)
    enrichment = service(preliminary_result([candidate]))
    preliminary_ai = FakeOllamaClient([])
    enrichment.collect_and_filter_service.filter_service = PreliminaryVacancyFilterService(preliminary_ai, max_items=100, batch_size=10)
    full_ai = FakeOllamaClient([{"items": [{"item_id": 1, "priority": "SP2", "score": 60, "short_reason": "Уточнить оплату", "missing_information": ["Оплата"]}]}])
    enrichment.semantic_service.ollama_client = full_ai
    enrichment.semantic_service.batch_size = 10
    persisted = []
    async def persist(run_id, items):
        persisted.extend(items)
        return {"stats": {"failed_count": 0}}
    service_pipeline = SimpleNamespace(enrichment_service=enrichment, preliminary_outcome_persistence_service=FakeOutcomePersistence(), _persist_in_batches=persist)
    runner = WorkerPipelineResumeService(service_pipeline, client, worker_id=resume_kind, lease_seconds=60, profile_registry=Registry())
    result = await runner.resume("run-001")
    assert result.summary.resume_status == "completed"
    assert persisted[0].priority.value == "SP2"
    assert persisted[0].semantic_assessment.prompt_version == "side-work-full-v1"


class CancelledFakeClient(FakeClient):
    async def get_pipeline_run(self, _run_id: str):
        return {"status": "cancelled", "config_snapshot": {}}


class FakeFilter:
    max_items = 100

    async def filter_vacancies(self, vacancies, **_kwargs):
        return SimpleNamespace(items=[filtered(item) for item in vacancies])


class FakeOutcomePersistence:
    def __init__(self) -> None:
        self.persisted: list[list[PreliminaryFilteredVacancy]] = []

    async def persist(self, _run_id: str, items):
        self.persisted.append(items)

    async def persist_enrichment_failures(self, _run_id: str, _items):
        return None


def pipeline(outcomes: FakeOutcomePersistence):
    enrichment = SimpleNamespace(
        max_items=50,
        collect_and_filter_service=SimpleNamespace(filter_service=FakeFilter()),
    )
    return SimpleNamespace(
        enrichment_service=enrichment,
        preliminary_outcome_persistence_service=outcomes,
        _persist_in_batches=lambda *_args: None,
    )


@pytest.mark.anyio
async def test_resume_reconstructs_cyrillic_preview_and_persists_pending_preliminary_work() -> None:
    item = {"id": 1, "preview_snapshot": vacancy("123").model_dump(mode="json")}
    client = FakeClient([item])
    outcomes = FakeOutcomePersistence()
    service = WorkerPipelineResumeService(pipeline(outcomes), client, worker_id="worker-a", lease_seconds=60)

    result = await service.resume("run-001")

    assert result.summary.resume_status == "completed"
    assert result.summary.resume_claimed_preliminary_count == 1
    assert result.summary.resume_processed_preliminary_count == 1
    assert outcomes.persisted[0][0].vacancy.responsibility_snippet == "Разрабатывать API и LLM-интеграции"
    assert outcomes.persisted[0][0].vacancy.provenance.first_query_variant_id == "python-main"
    assert client.renewals[0] == ("preliminary", [1])


@pytest.mark.anyio
async def test_resume_reports_active_foreign_lease_without_processing_it() -> None:
    client = FakeClient([], active_preliminary=True)
    service = WorkerPipelineResumeService(pipeline(FakeOutcomePersistence()), client, worker_id="worker-b", lease_seconds=60)

    result = await service.resume("run-001")

    assert result.summary.resume_status == "in_progress"
    assert result.error_code == "resume_in_progress"
    assert result.summary.resume_claimed_preliminary_count == 0


def test_resume_rebuilds_enrichment_candidate_from_persisted_outcome() -> None:
    item = {
        "preview_snapshot": vacancy("321").model_dump(mode="json"),
        "preliminary_outcome": {
            "outcome": "keep_main",
            "outcome_source": "ai",
            "score": 85,
            "confidence": 0.8,
            "summary": "Подходит.",
            "model": "qwen3:4b-instruct",
            "prompt_version": "preliminary-v1",
            "error_code": None,
        },
    }
    service = WorkerPipelineResumeService(pipeline(FakeOutcomePersistence()), FakeClient([]), worker_id="worker-a", lease_seconds=60)

    candidate = service._rebuild_candidate(item)

    assert candidate.assessment.decision == PreliminaryDecision.KEEP_MAIN
    assert candidate.vacancy.external_id == "321"
    assert candidate.query_variant_ids == ["python-main"]


@pytest.mark.anyio
async def test_cancelled_run_is_not_resumed() -> None:
    client = CancelledFakeClient([])
    service = WorkerPipelineResumeService(pipeline(FakeOutcomePersistence()), client, worker_id="worker-a", lease_seconds=60)

    result = await service.resume("run-cancelled")

    assert result.summary.resume_status == "cancelled"
    assert client.claims == []
