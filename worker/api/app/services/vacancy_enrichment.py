import logging
import time
from collections.abc import Awaitable, Callable
from pydantic import ValidationError

from app.clients.ollama import (OllamaError, OllamaConnectionError, OllamaTimeoutError,
                                OllamaHTTPError, OllamaJSONError, OllamaEnvelopeError)

from app.core.config import Settings
from app.schemas.preliminary_filter import (
    HHCollectAndPreliminaryFilterRequest,
    HHCollectionStats,
    PreliminaryDecision,
    PreliminaryFilteredVacancy,
    PreliminaryFilterStats,
    PreliminaryFilterStatus,
)
from app.schemas.hh_collection import HHSearchCollectionResult
from app.schemas.vacancy_enrichment import (
    EnrichedVacancyAssessment,
    HHCollectFilterAndEnrichRequest,
    HHCollectFilterAndEnrichResult,
    VacancyEnrichmentError,
    VacancyEnrichmentStats,
    VacancyEnrichmentStatus,
    VacancyPriority,
    SideWorkSemanticAssessment,
    SideWorkScoreBreakdown,
)
from app.services.side_work_prompts import (
    SIDE_WORK_FULL_PROMPT_VERSION, SIDE_WORK_FULL_RESPONSE_SCHEMA,
    SideWorkFullModelItem, build_side_work_full_messages,
)
from app.services.hh_search_collection import HHSearchCollectionService
from app.services.hh_vacancy import HHVacancyService
from app.services.preliminary_filter import HHCollectAndPreliminaryFilterService, PreliminaryVacancyFilterService
from app.services.vacancy_feature_extraction import VacancyFeatureExtractionService
from app.services.vacancy_normalization import VacancyNormalizationService
from app.services.vacancy_scoring import VacancyScoringService
from app.services.vacancy_semantic_analysis import FullVacancySemanticAnalysisService

logger = logging.getLogger(__name__)

ENRICHED_PRIORITY_SORT_ORDER = {
    VacancyPriority.P1: 0,
    VacancyPriority.P2: 1,
    VacancyPriority.ALT: 2,
    VacancyPriority.P3: 3,
    VacancyPriority.SP1: 0,
    VacancyPriority.SP2: 1,
    VacancyPriority.SP3: 2,
}

# A small outer batch gives durable, visible progress on smoke-sized cohorts
# without introducing browser concurrency or changing per-vacancy decisions.
PROGRESS_ENRICHMENT_CHUNK_SIZE = 5


