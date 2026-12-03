from datetime import datetime, timezone
from contextlib import asynccontextmanager

import pytest

from app.schemas.hh import HHVacancyDetails
from app.schemas.hh_collection import HHSearchCollectedVacancy, HHSearchVacancyProvenance, SearchProfileTrack
from app.schemas.preliminary_filter import (
    HHCollectAndPreliminaryFilterResult,
    HHCollectionStats,
    PreliminaryDecision,
    PreliminaryFilteredVacancy,
    PreliminaryFilterStats,
    PreliminaryFilterStatus,
    PreliminaryRecommendedTrack,
    PreliminaryVacancyAssessment,
)
from app.schemas.hh_collection import HHSearchCollectionResult, HHSearchCollectionStatus
from app.schemas.vacancy_enrichment import HHCollectFilterAndEnrichRequest
from app.services.vacancy_enrichment import HHCollectFilterAndEnrichService
from app.services.vacancy_feature_extraction import VacancyFeatureExtractionService
from app.services.vacancy_normalization import VacancyNormalizationService
from app.services.vacancy_scoring import VacancyScoringService
from app.services.vacancy_semantic_analysis import FullVacancySemanticAnalysisService


class FakeCollectAndFilterService:
    def __init__(self, result: HHCollectAndPreliminaryFilterResult) -> None:
        self.result = result
        self.requests = []

    async def collect(self, request):
        self.requests.append(request)
        vacancies = [item.vacancy for item in self.result.items]
        return HHSearchCollectionResult(
            status=self.result.collection_stats.status,
            configured_profile_count=self.result.collection_stats.requested_profile_count,
            requested_profile_count=self.result.collection_stats.requested_profile_count,
            processed_profile_count=self.result.collection_stats.requested_profile_count,
            skipped_profile_count=0,
            failed_profile_count=0,
            pages_requested=self.result.collection_stats.pages_requested,
            pages_succeeded=self.result.collection_stats.pages_succeeded,
            pages_failed=self.result.collection_stats.pages_failed,
            raw_vacancy_count=len(vacancies),
            unique_vacancy_count=len(vacancies),
            duplicate_count=0,
            vacancies=vacancies,
            profile_results=[],
            page_results=[],
        )

    def collection_stats(self, collection):
        return self.result.collection_stats

    async def filter_collection(self, collection, request):
        self.requests.append(request)
        return self.result


class FakeVacancyService:
    def __init__(self, failures: set[str] | None = None) -> None:
        self.failures = failures or set()
        self.urls: list[str] = []
        self.session_count = 0
        self.closed_session_count = 0

    @asynccontextmanager
    async def enrichment_session(self):
        self.session_count += 1
        try:
            yield self
        finally:
            self.closed_session_count += 1

    async def get_vacancy_details(self, url: str) -> HHVacancyDetails:
        self.urls.append(url)
        external_id = url.rstrip("/").split("/")[-1]
        if external_id in self.failures:
            raise RuntimeError("fetch failed")
        return HHVacancyDetails(
            external_id=external_id,
            url=f"https://hh.ru/vacancy/{external_id}",
            title=f"Python Backend Developer {external_id}",
            company="Test",
            salary_text="от 150 000 ₽ на руки",
            description="Remote Python FastAPI API PostgreSQL Docker integrations.",
            skills=["Python", "FastAPI", "PostgreSQL", "Docker"],
        )


class FakeSemanticService:
    def __init__(self, fallback: bool = False) -> None:
        self.fallback = fallback
        self.calls = []

    async def analyze(self, items):
        self.calls.append(items)
        from app.schemas.vacancy_enrichment import (
            FullVacancyResponsibilityLevel,
            FullVacancyRoleNature,
            FullVacancySemanticAssessment,
            FullVacancySemanticRisk,
            FullVacancyTargetTrack,
            FullVacancyTaskFit,
        )

        assessments = []
        for index, (vacancy, _) in enumerate(items, start=1):
            assessments.append(
                FullVacancySemanticAssessment(
                    source=vacancy.source,
                    external_id=vacancy.external_id,
                    item_id=index,
                    task_fit=FullVacancyTaskFit.POSSIBLE if self.fallback else FullVacancyTaskFit.STRONG,
                    target_track=FullVacancyTargetTrack.UNCLEAR if self.fallback else FullVacancyTargetTrack.PYTHON,
                    responsibility_level=FullVacancyResponsibilityLevel.UNCLEAR if self.fallback else FullVacancyResponsibilityLevel.SUITABLE,
                    role_nature=FullVacancyRoleNature.UNCLEAR if self.fallback else FullVacancyRoleNature.ENGINEERING,
                    semantic_risk=FullVacancySemanticRisk.MEDIUM if self.fallback else FullVacancySemanticRisk.NONE,
                    short_reason="Требуется ручная проверка." if self.fallback else "Подходит.",
                    model="qwen3:4b-instruct",
                    prompt_version="v1",
                    fallback_used=self.fallback,
                    error_code="semantic_ai_error" if self.fallback else None,
                )
            )
        return assessments, len(assessments) if self.fallback else 0


