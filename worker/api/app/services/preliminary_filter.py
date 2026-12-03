import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from app.clients.ollama import OllamaClient, OllamaError, OllamaHTTPError, OllamaResponseError
from app.core.config import Settings
from app.schemas.hh_collection import (
    HHSearchCollectedVacancy,
    HHSearchCollectionRequest,
    HHSearchCollectionResult,
    HHSearchCollectionStatus,
)
from app.schemas.preliminary_filter import (
    HHCollectAndPreliminaryFilterRequest,
    HHCollectAndPreliminaryFilterResult,
    HHCollectionStats,
    PreliminaryDecision,
    PreliminaryFilteredVacancy,
    PreliminaryFilterBatchResult,
    PreliminaryFilterError,
    PreliminaryFilterStats,
    PreliminaryFilterStatus,
    PreliminaryRecommendedTrack,
    PreliminaryVacancyAssessment,
)
from app.services.hh_search_collection import HHSearchCollectionService
from app.services.preliminary_filter_prompt import (
    PRELIMINARY_VACANCY_FILTER_PROMPT_VERSION,
    PRELIMINARY_VACANCY_FILTER_RESPONSE_SCHEMA,
    build_preliminary_filter_messages,
)
from app.services.preliminary_filter_safety import apply_preliminary_safety_overrides
from app.services.preliminary_role_policy import evaluate_preliminary_role_policy
from app.services.side_work_preliminary_policy import exclusion as side_work_exclusion
from app.services.side_work_prompts import (
    SIDE_WORK_PRELIMINARY_PROMPT_VERSION,
    SIDE_WORK_PRELIMINARY_RESPONSE_SCHEMA,
    build_side_work_preliminary_messages,
)

logger = logging.getLogger(__name__)

DECISION_SORT_ORDER = {
    PreliminaryDecision.KEEP_MAIN: 0,
    PreliminaryDecision.KEEP_ALT: 1,
    PreliminaryDecision.UNCERTAIN: 2,
    PreliminaryDecision.REJECT: 3,
}


class PreliminaryFilterInputTooLargeError(Exception):
    pass


class PreliminaryFilterResponseValidationError(OllamaResponseError):
    def __init__(self, message: str, diagnostics: "_BatchValidationDiagnostics") -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


class _ModelAssessmentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: int = Field(ge=1)
    decision: PreliminaryDecision
    recommended_track: PreliminaryRecommendedTrack
    score: int = Field(ge=0, le=100)
    short_reason: str = Field(min_length=1, max_length=300)


class _SideWorkModelAssessmentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: StrictInt = Field(ge=1)
    decision: PreliminaryDecision
    score: int = Field(ge=0, le=100)
    short_reason: str = Field(min_length=1, max_length=300)


class _BatchValidationDiagnostics(BaseModel):
    json_parse_status: str = "ok"
    expected_item_count: int
    returned_item_count: int = 0
    validation_error_type: str | None = None
    invalid_field_name: str | None = None
    invalid_enum_value_category: str | None = None
    unknown_reason_code_count: int = 0
    unknown_risk_code_count: int = 0
    missing_item_count: int = 0
    extra_item_count: int = 0
    duplicate_item_count: int = 0