class HHCollectFilterAndEnrichService:
    def __init__(
        self,
        collect_and_filter_service: HHCollectAndPreliminaryFilterService,
        vacancy_service: HHVacancyService,
        normalization_service: VacancyNormalizationService,
        feature_service: VacancyFeatureExtractionService,
        semantic_service: FullVacancySemanticAnalysisService,
        scoring_service: VacancyScoringService,
        max_items: int,
    ) -> None:
        self.collect_and_filter_service = collect_and_filter_service
        self.vacancy_service = vacancy_service
        self.normalization_service = normalization_service
        self.feature_service = feature_service
        self.semantic_service = semantic_service
        self.scoring_service = scoring_service
        self.max_items = max_items
        self.search_track = "career"

    def configure_search_track(self, search_track: str) -> None:
        if search_track not in {"career", "side_work"}:
            raise ValueError("Invalid search track")
        self.collect_and_filter_service.filter_service.configure_search_track(search_track)
        self.search_track = search_track

    @classmethod
    def from_settings(cls, settings: Settings) -> "HHCollectFilterAndEnrichService":
        return cls(
            collect_and_filter_service=HHCollectAndPreliminaryFilterService(
                collection_service=HHSearchCollectionService.from_settings(settings),
                filter_service=PreliminaryVacancyFilterService.from_settings(settings),
            ),
            vacancy_service=HHVacancyService.from_settings(settings),
            normalization_service=VacancyNormalizationService(),
            feature_service=VacancyFeatureExtractionService(),
            semantic_service=FullVacancySemanticAnalysisService.from_settings(settings),
            scoring_service=VacancyScoringService(),
            max_items=settings.full_enrichment_max_items,
        )

    async def collect_filter_and_enrich(
        self,
        request: HHCollectFilterAndEnrichRequest,
        on_enriched_chunk: Callable[[list[EnrichedVacancyAssessment], int, int], Awaitable[None]] | None = None,
    ) -> HHCollectFilterAndEnrichResult:
        collection = await self.collect_collection(request)
        return await self.filter_and_enrich_collection(collection, request, on_enriched_chunk=on_enriched_chunk)

    async def collect_collection(
        self,
        request: HHCollectFilterAndEnrichRequest,
        on_profile_complete: Callable[[int, int, int], Awaitable[None]] | None = None,
    ) -> HHSearchCollectionResult:
        payload = HHCollectAndPreliminaryFilterRequest(
            profile_ids=request.profile_ids,
            max_pages_override=request.max_pages_override,
            max_filter_items_override=request.max_filter_items_override,
        )
        if on_profile_complete is None:
            return await self.collect_and_filter_service.collect(payload)
        return await self.collect_and_filter_service.collect(payload, on_profile_complete=on_profile_complete)

    def collection_stats(self, collection: HHSearchCollectionResult) -> HHCollectionStats:
        return self.collect_and_filter_service.collection_stats(collection)

    async def filter_and_enrich_collection(
        self,
        collection: HHSearchCollectionResult,
        request: HHCollectFilterAndEnrichRequest,
        on_enriched_chunk: Callable[[list[EnrichedVacancyAssessment], int, int], Awaitable[None]] | None = None,
        on_preliminary_complete: Callable[[list[PreliminaryFilteredVacancy]], Awaitable[None]] | None = None,
        on_preliminary_progress: Callable[[int, int], Awaitable[None]] | None = None,
        on_enrichment_failures: Callable[[list[tuple[PreliminaryFilteredVacancy, VacancyEnrichmentError]], int, int], Awaitable[None]] | None = None,
        on_enrichment_progress: Callable[[int, int], Awaitable[None]] | None = None,
        pipeline_run_id: str | None = None,
    ) -> HHCollectFilterAndEnrichResult:
        started_at = time.perf_counter()
        errors: list[VacancyEnrichmentError] = []
        logger.info("vacancy_enrichment_started")

        preliminary_kwargs = {}
        if on_preliminary_progress is not None:
            preliminary_kwargs["on_chunk_complete"] = on_preliminary_progress
        preliminary_result = await self.collect_and_filter_service.filter_collection(
            collection,
            HHCollectAndPreliminaryFilterRequest(
                profile_ids=request.profile_ids,
                max_pages_override=request.max_pages_override,
                max_filter_items_override=request.max_filter_items_override,
            ),
            **preliminary_kwargs,
        )
        collection_stats = preliminary_result.collection_stats
        filter_stats = preliminary_result.filter_stats

        if on_preliminary_complete is not None:
            await on_preliminary_complete(preliminary_result.items)

        if preliminary_result.status == PreliminaryFilterStatus.FAILED:
            return HHCollectFilterAndEnrichResult(
                status=VacancyEnrichmentStatus.FAILED,
                collection_stats=collection_stats,
                filter_stats=filter_stats,
                enrichment_stats=VacancyEnrichmentStats(
                    status=VacancyEnrichmentStatus.FAILED,
                    input_count=len(preliminary_result.items),
                    enrich_candidate_count=0,
                    enriched_count=0,
                    failed_fetch_count=0,
                    failed_normalization_count=0,
                    semantic_fallback_count=0,
                    p1_count=0,
                    p2_count=0,
                    p3_count=0,
                    alt_count=0,
                    duration_ms=self._duration_ms(started_at),
                ),
                items=[],
                errors=[
                    VacancyEnrichmentError(
                        stage="preliminary_filter",
                        error_code="preliminary_coverage_failed",
                        message="Preliminary processing did not reach a terminal outcome for the complete cohort",
                    )
                ],
                duration_ms=self._duration_ms(started_at),
            )

        candidates = [
            item
            for item in preliminary_result.items
            if not (self.search_track == "side_work" and item.assessment.fallback_used)
            if item.assessment.decision
            in {PreliminaryDecision.KEEP_MAIN, PreliminaryDecision.KEEP_ALT, PreliminaryDecision.UNCERTAIN}
        ]
        chunk_size = self._effective_limit(request.max_enrich_items_override)
        if on_enrichment_progress is not None:
            chunk_size = min(chunk_size, PROGRESS_ENRICHMENT_CHUNK_SIZE)
        chunks = [candidates[index : index + chunk_size] for index in range(0, len(candidates), chunk_size)]
        if on_enrichment_progress is not None:
            await on_enrichment_progress(0, len(candidates))
        enriched_items: list[EnrichedVacancyAssessment] = []
        failed_fetch_count = 0
        failed_normalization_count = 0
        failed_feature_extraction_count = 0
        semantic_fallback_count = 0
        for chunk_index, chunk in enumerate(chunks, start=1):
            chunk_started_at = time.perf_counter()
            logger.info(
                "vacancy_enrichment_chunk_started pipeline_run_id=%s chunk_index=%s chunk_count=%s chunk_size=%s",
                pipeline_run_id,
                chunk_index,
                len(chunks),
                len(chunk),
            )
            chunk_result = await self._enrich_candidates(
                chunk,
                item_index_offset=(chunk_index - 1) * chunk_size,
                pipeline_run_id=pipeline_run_id,
            )
            enriched_items.extend(chunk_result[0])
            errors.extend(chunk_result[1])
            failed_fetch_count += chunk_result[2]
            failed_normalization_count += chunk_result[3]
            failed_feature_extraction_count += chunk_result[4]
            semantic_fallback_count += chunk_result[5]
            if on_enrichment_failures is not None:
                failed_items = [
                    (chunk[error.item_index - (chunk_index - 1) * chunk_size], error)
                    for error in chunk_result[1]
                    if error.item_index is not None and (chunk_index - 1) * chunk_size <= error.item_index < (chunk_index - 1) * chunk_size + len(chunk)
                ]
                if failed_items:
                    await on_enrichment_failures(failed_items, chunk_index, len(chunks))
            if chunk_result[0] and on_enriched_chunk is not None:
                await on_enriched_chunk(chunk_result[0], chunk_index, len(chunks))
            if on_enrichment_progress is not None:
                await on_enrichment_progress(min(chunk_index * chunk_size, len(candidates)), len(candidates))
            logger.info(
                "vacancy_enrichment_chunk_completed pipeline_run_id=%s chunk_index=%s chunk_count=%s chunk_size=%s duration_ms=%s",
                pipeline_run_id,
                chunk_index,
                len(chunks),
                len(chunk),
                self._duration_ms(chunk_started_at),
            )

        sorted_items = self._sort_items(enriched_items)
        status = self._status(
            input_count=len(candidates),
            enriched_count=len(sorted_items),
            errors=errors,
        )
        terminal_failed_count = (failed_fetch_count + failed_normalization_count + failed_feature_extraction_count
                                 + sum(error.stage == "semantic_analysis" for error in errors))
        stats = VacancyEnrichmentStats(
            status=status,
            input_count=len(preliminary_result.items),
            enrich_candidate_count=len(candidates),
            enriched_count=len(sorted_items),
            failed_fetch_count=failed_fetch_count,
            failed_normalization_count=failed_normalization_count,
            failed_feature_extraction_count=failed_feature_extraction_count,
            terminal_failed_count=terminal_failed_count,
            semantic_fallback_count=semantic_fallback_count,
            p1_count=self._priority_count(sorted_items, VacancyPriority.P1),
            p2_count=self._priority_count(sorted_items, VacancyPriority.P2),
            p3_count=self._priority_count(sorted_items, VacancyPriority.P3),
            alt_count=self._priority_count(sorted_items, VacancyPriority.ALT),
            duration_ms=self._duration_ms(started_at),
        )
        logger.info(
            "vacancy_enrichment_completed status=%s input_count=%s enriched_count=%s failed_fetch_count=%s "
            "failed_normalization_count=%s failed_feature_extraction_count=%s semantic_fallback_count=%s "
            "p1_count=%s p2_count=%s alt_count=%s p3_count=%s duration_ms=%s",
            status.value,
            stats.input_count,
            stats.enriched_count,
            failed_fetch_count,
            failed_normalization_count,
            failed_feature_extraction_count,
            semantic_fallback_count,
            stats.p1_count,
            stats.p2_count,
            stats.alt_count,
            stats.p3_count,
            stats.duration_ms,
        )
        return HHCollectFilterAndEnrichResult(
            status=status,
            collection_stats=collection_stats,
            filter_stats=filter_stats,
            enrichment_stats=stats,
            items=sorted_items,
            truncated=False,
            unprocessed_count=0,
            errors=errors,
            duration_ms=self._duration_ms(started_at),
        )

    async def _enrich_candidates(
        self,
        candidates,
        *,
        item_index_offset: int,
        pipeline_run_id: str | None = None,
    ) -> tuple[list[EnrichedVacancyAssessment], list[VacancyEnrichmentError], int, int, int, int]:
        errors: list[VacancyEnrichmentError] = []
        prepared = []
        failed_fetch_count = 0
        failed_normalization_count = 0
        failed_feature_extraction_count = 0
        async with self.vacancy_service.enrichment_session() as vacancy_session:
            for local_index, item in enumerate(candidates):
                item_index = item_index_offset + local_index
                fetch_started_at = time.perf_counter()
                logger.info(
                    "full_vacancy_fetch_started pipeline_run_id=%s external_id=%s item_index=%s transport=authenticated_browser",
                    pipeline_run_id,
                    item.vacancy.external_id,
                    item_index,
                )
                try:
                    details = await vacancy_session.get_vacancy_details(item.vacancy.url)
                    logger.info(
                        "full_vacancy_fetch_succeeded pipeline_run_id=%s external_id=%s item_index=%s "
                        "transport=authenticated_browser duration_ms=%s",
                        pipeline_run_id,
                        item.vacancy.external_id,
                        item_index,
                        self._duration_ms(fetch_started_at),
                    )
                except Exception as exc:
                    failed_fetch_count += 1
                    logger.warning(
                        "full_vacancy_fetch_failed pipeline_run_id=%s external_id=%s item_index=%s "
                        "transport=authenticated_browser error_code=%s duration_ms=%s",
                        pipeline_run_id,
                        item.vacancy.external_id,
                        item_index,
                        getattr(exc, "error_code", "full_fetch_failed"),
                        self._duration_ms(fetch_started_at),
                    )
                    errors.append(
                        VacancyEnrichmentError(
                            stage="full_fetch",
                            error_code="full_fetch_failed",
                            message="Full vacancy fetch failed; item was skipped from enrichment",
                            item_index=item_index,
                        )
                    )
                    continue

                try:
                    normalized = self.normalization_service.normalize(search_vacancy=item.vacancy, vacancy_details=details)
                    logger.info("vacancy_normalization_succeeded item_index=%s", item_index)
                except Exception:
                    failed_normalization_count += 1
                    logger.warning(
                        "vacancy_normalization_failed item_index=%s error_code=normalization_failed",
                        item_index,
                    )
                    errors.append(
                        VacancyEnrichmentError(
                            stage="normalization",
                            error_code="normalization_failed",
                            message="Vacancy normalization failed; item was skipped from enrichment",
                            item_index=item_index,
                        )
                    )
                    continue

                try:
                    features = self.feature_service.extract(normalized)
                except Exception:
                    failed_feature_extraction_count += 1
                    logger.warning(
                        "vacancy_feature_extraction_failed item_index=%s error_code=feature_extraction_failed",
                        item_index,
                    )
                    errors.append(
                        VacancyEnrichmentError(
                            stage="feature_extraction",
                            error_code="feature_extraction_failed",
                            message="Vacancy deterministic feature extraction failed; item was skipped from enrichment",
                            item_index=item_index,
                        )
                    )
                    continue
                logger.info(
                    "vacancy_feature_extraction_succeeded item_index=%s hard_blocker_count=%s risk_count=%s",
                    item_index,
                    len(features.hard_blockers),
                    len(features.deterministic_risks),
                )
                prepared.append((item_index, item, normalized, features))

        if self.search_track == "side_work":
            side_items, side_errors = await self._enrich_side_work(prepared, pipeline_run_id=pipeline_run_id)
            return (side_items, errors + side_errors, failed_fetch_count, failed_normalization_count,
                    failed_feature_extraction_count, 0)

        semantic_inputs = [(normalized, features) for _, _, normalized, features in prepared]
        semantic_assessments, semantic_fallback_count = await self.semantic_service.analyze(semantic_inputs) if semantic_inputs else ([], 0)
        enriched_items: list[EnrichedVacancyAssessment] = []
        for (item_index, item, normalized, features), semantic in zip(prepared, semantic_assessments, strict=True):
            final_score, priority, breakdown, hard_blockers, risks = self.scoring_service.score(features, semantic)
            logger.info(
                "vacancy_scoring_completed item_index=%s priority=%s final_score=%s hard_blocker_count=%s risk_count=%s",
                item_index,
                priority.value,
                final_score,
                len(hard_blockers),
                len(risks),
            )
            enriched_items.append(
                EnrichedVacancyAssessment(
                    vacancy=normalized,
                    profile_ids=item.profile_ids,
                    query_variant_ids=item.query_variant_ids,
                    tracks=item.tracks,
                    first_profile_id=item.first_profile_id,
                    first_query_variant_id=item.first_query_variant_id,
                    occurrence_count=item.occurrence_count,
                    preliminary_assessment=item.assessment,
                    deterministic_features=features,
                    semantic_assessment=semantic,
                    final_score=final_score,
                    score_breakdown=breakdown,
                    priority=priority,
                    hard_blockers=hard_blockers,
                    risks=risks,
                    fallback_used=semantic.fallback_used,
                    error_code=semantic.error_code,
                )
            )

        return (
            enriched_items,
            errors,
            failed_fetch_count,
            failed_normalization_count,
            failed_feature_extraction_count,
            semantic_fallback_count,
        )

    async def _enrich_side_work(self, prepared, *, pipeline_run_id: str | None = None, _identity_retry: bool = False):
        enriched = []
        errors = []
        batch_size = 1 if _identity_retry else self.semantic_service.batch_size

        def fail(entry, category: str, code: str, indicator: str) -> None:
            item_index, _, vacancy, _ = entry
            logger.warning(
                "side_work_analysis_failed run_id=%s external_id=%s stage=semantic_analysis category=%s indicator=%s",
                pipeline_run_id, vacancy.external_id, category, indicator,
            )
            errors.append(VacancyEnrichmentError(stage="semantic_analysis", error_code=code,
                message=f"Side Work AI {category} error ({indicator})", item_index=item_index))

        for start in range(0, len(prepared), batch_size):
            batch = prepared[start:start + batch_size]
            raw = None
            failure = None
            for attempt in range(2):
                try:
                    raw = await self.semantic_service.ollama_client.chat(
                        messages=build_side_work_full_messages([(entry[2], entry[3]) for entry in batch]),
                        response_format=SIDE_WORK_FULL_RESPONSE_SCHEMA,
                    )
                    break
                except (OllamaTimeoutError, OllamaConnectionError) as exc:
                    failure = ("provider", "side_work_ai_provider_error", type(exc).__name__)
                    if attempt == 0:
                        logger.warning("side_work_analysis_retry run_id=%s stage=semantic_analysis category=provider indicator=%s", pipeline_run_id, type(exc).__name__)
                        continue
                except OllamaHTTPError as exc:
                    failure = ("provider", "side_work_ai_provider_error", f"http_{exc.status_code}")
                    if attempt == 0 and (exc.status_code == 429 or exc.status_code >= 500):
                        logger.warning("side_work_analysis_retry run_id=%s stage=semantic_analysis category=provider indicator=http_%s", pipeline_run_id, exc.status_code)
                        continue
                except OllamaJSONError:
                    failure = ("parsing", "side_work_ai_parsing_error", "invalid_json")
                except OllamaEnvelopeError:
                    failure = ("parsing", "side_work_ai_parsing_error", "invalid_envelope")
                except OllamaError:
                    failure = ("provider", "side_work_ai_provider_error", "ollama_error")
                except (ValueError, TypeError) as exc:
                    failure = ("unexpected", "side_work_ai_response_error", type(exc).__name__)
                break
            if raw is None:
                for entry in batch:
                    fail(entry, *(failure or ("parsing", "side_work_ai_parsing_error", "empty_response")))
                continue
            raw_items = raw.get("items") if isinstance(raw, dict) else None
            if not isinstance(raw_items, list):
                for entry in batch:
                    fail(entry, "parsing", "side_work_ai_parsing_error", "items_not_array")
                continue
            by_id = {}
            invalid = {}
            unknown_count = 0
            for raw_item in raw_items:
                item_id = raw_item.get("item_id") if isinstance(raw_item, dict) else None
                if type(item_id) is not int or not 1 <= item_id <= len(batch):
                    unknown_count += 1
                    continue
                if item_id in by_id or item_id in invalid:
                    by_id.pop(item_id, None)
                    invalid[item_id] = "duplicate_item_id"
                    continue
                try:
                    by_id[item_id] = SideWorkFullModelItem.model_validate(raw_item)
                except ValidationError as exc:
                    first = exc.errors(include_input=False, include_url=False)[0]
                    field = first.get("loc", ("item",))[0]
                    field = field if field in {"priority", "score", "short_reason", "missing_information", "item_id"} else "item"
                    kind = first.get("type", "invalid")
                    kind = kind if kind in {"missing", "enum", "int_type", "int_parsing", "string_type", "list_type", "extra_forbidden", "greater_than_equal", "less_than_equal", "string_too_short", "string_too_long"} else "invalid"
                    invalid[item_id] = f"{field}_{kind}"
            missing_count = sum(item_id not in by_id and item_id not in invalid for item_id in range(1, len(batch) + 1))
            duplicate_count = sum(reason == "duplicate_item_id" for reason in invalid.values())
            if unknown_count or duplicate_count or missing_count:
                logger.warning(
                    "side_work_identity_violation run_id=%s stage=semantic_analysis batch_size=%s unique_ids=%s duplicate_ids=%s missing_ids=%s unknown_ids=%s retry=%s",
                    pipeline_run_id, len(batch), len(by_id) + len(invalid), duplicate_count, missing_count, unknown_count, _identity_retry,
                )
            retry_entries = []
            for item_id, (item_index, item, vacancy, features) in enumerate(batch, start=1):
                result = by_id.get(item_id)
                if result is None:
                    indicator = invalid.get(item_id, "missing_item")
                    if not _identity_retry and indicator in {"duplicate_item_id", "missing_item"}:
                        retry_entries.append(batch[item_id - 1])
                    else:
                        fail(batch[item_id - 1], "validation", "side_work_ai_contract_error", indicator)
                    continue
                semantic = SideWorkSemanticAssessment(
                    source=vacancy.source, external_id=vacancy.external_id, item_id=item_id,
                    priority=VacancyPriority(result.priority.value), score=result.score,
                    short_reason=result.short_reason, missing_information=result.missing_information,
                    model=self.semantic_service.ollama_client.model, prompt_version=SIDE_WORK_FULL_PROMPT_VERSION,
                )
                enriched.append(EnrichedVacancyAssessment(
                    vacancy=vacancy, profile_ids=item.profile_ids, query_variant_ids=item.query_variant_ids,
                    tracks=item.tracks, first_profile_id=item.first_profile_id,
                    first_query_variant_id=item.first_query_variant_id, occurrence_count=item.occurrence_count,
                    preliminary_assessment=item.assessment, deterministic_features=features,
                    semantic_assessment=semantic, final_score=result.score,
                    score_breakdown=SideWorkScoreBreakdown(assessment_score=result.score),
                    priority=VacancyPriority(result.priority.value), hard_blockers=[], risks=[],
                ))
            if retry_entries:
                retried, retry_errors = await self._enrich_side_work(retry_entries, pipeline_run_id=pipeline_run_id, _identity_retry=True)
                enriched.extend(retried)
                errors.extend(retry_errors)
        return enriched, errors

    def _effective_limit(self, override: int | None) -> int:
        if override is None:
            return self.max_items
        return min(self.max_items, override)

    @staticmethod
    def _sort_items(items: list[EnrichedVacancyAssessment]) -> list[EnrichedVacancyAssessment]:
        indexed = list(enumerate(items))
        indexed.sort(key=lambda pair: (ENRICHED_PRIORITY_SORT_ORDER[pair[1].priority], -pair[1].final_score, pair[0]))
        return [item for _, item in indexed]

    @staticmethod
    def _priority_count(items: list[EnrichedVacancyAssessment], priority: VacancyPriority) -> int:
        return sum(1 for item in items if item.priority == priority)

    @staticmethod
    def _status(
        *,
        input_count: int,
        enriched_count: int,
        errors: list[VacancyEnrichmentError],
    ) -> VacancyEnrichmentStatus:
        if input_count > 0 and enriched_count == 0:
            return VacancyEnrichmentStatus.FAILED
        return VacancyEnrichmentStatus.SUCCEEDED

    @staticmethod
    def _duration_ms(started_at: float) -> int:
        return round((time.perf_counter() - started_at) * 1000)