class FailingNormalizationService(VacancyNormalizationService):
    def normalize(self, search_vacancy, vacancy_details, collected_at=None):
        if search_vacancy.external_id == "3":
            raise RuntimeError("normalization failed")
        return super().normalize(search_vacancy, vacancy_details, collected_at)


class FailingFeatureExtractionService(VacancyFeatureExtractionService):
    def extract(self, vacancy):
        if vacancy.external_id == "1":
            raise RuntimeError("feature extraction failed")
        return super().extract(vacancy)


def vacancy(external_id: str) -> HHSearchCollectedVacancy:
    return HHSearchCollectedVacancy(
        external_id=external_id,
        url=f"https://hh.ru/vacancy/{external_id}",
        title=f"Python Backend Developer {external_id}",
        company="Test",
        location="Москва",
        is_remote=True,
        responsibility_snippet="Develop API",
        requirement_snippet="Python FastAPI",
        provenance=HHSearchVacancyProvenance(
            profile_ids=["python_expanded_search"],
            query_variant_ids=["python_backend"],
            tracks=[SearchProfileTrack.MAIN],
            first_profile_id="python_expanded_search",
            first_query_variant_id="python_backend",
            occurrence_count=1,
        ),
    )


def filtered(item: HHSearchCollectedVacancy, decision: PreliminaryDecision) -> PreliminaryFilteredVacancy:
    track = PreliminaryRecommendedTrack.PYTHON if decision == PreliminaryDecision.KEEP_MAIN else PreliminaryRecommendedTrack.UNCLEAR
    return PreliminaryFilteredVacancy(
        vacancy=item,
        profile_ids=item.provenance.profile_ids,
        query_variant_ids=item.provenance.query_variant_ids,
        tracks=[track.value for track in item.provenance.tracks],
        first_profile_id=item.provenance.first_profile_id,
        first_query_variant_id=item.provenance.first_query_variant_id,
        occurrence_count=item.provenance.occurrence_count,
        assessment=PreliminaryVacancyAssessment(
            source="hh",
            external_id=item.external_id,
            decision=decision,
            recommended_track=track,
            score=80,
            confidence=0.8,
            reason_codes=[],
            risk_codes=[],
            short_reason="Preliminary.",
            model="qwen3:4b-instruct",
            prompt_version="v4",
        ),
    )


def preliminary_result(items: list[PreliminaryFilteredVacancy]) -> HHCollectAndPreliminaryFilterResult:
    return HHCollectAndPreliminaryFilterResult(
        status=PreliminaryFilterStatus.SUCCEEDED,
        collection_stats=HHCollectionStats(
            status=HHSearchCollectionStatus.SUCCEEDED,
            requested_profile_count=1,
            pages_requested=1,
            pages_succeeded=1,
            pages_failed=0,
            raw_vacancy_count=len(items),
            unique_vacancy_count=len(items),
            duplicate_count=0,
        ),
        filter_stats=PreliminaryFilterStats(
            status=PreliminaryFilterStatus.SUCCEEDED,
            input_count=len(items),
            processed_count=len(items),
            keep_main_count=sum(1 for item in items if item.assessment.decision == PreliminaryDecision.KEEP_MAIN),
            keep_alt_count=sum(1 for item in items if item.assessment.decision == PreliminaryDecision.KEEP_ALT),
            uncertain_count=sum(1 for item in items if item.assessment.decision == PreliminaryDecision.UNCERTAIN),
            reject_count=sum(1 for item in items if item.assessment.decision == PreliminaryDecision.REJECT),
            fallback_count=0,
            failed_batch_count=0,
            model="qwen3:4b-instruct",
            prompt_version="v4",
            duration_ms=1,
        ),
        items=items,
        duration_ms=2,
    )