class PreliminaryVacancyFilterService:
    def __init__(
        self,
        ollama_client: OllamaClient,
        max_items: int,
        batch_size: int,
    ) -> None:
        self.ollama_client = ollama_client
        self.max_items = max_items
        self.batch_size = batch_size
        self.prompt_version = PRELIMINARY_VACANCY_FILTER_PROMPT_VERSION
        self.search_track = "career"

    def configure_search_track(self, search_track: str) -> None:
        if search_track not in {"career", "side_work"}:
            raise ValueError("Invalid search track")
        self.search_track = search_track
        self.prompt_version = (
            SIDE_WORK_PRELIMINARY_PROMPT_VERSION if search_track == "side_work"
            else PRELIMINARY_VACANCY_FILTER_PROMPT_VERSION
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> "PreliminaryVacancyFilterService":
        return cls(
            ollama_client=OllamaClient(
                base_url=settings.ollama_base_url,
                model=settings.ollama_model,
                timeout_seconds=settings.ollama_request_timeout_seconds,
                keep_alive=settings.ollama_keep_alive,
            ),
            max_items=settings.preliminary_filter_max_items,
            batch_size=settings.preliminary_filter_batch_size,
        )

    async def filter_vacancies(
        self,
        vacancies: list[HHSearchCollectedVacancy],
        max_items_override: int | None = None,
    ) -> PreliminaryFilterBatchResult:
        started_at = time.perf_counter()
        limit = self._effective_limit(max_items_override)
        if len(vacancies) > limit:
            raise PreliminaryFilterInputTooLargeError("Preliminary filter input is too large")

        logger.info(
            "preliminary_filter_started input_count=%s model=%s prompt_version=%s batch_size=%s",
            len(vacancies),
            self.ollama_client.model,
            self.prompt_version,
            self.batch_size,
        )

        items: list[PreliminaryFilteredVacancy] = []
        errors: list[PreliminaryFilterError] = []
        failed_batch_count = 0
        fallback_count = 0
        override_count = 0

        model_candidates: list[HHSearchCollectedVacancy] = []
        for vacancy in vacancies:
            if self.search_track == "side_work":
                risk = side_work_exclusion(vacancy)
                if risk:
                    assessment = self._role_policy_reject_assessment(vacancy, risk).model_copy(update={
                        "short_reason": "Краткая карточка явно содержит несовместимые условия подработки.",
                    })
                    items.append(self._wrap(vacancy, assessment))
                    override_count += 1
                else:
                    model_candidates.append(vacancy)
                continue
            role_policy = evaluate_preliminary_role_policy(vacancy)
            if not role_policy.should_reject:
                model_candidates.append(vacancy)
                continue

            logger.info(
                "preliminary_role_policy_rejected stage=pre_llm role_family=%s "
                "technical_protection_detected=%s final_decision=reject",
                role_policy.role_family,
                role_policy.technical_protection_detected,
            )
            items.append(self._wrap(vacancy, self._role_policy_reject_assessment(vacancy, role_policy.risk_code)))
            override_count += 1

        for batch_index, batch in enumerate(self._batches(model_candidates)):
            logger.info(
                "preliminary_filter_batch_started batch_index=%s batch_size=%s model=%s prompt_version=%s",
                batch_index,
                len(batch),
                self.ollama_client.model,
                self.prompt_version,
            )
            try:
                if self.search_track == "side_work":
                    batch_items, batch_errors, batch_fallback_count, batch_override_count = await self._process_side_work_batch(batch_index, batch)
                else:
                    batch_items, batch_errors, batch_fallback_count, batch_override_count = await self._process_batch(batch_index, batch)
            except OllamaError as exc:
                failed_batch_count += 1
                error_code = self._error_code(exc)
                diagnostics = self._diagnostics_from_exception(exc, len(batch))
                errors.append(
                    PreliminaryFilterError(
                        batch_index=batch_index,
                        error_code=error_code,
                        message="Local AI batch failed; uncertain fallback was applied",
                        **self._diagnostic_error_fields(diagnostics),
                    )
                )
                batch_items = [
                    self._wrap(vacancy, self._fallback_assessment(vacancy, error_code))
                    for vacancy in batch
                ]
                batch_errors = []
                batch_fallback_count = len(batch)
                batch_override_count = 0
                logger.warning(
                    "preliminary_filter_batch_failed batch_index=%s batch_size=%s model=%s prompt_version=%s "
                    "error_code=%s json_parse_status=%s expected_item_count=%s returned_item_count=%s "
                    "validation_error_type=%s invalid_field_name=%s invalid_enum_value_category=%s "
                    "unknown_reason_code_count=%s unknown_risk_code_count=%s missing_item_count=%s "
                    "extra_item_count=%s duplicate_item_count=%s",
                    batch_index,
                    len(batch),
                    self.ollama_client.model,
                    self.prompt_version,
                    error_code,
                    diagnostics.json_parse_status,
                    diagnostics.expected_item_count,
                    diagnostics.returned_item_count,
                    diagnostics.validation_error_type,
                    diagnostics.invalid_field_name,
                    diagnostics.invalid_enum_value_category,
                    diagnostics.unknown_reason_code_count,
                    diagnostics.unknown_risk_code_count,
                    diagnostics.missing_item_count,
                    diagnostics.extra_item_count,
                    diagnostics.duplicate_item_count,
                )

            items.extend(batch_items)
            errors.extend(batch_errors)
            fallback_count += batch_fallback_count
            override_count += batch_override_count
            logger.info(
                "preliminary_filter_batch_succeeded batch_index=%s batch_size=%s fallback_count=%s",
                batch_index,
                len(batch),
                batch_fallback_count,
            )

        sorted_items = self._sort_items(items)
        result = PreliminaryFilterBatchResult(
            status=self._status(vacancies, fallback_count, failed_batch_count, errors),
            input_count=len(vacancies),
            processed_count=len(sorted_items),
            keep_main_count=self._decision_count(sorted_items, PreliminaryDecision.KEEP_MAIN),
            keep_alt_count=self._decision_count(sorted_items, PreliminaryDecision.KEEP_ALT),
            uncertain_count=sum(1 for item in sorted_items if item.assessment.decision == PreliminaryDecision.UNCERTAIN and (self.search_track != "side_work" or not item.assessment.fallback_used)),
            reject_count=self._decision_count(sorted_items, PreliminaryDecision.REJECT),
            fallback_count=fallback_count,
            failed_batch_count=failed_batch_count,
            model=self.ollama_client.model,
            prompt_version=self.prompt_version,
            duration_ms=self._duration_ms(started_at),
            items=sorted_items,
            errors=errors,
        )
        logger.info(
            "preliminary_filter_completed input_count=%s keep_main_count=%s keep_alt_count=%s uncertain_count=%s "
            "reject_count=%s fallback_count=%s override_count=%s status=%s duration_ms=%s",
            result.input_count,
            result.keep_main_count,
            result.keep_alt_count,
            result.uncertain_count,
            result.reject_count,
            result.fallback_count,
            override_count,
            result.status.value,
            result.duration_ms,
        )
        return result

    async def _process_side_work_batch(self, batch_index: int, batch: list[HHSearchCollectedVacancy]):
        """Retry only ambiguous or failed entries, once each, using singleton IDs."""
        try:
            items, errors, _, overrides = await self._process_batch(batch_index, batch)
        except OllamaHTTPError as exc:
            if exc.status_code not in {408, 429} and exc.status_code < 500:
                code = self._side_work_error_code(exc)
                return [self._wrap(vacancy, self._fallback_assessment(vacancy, code)) for vacancy in batch], [], len(batch), 0
            items, errors, overrides = [], [], 0
        except OllamaError:
            items, errors, overrides = [], [], 0
        by_external_id = {item.vacancy.external_id: item for item in items if not item.assessment.fallback_used}
        final = []
        for vacancy in batch:
            item = by_external_id.get(vacancy.external_id)
            if item is None:
                try:
                    retry, retry_errors, _, _ = await self._process_batch(batch_index, [vacancy])
                    errors.extend(retry_errors)
                    item = retry[0]
                except OllamaError as exc:
                    item = self._wrap(vacancy, self._fallback_assessment(vacancy, self._side_work_error_code(exc)))
            final.append(item)
        return final, errors, sum(item.assessment.fallback_used for item in final), overrides

    async def _process_batch(
        self,
        batch_index: int,
        batch: list[HHSearchCollectedVacancy],
    ) -> tuple[list[PreliminaryFilteredVacancy], list[PreliminaryFilterError], int, int]:
        side_work = self.search_track == "side_work"
        raw_result = await self.ollama_client.chat(
            messages=build_side_work_preliminary_messages(batch) if side_work else build_preliminary_filter_messages(batch),
            response_format=SIDE_WORK_PRELIMINARY_RESPONSE_SCHEMA if side_work else PRELIMINARY_VACANCY_FILTER_RESPONSE_SCHEMA,
        )
        diagnostics = _BatchValidationDiagnostics(expected_item_count=len(batch))
        raw_items = self._extract_model_items(raw_result, diagnostics)
        if side_work and len(batch) == 1 and (len(raw_items) != 1 or not isinstance(raw_items[0], dict) or type(raw_items[0].get("item_id")) is not int or raw_items[0]["item_id"] != 1):
            raise PreliminaryFilterResponseValidationError("Invalid singleton item identifier", diagnostics)
        batch_by_item_id = {item_id: vacancy for item_id, vacancy in enumerate(batch, start=1)}
        seen: set[int] = set()
        errors: list[PreliminaryFilterError] = []
        result_by_item_id: dict[int, PreliminaryVacancyAssessment] = {}
        duplicate_ids = set()
        if side_work:
            raw_ids = [item.get("item_id") for item in raw_items if isinstance(item, dict) and type(item.get("item_id")) is int]
            duplicate_ids = {item_id for item_id in raw_ids if raw_ids.count(item_id) > 1}

        for raw_item in raw_items:
            model_item, item_errors = self._parse_model_item(batch_index, raw_item, diagnostics)
            errors.extend(item_errors)
            if model_item is None:
                continue
            if side_work and model_item.item_id in duplicate_ids:
                continue
            if model_item.item_id not in batch_by_item_id:
                diagnostics.extra_item_count += 1
                errors.append(
                    PreliminaryFilterError(
                        batch_index=batch_index,
                        error_code="unexpected_model_item",
                        message="Local AI returned an item outside the requested batch",
                        **self._diagnostic_error_fields(diagnostics, validation_error_type="extra_item"),
                    )
                )
                continue
            if model_item.item_id in seen:
                diagnostics.duplicate_item_count += 1
                errors.append(
                    PreliminaryFilterError(
                        batch_index=batch_index,
                        error_code="duplicate_model_item",
                        message="Local AI returned a duplicate item",
                        **self._diagnostic_error_fields(diagnostics, validation_error_type="duplicate_item"),
                    )
                )
                continue
            seen.add(model_item.item_id)
            vacancy = batch_by_item_id[model_item.item_id]
            result_by_item_id[model_item.item_id] = PreliminaryVacancyAssessment(
                source=vacancy.source,
                external_id=vacancy.external_id,
                decision=model_item.decision,
                recommended_track=model_item.recommended_track,
                score=model_item.score,
                confidence=0.0,
                reason_codes=[],
                risk_codes=[],
                short_reason=model_item.short_reason,
                model=self.ollama_client.model,
                prompt_version=self.prompt_version,
            )

        wrapped: list[PreliminaryFilteredVacancy] = []
        fallback_count = 0
        override_count = 0
        for item_id, vacancy in batch_by_item_id.items():
            assessment = result_by_item_id.get(item_id)
            if assessment is None:
                diagnostics.missing_item_count += 1
                fallback_count += 1
                errors.append(
                    PreliminaryFilterError(
                        batch_index=batch_index,
                        error_code="missing_model_item",
                        message="Local AI did not return an item for the vacancy",
                        **self._diagnostic_error_fields(diagnostics, validation_error_type="missing_item"),
                    )
                )
                assessment = self._fallback_assessment(vacancy, "missing_model_item")

            changed = False
            if not side_work:
                assessment, changed = apply_preliminary_safety_overrides(vacancy, assessment)
            if changed:
                override_count += 1
            wrapped.append(self._wrap(vacancy, assessment))

        if fallback_count:
            logger.warning(
                "preliminary_filter_fallback_applied batch_index=%s fallback_count=%s "
                "json_parse_status=%s expected_item_count=%s returned_item_count=%s "
                "validation_error_type=%s invalid_field_name=%s invalid_enum_value_category=%s "
                "unknown_reason_code_count=%s unknown_risk_code_count=%s missing_item_count=%s "
                "extra_item_count=%s duplicate_item_count=%s",
                batch_index,
                fallback_count,
                diagnostics.json_parse_status,
                diagnostics.expected_item_count,
                diagnostics.returned_item_count,
                diagnostics.validation_error_type,
                diagnostics.invalid_field_name,
                diagnostics.invalid_enum_value_category,
                diagnostics.unknown_reason_code_count,
                diagnostics.unknown_risk_code_count,
                diagnostics.missing_item_count,
                diagnostics.extra_item_count,
                diagnostics.duplicate_item_count,
            )
        return wrapped, errors, fallback_count, override_count

    def _extract_model_items(
        self,
        raw_result: dict[str, Any],
        diagnostics: _BatchValidationDiagnostics,
    ) -> list[Any]:
        if not isinstance(raw_result, dict):
            diagnostics.validation_error_type = "wrapper_type"
            raise PreliminaryFilterResponseValidationError("Preliminary filter response wrapper is not an object", diagnostics)
        raw_items = raw_result.get("items")
        if not isinstance(raw_items, list):
            diagnostics.validation_error_type = "items_type"
            diagnostics.invalid_field_name = "items"
            raise PreliminaryFilterResponseValidationError(
                "Preliminary filter response items are missing or invalid",
                diagnostics,
            )
        diagnostics.returned_item_count = len(raw_items)
        return raw_items

    def _parse_model_item(
        self,
        batch_index: int,
        raw_item: Any,
        diagnostics: _BatchValidationDiagnostics,
    ) -> tuple[_ModelAssessmentItem | None, list[PreliminaryFilterError]]:
        if not isinstance(raw_item, dict):
            diagnostics.validation_error_type = "item_type"
            return None, [
                PreliminaryFilterError(
                    batch_index=batch_index,
                    error_code="malformed_model_item",
                    message="Local AI returned a malformed item",
                    **self._diagnostic_error_fields(diagnostics, validation_error_type="item_type"),
                )
            ]

        sanitized_item = dict(raw_item)
        try:
            if self.search_track == "side_work":
                side_item = _SideWorkModelAssessmentItem.model_validate(sanitized_item)
                if side_item.decision == PreliminaryDecision.KEEP_ALT:
                    raise ValueError("Side Work cannot use keep_alt")
                return _ModelAssessmentItem(
                    **side_item.model_dump(), recommended_track=PreliminaryRecommendedTrack.UNCLEAR
                ), []
            return _ModelAssessmentItem.model_validate(sanitized_item), []
        except (ValidationError, ValueError) as exc:
            if not isinstance(exc, ValidationError):
                return None, [PreliminaryFilterError(batch_index=batch_index, error_code="invalid_model_item", message="Invalid Side Work decision")]
            error_type, field_name, enum_category = self._classify_validation_error(exc)
            diagnostics.validation_error_type = error_type
            diagnostics.invalid_field_name = field_name
            diagnostics.invalid_enum_value_category = enum_category
            return None, [
                PreliminaryFilterError(
                    batch_index=batch_index,
                    error_code="invalid_model_item",
                    message="Local AI returned an invalid item; uncertain fallback will be applied if it belongs to the batch",
                    **self._diagnostic_error_fields(
                        diagnostics,
                        validation_error_type=error_type,
                        invalid_field_name=field_name,
                        invalid_enum_value_category=enum_category,
                    ),
                ),
            ]

    @staticmethod
    def _classify_validation_error(exc: ValidationError) -> tuple[str, str | None, str | None]:
        first_error = exc.errors()[0] if exc.errors() else {}
        field_name = str(first_error.get("loc", ["unknown"])[0])
        error_type = str(first_error.get("type", "validation_error"))
        enum_category = None
        if error_type == "enum":
            if field_name == "decision":
                enum_category = "decision"
            elif field_name == "recommended_track":
                enum_category = "recommended_track"
        return error_type, field_name, enum_category

    @staticmethod
    def _diagnostic_error_fields(
        diagnostics: _BatchValidationDiagnostics,
        *,
        validation_error_type: str | None = None,
        invalid_field_name: str | None = None,
        invalid_enum_value_category: str | None = None,
    ) -> dict[str, object]:
        return {
            "json_parse_status": diagnostics.json_parse_status,
            "expected_item_count": diagnostics.expected_item_count,
            "returned_item_count": diagnostics.returned_item_count,
            "validation_error_type": validation_error_type or diagnostics.validation_error_type,
            "invalid_field_name": invalid_field_name or diagnostics.invalid_field_name,
            "invalid_enum_value_category": invalid_enum_value_category or diagnostics.invalid_enum_value_category,
            "unknown_reason_code_count": diagnostics.unknown_reason_code_count,
            "unknown_risk_code_count": diagnostics.unknown_risk_code_count,
            "missing_item_count": diagnostics.missing_item_count,
            "extra_item_count": diagnostics.extra_item_count,
            "duplicate_item_count": diagnostics.duplicate_item_count,
        }

    @staticmethod
    def _diagnostics_from_exception(exc: Exception, expected_item_count: int) -> _BatchValidationDiagnostics:
        if isinstance(exc, PreliminaryFilterResponseValidationError):
            return exc.diagnostics

        diagnostics = _BatchValidationDiagnostics(expected_item_count=expected_item_count)
        diagnostics.validation_error_type = "batch_error"
        if isinstance(exc, OllamaResponseError):
            diagnostics.validation_error_type = "invalid_response"
            if "JSON" in str(exc):
                diagnostics.json_parse_status = "failed"
                diagnostics.validation_error_type = "malformed_json"
        return diagnostics

    def _fallback_assessment(self, vacancy: HHSearchCollectedVacancy, error_code: str) -> PreliminaryVacancyAssessment:
        return PreliminaryVacancyAssessment(
            source=vacancy.source,
            external_id=vacancy.external_id,
            decision=PreliminaryDecision.UNCERTAIN,
            recommended_track=PreliminaryRecommendedTrack.UNCLEAR,
            score=45,
            confidence=0.0,
            reason_codes=[],
            risk_codes=["insufficient_data"],
            short_reason="Не удалось надежно оценить краткую карточку; вакансию нужно проверить по полному описанию.",
            model=self.ollama_client.model,
            prompt_version=self.prompt_version,
            fallback_used=True,
            error_code=error_code,
        )

    def _role_policy_reject_assessment(
        self,
        vacancy: HHSearchCollectedVacancy,
        risk_code: str | None,
    ) -> PreliminaryVacancyAssessment:
        return PreliminaryVacancyAssessment(
            source=vacancy.source,
            external_id=vacancy.external_id,
            decision=PreliminaryDecision.REJECT,
            recommended_track=PreliminaryRecommendedTrack.NONE,
            score=0,
            confidence=0.9,
            reason_codes=[],
            risk_codes=[risk_code or "unrelated_primary_stack"],
            short_reason="Роль не относится к целевым техническим направлениям по краткой карточке.",
            model=self.ollama_client.model,
            prompt_version=self.prompt_version,
        )

    @staticmethod
    def _wrap(vacancy: HHSearchCollectedVacancy, assessment: PreliminaryVacancyAssessment) -> PreliminaryFilteredVacancy:
        return PreliminaryFilteredVacancy(
            vacancy=vacancy,
            profile_ids=vacancy.provenance.profile_ids,
            query_variant_ids=vacancy.provenance.query_variant_ids,
            tracks=[track.value for track in vacancy.provenance.tracks],
            first_profile_id=vacancy.provenance.first_profile_id,
            first_query_variant_id=vacancy.provenance.first_query_variant_id,
            occurrence_count=vacancy.provenance.occurrence_count,
            assessment=assessment,
        )

    def _batches(self, vacancies: list[HHSearchCollectedVacancy]) -> list[list[HHSearchCollectedVacancy]]:
        return [vacancies[index : index + self.batch_size] for index in range(0, len(vacancies), self.batch_size)]

    def _effective_limit(self, max_items_override: int | None) -> int:
        if max_items_override is None:
            return self.max_items
        return min(self.max_items, max_items_override)

    @staticmethod
    def _sort_items(items: list[PreliminaryFilteredVacancy]) -> list[PreliminaryFilteredVacancy]:
        indexed = list(enumerate(items))
        indexed.sort(
            key=lambda pair: (
                DECISION_SORT_ORDER[pair[1].assessment.decision],
                -pair[1].assessment.score,
                -pair[1].assessment.confidence,
                pair[0],
            )
        )
        return [item for _, item in indexed]

    @staticmethod
    def _decision_count(items: list[PreliminaryFilteredVacancy], decision: PreliminaryDecision) -> int:
        return sum(1 for item in items if item.assessment.decision == decision)

    @staticmethod
    def _status(
        vacancies: list[HHSearchCollectedVacancy],
        fallback_count: int,
        failed_batch_count: int,
        errors: list[PreliminaryFilterError],
    ) -> PreliminaryFilterStatus:
        if not vacancies:
            return PreliminaryFilterStatus.SUCCEEDED
        if fallback_count or failed_batch_count or errors:
            return PreliminaryFilterStatus.COMPLETED_WITH_ERRORS
        return PreliminaryFilterStatus.SUCCEEDED

    @staticmethod
    def _side_work_error_code(exc: Exception) -> str:
        if isinstance(exc, OllamaHTTPError):
            if exc.status_code in {401, 403}:
                return "ollama_auth_failed"
            if exc.status_code in {408, 429} or exc.status_code >= 500:
                return "ollama_provider_retryable"
            return "ollama_provider_non_retryable"
        return PreliminaryVacancyFilterService._error_code(exc)

    @staticmethod
    def _error_code(exc: Exception) -> str:
        if exc.__class__.__name__ == "OllamaTimeoutError":
            return "ollama_timeout"
        if exc.__class__.__name__ == "OllamaConnectionError":
            return "ollama_unavailable"
        return "ollama_invalid_response"

    @staticmethod
    def _duration_ms(started_at: float) -> int:
        return round((time.perf_counter() - started_at) * 1000)


class HHCollectAndPreliminaryFilterService:
    def __init__(
        self,
        collection_service: HHSearchCollectionService,
        filter_service: PreliminaryVacancyFilterService,
    ) -> None:
        self.collection_service = collection_service
        self.filter_service = filter_service

    @classmethod
    def from_settings(cls, settings: Settings) -> "HHCollectAndPreliminaryFilterService":
        return cls(
            collection_service=HHSearchCollectionService.from_settings(settings),
            filter_service=PreliminaryVacancyFilterService.from_settings(settings),
        )

    async def collect_and_filter(
        self,
        request: HHCollectAndPreliminaryFilterRequest,
    ) -> HHCollectAndPreliminaryFilterResult:
        started_at = time.perf_counter()
        logger.info("hh_collect_and_filter_started")
        collection = await self.collect(request)
        return await self.filter_collection(collection, request, started_at=started_at)

    async def collect(
        self,
        request: HHCollectAndPreliminaryFilterRequest,
        on_profile_complete: Callable[[int, int, int], Awaitable[None]] | None = None,
    ) -> HHSearchCollectionResult:
        payload = HHSearchCollectionRequest(
            profile_ids=request.profile_ids,
            max_pages_override=request.max_pages_override,
        )
        if on_profile_complete is None:
            return await self.collection_service.collect(payload)
        return await self.collection_service.collect(payload, on_profile_complete=on_profile_complete)

    async def filter_collection(
        self,
        collection: HHSearchCollectionResult,
        request: HHCollectAndPreliminaryFilterRequest,
        *,
        started_at: float | None = None,
        on_chunk_complete: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> HHCollectAndPreliminaryFilterResult:
        started_at = started_at if started_at is not None else time.perf_counter()
        collection_stats = self.collection_stats(collection)
        return await self._filter_collection(
            collection,
            collection_stats,
            request,
            started_at,
            on_chunk_complete=on_chunk_complete,
        )

    @staticmethod
    def collection_stats(collection: HHSearchCollectionResult) -> HHCollectionStats:
        return HHCollectionStats(
            status=collection.status,
            requested_profile_count=collection.requested_profile_count,
            pages_requested=collection.pages_requested,
            pages_succeeded=collection.pages_succeeded,
            pages_failed=collection.pages_failed,
            raw_vacancy_count=collection.raw_vacancy_count,
            unique_vacancy_count=collection.unique_vacancy_count,
            duplicate_count=collection.duplicate_count,
        )

    async def _filter_collection(
        self,
        collection: HHSearchCollectionResult,
        collection_stats: HHCollectionStats,
        request: HHCollectAndPreliminaryFilterRequest,
        started_at: float,
        *,
        on_chunk_complete: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> HHCollectAndPreliminaryFilterResult:
        if collection.status == HHSearchCollectionStatus.FAILED and not collection.vacancies:
            result = HHCollectAndPreliminaryFilterResult(
                status=PreliminaryFilterStatus.FAILED,
                collection_stats=collection_stats,
                filter_stats=None,
                items=[],
                errors=[
                    PreliminaryFilterError(
                        error_code="collection_failed",
                        message="HH collection failed without vacancies; local AI was not called",
                    )
                ],
                duration_ms=self._duration_ms(started_at),
            )
            logger.warning("hh_collect_and_filter_failed error_code=collection_failed duration_ms=%s", result.duration_ms)
            return result

        chunk_size = self.filter_service._effective_limit(request.max_filter_items_override)
        chunks = [
            collection.vacancies[index : index + chunk_size]
            for index in range(0, len(collection.vacancies), chunk_size)
        ]
        chunk_results: list[PreliminaryFilterBatchResult] = []
        for chunk_index, chunk in enumerate(chunks, start=1):
            chunk_started_at = time.perf_counter()
            logger.info(
                "preliminary_coverage_chunk_started chunk_index=%s chunk_count=%s chunk_size=%s",
                chunk_index,
                len(chunks),
                len(chunk),
            )
            chunk_result = await self.filter_service.filter_vacancies(
                chunk,
                max_items_override=request.max_filter_items_override,
            )
            chunk_results.append(chunk_result)
            if on_chunk_complete is not None:
                await on_chunk_complete(
                    sum(result.processed_count for result in chunk_results),
                    len(collection.vacancies),
                )
            logger.info(
                "preliminary_coverage_chunk_completed chunk_index=%s chunk_count=%s chunk_size=%s duration_ms=%s",
                chunk_index,
                len(chunks),
                len(chunk),
                self._duration_ms(chunk_started_at),
            )

        filter_result = self._aggregate_filter_results(collection.vacancies, chunk_results)
        result_status = filter_result.status
        result_errors = list(filter_result.errors)
        if collection.status != HHSearchCollectionStatus.SUCCEEDED and result_status == PreliminaryFilterStatus.SUCCEEDED:
            result_status = PreliminaryFilterStatus.COMPLETED_WITH_ERRORS

        result = HHCollectAndPreliminaryFilterResult(
            status=result_status,
            collection_stats=collection_stats,
            filter_stats=PreliminaryFilterStats(
                status=result_status,
                input_count=filter_result.input_count,
                processed_count=filter_result.processed_count,
                keep_main_count=filter_result.keep_main_count,
                keep_alt_count=filter_result.keep_alt_count,
                uncertain_count=filter_result.uncertain_count,
                reject_count=filter_result.reject_count,
                fallback_count=filter_result.fallback_count,
                failed_batch_count=filter_result.failed_batch_count,
                model=filter_result.model,
                prompt_version=filter_result.prompt_version,
                duration_ms=filter_result.duration_ms,
                discovered_count=len(collection.vacancies),
                preliminary_succeeded_count=filter_result.processed_count - filter_result.fallback_count,
                preliminary_rejected_count=filter_result.reject_count,
                preliminary_policy_rejected_count=sum(
                    1
                    for item in filter_result.items
                    if item.assessment.decision == PreliminaryDecision.REJECT
                    and (side_work_exclusion(item.vacancy) if item.assessment.prompt_version == SIDE_WORK_PRELIMINARY_PROMPT_VERSION else evaluate_preliminary_role_policy(item.vacancy).should_reject)
                ),
                preliminary_fallback_count=filter_result.fallback_count,
                preliminary_terminal_failed_count=filter_result.fallback_count if filter_result.prompt_version == SIDE_WORK_PRELIMINARY_PROMPT_VERSION else 0,
            ),
            items=filter_result.items,
            truncated=False,
            unprocessed_count=0,
            errors=result_errors,
            duration_ms=self._duration_ms(started_at),
        )
        logger.info(
            "hh_collect_and_filter_completed status=%s collection_status=%s input_count=%s unprocessed_count=%s "
            "duration_ms=%s",
            result.status.value,
            collection.status.value,
            filter_result.input_count,
            0,
            result.duration_ms,
        )
        return result

    def _aggregate_filter_results(
        self,
        vacancies: list[HHSearchCollectedVacancy],
        results: list[PreliminaryFilterBatchResult],
    ) -> PreliminaryFilterBatchResult:
        if not results:
            return PreliminaryFilterBatchResult(
                status=PreliminaryFilterStatus.SUCCEEDED,
                input_count=0,
                processed_count=0,
                keep_main_count=0,
                keep_alt_count=0,
                uncertain_count=0,
                reject_count=0,
                fallback_count=0,
                failed_batch_count=0,
                model=getattr(getattr(self.filter_service, "ollama_client", None), "model", "unknown"),
                prompt_version=getattr(self.filter_service, "prompt_version", "unknown"),
                duration_ms=0,
                items=[],
                errors=[],
            )

        original_order = {(vacancy.source, vacancy.external_id): index for index, vacancy in enumerate(vacancies)}
        items = [item for result in results for item in result.items]
        items.sort(
            key=lambda item: (
                DECISION_SORT_ORDER[item.assessment.decision],
                -item.assessment.score,
                -item.assessment.confidence,
                original_order[(item.vacancy.source, item.vacancy.external_id)],
            )
        )
        statuses = [result.status for result in results]
        status = (
            PreliminaryFilterStatus.FAILED
            if PreliminaryFilterStatus.FAILED in statuses
            else PreliminaryFilterStatus.COMPLETED_WITH_ERRORS
            if PreliminaryFilterStatus.COMPLETED_WITH_ERRORS in statuses
            else PreliminaryFilterStatus.SUCCEEDED
        )
        return PreliminaryFilterBatchResult(
            status=status,
            input_count=sum(result.input_count for result in results),
            processed_count=sum(result.processed_count for result in results),
            keep_main_count=sum(result.keep_main_count for result in results),
            keep_alt_count=sum(result.keep_alt_count for result in results),
            uncertain_count=sum(result.uncertain_count for result in results),
            reject_count=sum(result.reject_count for result in results),
            fallback_count=sum(result.fallback_count for result in results),
            failed_batch_count=sum(result.failed_batch_count for result in results),
            model=results[0].model,
            prompt_version=results[0].prompt_version,
            duration_ms=sum(result.duration_ms for result in results),
            items=items,
            errors=[error for result in results for error in result.errors],
        )

    @staticmethod
    def _duration_ms(started_at: float) -> int:
        return round((time.perf_counter() - started_at) * 1000)