def service(
    result: HHCollectAndPreliminaryFilterResult,
    *,
    max_items: int = 30,
    fetch_failures: set[str] | None = None,
    semantic_fallback: bool = False,
    normalization_service: VacancyNormalizationService | None = None,
    feature_service: VacancyFeatureExtractionService | None = None,
) -> HHCollectFilterAndEnrichService:
    return HHCollectFilterAndEnrichService(
        collect_and_filter_service=FakeCollectAndFilterService(result),  # type: ignore[arg-type]
        vacancy_service=FakeVacancyService(fetch_failures),  # type: ignore[arg-type]
        normalization_service=normalization_service or VacancyNormalizationService(lambda: datetime(2026, 8, 10, tzinfo=timezone.utc)),
        feature_service=feature_service or VacancyFeatureExtractionService(),
        semantic_service=FakeSemanticService(semantic_fallback),  # type: ignore[arg-type]
        scoring_service=VacancyScoringService(),
        max_items=max_items,
    )


@pytest.mark.anyio
async def test_keep_main_keep_alt_and_uncertain_are_enriched_but_reject_is_skipped() -> None:
    items = [
        filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN),
        filtered(vacancy("2"), PreliminaryDecision.KEEP_ALT),
        filtered(vacancy("3"), PreliminaryDecision.UNCERTAIN),
        filtered(vacancy("4"), PreliminaryDecision.REJECT),
    ]

    result = await service(preliminary_result(items)).collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    assert result.enrichment_stats.enrich_candidate_count == 3
    assert result.enrichment_stats.enriched_count == 3
    assert {item.vacancy.external_id for item in result.items} == {"1", "2", "3"}


@pytest.mark.anyio
async def test_side_work_uncertain_is_selected_but_technical_failure_is_not() -> None:
    from unittest.mock import AsyncMock

    uncertain = filtered(vacancy("1"), PreliminaryDecision.UNCERTAIN)
    failed = filtered(vacancy("2"), PreliminaryDecision.UNCERTAIN)
    failed.assessment = failed.assessment.model_copy(update={"fallback_used": True, "error_code": "ollama_timeout"})
    enrichment = service(preliminary_result([uncertain, failed]))
    enrichment.search_track = "side_work"
    enrichment._enrich_candidates = AsyncMock(return_value=([], [], 0, 0, 0, 0))
    result = await enrichment.collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())
    selected = enrichment._enrich_candidates.await_args.args[0]
    assert [item.vacancy.external_id for item in selected] == ["1"]
    assert result.enrichment_stats.enrich_candidate_count == 1


@pytest.mark.anyio
async def test_fetch_failure_does_not_stop_run() -> None:
    items = [filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN), filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN)]

    result = await service(preliminary_result(items), fetch_failures={"1"}).collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    assert result.status == "succeeded"
    assert result.enrichment_stats.failed_fetch_count == 1
    assert result.enrichment_stats.enriched_count == 1
    assert result.errors[0].error_code == "full_fetch_failed"


@pytest.mark.anyio
async def test_normalization_failure_does_not_stop_run() -> None:
    items = [filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN), filtered(vacancy("3"), PreliminaryDecision.KEEP_MAIN)]

    result = await service(
        preliminary_result(items),
        normalization_service=FailingNormalizationService(lambda: datetime(2026, 8, 10, tzinfo=timezone.utc)),
    ).collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    assert result.status == "succeeded"
    assert result.enrichment_stats.failed_normalization_count == 1
    assert result.enrichment_stats.enriched_count == 1


@pytest.mark.anyio
async def test_feature_extraction_failure_does_not_stop_next_vacancy() -> None:
    items = [filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN), filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN)]

    result = await service(
        preliminary_result(items),
        feature_service=FailingFeatureExtractionService(),
    ).collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    assert result.status == "succeeded"
    assert result.enrichment_stats.enriched_count == 1
    assert result.items[0].vacancy.external_id == "2"
    assert result.errors[0].stage == "feature_extraction"
    assert result.errors[0].error_code == "feature_extraction_failed"


@pytest.mark.anyio
async def test_semantic_fallback_preserves_vacancy() -> None:
    items = [filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN)]

    result = await service(preliminary_result(items), semantic_fallback=True).collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    assert result.status == "succeeded"
    assert result.enrichment_stats.semantic_fallback_count == 1
    assert result.items[0].semantic_assessment.fallback_used is True
    assert result.items[0].priority in {"P2", "P3"}


@pytest.mark.anyio
async def test_enrichment_limit_is_a_chunk_size_and_covers_all_candidates() -> None:
    items = [
        filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN),
        filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN),
        filtered(vacancy("3"), PreliminaryDecision.KEEP_MAIN),
    ]

    result = await service(preliminary_result(items), max_items=2).collect_filter_and_enrich(
        HHCollectFilterAndEnrichRequest(max_enrich_items_override=10)
    )

    assert result.truncated is False
    assert result.unprocessed_count == 0
    assert result.enrichment_stats.enriched_count == 3
    assert result.enrichment_stats.enrich_candidate_count == 3
    assert result.status == "succeeded"


@pytest.mark.anyio
async def test_enrichment_reuses_one_browser_session_per_chunk_and_continues_after_fetch_failure() -> None:
    items = [
        filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN),
        filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN),
        filtered(vacancy("3"), PreliminaryDecision.KEEP_MAIN),
    ]
    enrichment_service = service(preliminary_result(items), max_items=2, fetch_failures={"2"})

    result = await enrichment_service.collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())
    vacancy_service = enrichment_service.vacancy_service

    assert result.enrichment_stats.enriched_count == 2
    assert result.enrichment_stats.failed_fetch_count == 1
    assert vacancy_service.urls == [
        "https://hh.ru/vacancy/1",
        "https://hh.ru/vacancy/2",
        "https://hh.ru/vacancy/3",
    ]
    assert vacancy_service.session_count == vacancy_service.closed_session_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("item_count", [50, 51, 150, 170])
async def test_enrichment_chunking_gives_every_candidate_a_terminal_outcome(item_count: int) -> None:
    items = [filtered(vacancy(str(index)), PreliminaryDecision.KEEP_MAIN) for index in range(item_count)]
    enrichment_service = service(preliminary_result(items), max_items=50)

    result = await enrichment_service.collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    stats = result.enrichment_stats
    assert stats.enrich_candidate_count == item_count
    assert stats.enriched_count + stats.terminal_failed_count == item_count
    assert result.unprocessed_count == 0
    assert len({item.vacancy.external_id for item in result.items}) == item_count


@pytest.mark.anyio
async def test_enrichment_callback_runs_once_per_outer_chunk_in_candidate_order() -> None:
    items = [filtered(vacancy(str(index)), PreliminaryDecision.KEEP_MAIN) for index in range(170)]
    enrichment_service = service(preliminary_result(items), max_items=50)
    persisted_chunks: list[list[str]] = []

    async def record_chunk(chunk, _chunk_index, _chunk_count) -> None:
        persisted_chunks.append([item.vacancy.external_id for item in chunk])

    await enrichment_service.collect_filter_and_enrich(HHCollectFilterAndEnrichRequest(), on_enriched_chunk=record_chunk)

    assert [len(chunk) for chunk in persisted_chunks] == [50, 50, 50, 20]
    assert [external_id for chunk in persisted_chunks for external_id in chunk] == [str(index) for index in range(170)]


@pytest.mark.anyio
async def test_enrichment_progress_uses_small_monotonic_terminal_batches_including_failures() -> None:
    items = [filtered(vacancy(str(index)), PreliminaryDecision.KEEP_MAIN) for index in range(15)]
    enrichment_service = service(preliminary_result(items), max_items=50, fetch_failures={"4"})
    progress: list[tuple[int, int]] = []

    async def record(current: int, total: int) -> None:
        progress.append((current, total))

    request = HHCollectFilterAndEnrichRequest()
    collection = await enrichment_service.collect_collection(request)
    result = await enrichment_service.filter_and_enrich_collection(
        collection,
        request,
        on_enrichment_progress=record,
    )

    assert progress == [(0, 15), (5, 15), (10, 15), (15, 15)]
    assert result.enrichment_stats.enriched_count == 14
    assert result.enrichment_stats.terminal_failed_count == 1


@pytest.mark.anyio
async def test_items_are_sorted_by_priority_and_score() -> None:
    items = [
        filtered(vacancy("1"), PreliminaryDecision.KEEP_MAIN),
        filtered(vacancy("2"), PreliminaryDecision.KEEP_MAIN),
    ]

    result = await service(preliminary_result(items)).collect_filter_and_enrich(HHCollectFilterAndEnrichRequest())

    assert [item.priority for item in result.items] == sorted(
        [item.priority for item in result.items],
        key=lambda value: {"P1": 0, "P2": 1, "ALT": 2, "P3": 3}[value],
    )
