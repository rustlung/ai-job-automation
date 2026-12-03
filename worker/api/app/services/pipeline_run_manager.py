import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.clients.orchestrator import OrchestratorClientError
from app.core.config import Settings
from app.schemas.pipeline_persistence import HHCollectFilterEnrichAndPersistRequest
from app.schemas.pipeline_run import WorkerPipelineRunRead, WorkerPipelineRunStatus, WorkerPipelineRunSummary
from app.services.hh_search_collection import (
    HHSearchCollectionIdentityConflictError,
    HHSearchCollectionUnknownProfileError,
)
from app.services.hh_search_profiles import HHSearchProfileRegistry, HHUnknownSearchProfileError
from app.services.pipeline_persistence import HHCollectFilterEnrichAndPersistService
from app.services.pipeline_resume import WorkerPipelineResumeService, WorkerResumeSearchTrackError, validate_persisted_search_track
from app.services.pipeline_progress import PipelineProgressReporter, WorkerPipelineCancelledError

logger = logging.getLogger(__name__)

TERMINAL_HISTORY_LIMIT = 100


class WorkerPipelineRunManagerError(Exception):
    error_code = "pipeline_run_error"


class WorkerPipelineRunBusyError(WorkerPipelineRunManagerError):
    error_code = "pipeline_busy"


class WorkerPipelineRunNotFoundError(WorkerPipelineRunManagerError):
    error_code = "run_not_found"


class WorkerPipelineRunUnknownProfileError(WorkerPipelineRunManagerError):
    error_code = "unknown_profile"

    def __init__(self, profile_id: str) -> None:
        super().__init__(profile_id)
        self.profile_id = profile_id


class WorkerPipelineRunMixedSearchTracksError(WorkerPipelineRunManagerError):
    error_code = "mixed_search_tracks"


@dataclass
class _PipelineRunRecord:
    run_id: str
    status: WorkerPipelineRunStatus
    started_at: datetime
    completed_at: datetime | None = None
    error_code: str | None = None
    error_summary: str | None = None
    result_available: bool = False
    summary: WorkerPipelineRunSummary | None = None
    task: asyncio.Task[None] | None = None

    def to_schema(self) -> WorkerPipelineRunRead:
        return WorkerPipelineRunRead(
            run_id=self.run_id,
            status=self.status,
            started_at=self.started_at,
            completed_at=self.completed_at,
            error_code=self.error_code,
            error_summary=self.error_summary,
            result_available=self.result_available,
            summary=self.summary,
        )


class WorkerPipelineRunManager:
    """Owns the in-memory lifecycle of one heavy Worker pipeline at a time."""

    def __init__(
        self,
        pipeline_service_factory: Callable[[], Any],
        profile_validator: Callable[[list[str] | None], Any],
        terminal_history_limit: int = TERMINAL_HISTORY_LIMIT,
    ) -> None:
        self._pipeline_service_factory = pipeline_service_factory
        self._profile_validator = profile_validator
        self._terminal_history_limit = terminal_history_limit
        self._state_lock = asyncio.Lock()
        self._runs: OrderedDict[str, _PipelineRunRecord] = OrderedDict()
        self._active_run_id: str | None = None
        self._settings: Settings | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "WorkerPipelineRunManager":
        profile_registry = HHSearchProfileRegistry(settings)
        manager = cls(
            pipeline_service_factory=lambda: HHCollectFilterEnrichAndPersistService.from_settings(settings),
            profile_validator=profile_registry.get_profiles,
        )
        manager._settings = settings
        return manager

    async def start(self, request: HHCollectFilterEnrichAndPersistRequest) -> WorkerPipelineRunRead:
        run_id = request.pipeline_run_id
        if run_id is None:
            raise ValueError("pipeline_run_id is required")

        logger.info("pipeline_async_start_requested run_id=%s", run_id)
        async with self._state_lock:
            self._cleanup_terminal_history()
            existing = self._runs.get(run_id)
            if existing is not None:
                logger.info(
                    "pipeline_async_duplicate_start run_id=%s status=%s result_available=%s",
                    run_id,
                    existing.status.value,
                    existing.result_available,
                )
                return existing.to_schema()

            if self._active_run_id is not None:
                logger.warning("pipeline_async_busy run_id=%s", run_id)
                raise WorkerPipelineRunBusyError("A heavy Worker pipeline is already running")

            self._validate_profiles(request.profile_ids)
            record = _PipelineRunRecord(
                run_id=run_id,
                status=WorkerPipelineRunStatus.RUNNING,
                started_at=self._utc_now(),
            )
            self._runs[run_id] = record
            self._active_run_id = run_id
            record.task = asyncio.create_task(self._execute(record, request), name=f"worker-pipeline-{run_id}")
            logger.info("pipeline_async_started run_id=%s status=%s", run_id, record.status.value)
            return record.to_schema()

    async def get_status(self, run_id: str) -> WorkerPipelineRunRead:
        async with self._state_lock:
            self._cleanup_terminal_history()
            record = self._runs.get(run_id)
            if record is None:
                raise WorkerPipelineRunNotFoundError("Worker pipeline run was not found")
            logger.info(
                "pipeline_async_status_requested run_id=%s status=%s result_available=%s",
                run_id,
                record.status.value,
                record.result_available,
            )
            return record.to_schema()

    async def resume(self, run_id: str) -> WorkerPipelineRunRead:
        logger.info("pipeline_resume_requested run_id=%s", run_id)
        async with self._state_lock:
            self._cleanup_terminal_history()
            existing = self._runs.get(run_id)
            if existing is not None:
                return existing.to_schema()
            if self._active_run_id is not None:
                raise WorkerPipelineRunBusyError("A heavy Worker pipeline is already running")
            if self._settings is None:
                raise RuntimeError("Resume is unavailable without Worker settings")
            record = _PipelineRunRecord(run_id=run_id, status=WorkerPipelineRunStatus.RUNNING, started_at=self._utc_now())
            self._runs[run_id] = record
            self._active_run_id = run_id
            record.task = asyncio.create_task(self._execute_resume(record), name=f"worker-pipeline-resume-{run_id}")
            return record.to_schema()

    async def _execute(self, record: _PipelineRunRecord, request: HHCollectFilterEnrichAndPersistRequest) -> None:
        started_at = time.perf_counter()
        try:
            service = self._pipeline_service_factory()
            client = getattr(service, "orchestrator_client", None)
            if client is None:
                result = await service.collect_filter_enrich_and_persist(request)
            else:
                if self._settings is not None:
                    persisted_run = await client.get_pipeline_run(record.run_id)
                    search_track = validate_persisted_search_track(persisted_run, HHSearchProfileRegistry(self._settings))
                    if request.profile_ids != persisted_run.get("profile_ids"):
                        raise WorkerResumeSearchTrackError("Requested profiles differ from persisted profiles")
                    if search_track == "side_work":
                        service.enrichment_service.configure_search_track(search_track)
                reporter = PipelineProgressReporter(client, record.run_id)

                async def report(stage: str, current: int | None, total: int | None, message: str, details: dict | None = None) -> None:
                    await reporter.checkpoint(stage, current=current, total=total, message=message, details=details)

                result = await service.collect_filter_enrich_and_persist(request, on_progress=report)
            status, result_available, error_code, error_summary = self._result_state(result)
            await self._set_terminal(
                record,
                status,
                result_available=result_available,
                error_code=error_code,
                error_summary=error_summary,
                summary=self._summary(result),
            )
            logger.info(
                "pipeline_async_completed run_id=%s status=%s result_available=%s duration_ms=%s",
                record.run_id,
                status.value,
                result_available,
                self._duration_ms(started_at),
            )
        except WorkerResumeSearchTrackError:
            await self._set_terminal(
                record, WorkerPipelineRunStatus.FAILED, result_available=False,
                error_code="invalid_search_track", error_summary="Некорректная конфигурация поискового трека",
                summary=None,
            )
        except WorkerPipelineCancelledError:
            await self._set_terminal(
                record,
                WorkerPipelineRunStatus.CANCELLED,
                result_available=False,
                error_code=None,
                error_summary=None,
                summary=None,
            )
            logger.info("pipeline_async_cancelled run_id=%s duration_ms=%s", record.run_id, self._duration_ms(started_at))
        except asyncio.CancelledError:
            await self._set_terminal(
                record,
                WorkerPipelineRunStatus.FAILED,
                result_available=False,
                error_code="pipeline_task_cancelled",
                error_summary="Worker pipeline был отменён",
                summary=None,
            )
            logger.warning(
                "pipeline_async_failed run_id=%s error_code=pipeline_task_cancelled duration_ms=%s",
                record.run_id,
                self._duration_ms(started_at),
            )
            raise
        except HHSearchCollectionUnknownProfileError:
            await self._set_terminal(
                record,
                WorkerPipelineRunStatus.FAILED,
                result_available=False,
                error_code="unknown_profile",
                error_summary="Выбран неизвестный профиль поиска",
                summary=None,
            )
            logger.warning(
                "pipeline_async_failed run_id=%s error_code=unknown_profile duration_ms=%s",
                record.run_id,
                self._duration_ms(started_at),
            )
        except HHSearchCollectionIdentityConflictError:
            await self._set_terminal(
                record,
                WorkerPipelineRunStatus.FAILED,
                result_available=False,
                error_code="collection_identity_conflict",
                error_summary="Обнаружен конфликт identity при сборе вакансий",
                summary=None,
            )
            logger.warning(
                "pipeline_async_failed run_id=%s error_code=collection_identity_conflict duration_ms=%s",
                record.run_id,
                self._duration_ms(started_at),
            )
        except Exception:
            await self._set_terminal(
                record,
                WorkerPipelineRunStatus.FAILED,
                result_available=False,
                error_code="internal_pipeline_error",
                error_summary="Worker pipeline завершился внутренней ошибкой",
                summary=None,
            )
            logger.error(
                "pipeline_async_failed run_id=%s error_code=internal_pipeline_error duration_ms=%s",
                record.run_id,
                self._duration_ms(started_at),
            )
        finally:
            async with self._state_lock:
                if self._active_run_id == record.run_id:
                    self._active_run_id = None
                self._cleanup_terminal_history()

    async def _execute_resume(self, record: _PipelineRunRecord) -> None:
        started_at = time.perf_counter()
        try:
            pipeline_service = self._pipeline_service_factory()
            settings = self._settings
            if settings is None:
                raise RuntimeError("Resume is unavailable without Worker settings")
            result = await WorkerPipelineResumeService(
                pipeline_service,
                pipeline_service.orchestrator_client,
                worker_id=settings.worker_id,
                lease_seconds=settings.processing_claim_lease_seconds,
                profile_registry=HHSearchProfileRegistry(settings),
            ).resume(record.run_id)
            if result.summary.resume_status == "cancelled":
                await self._set_terminal(
                    record,
                    WorkerPipelineRunStatus.CANCELLED,
                    result_available=False,
                    error_code=None,
                    error_summary=None,
                    summary=result.summary,
                )
                return
            await self._set_terminal(
                record,
                WorkerPipelineRunStatus.COMPLETED,
                result_available=result.summary.resume_status != "in_progress",
                error_code=result.error_code,
                error_summary=result.error_summary,
                summary=result.summary,
            )
            logger.info("pipeline_resume_completed run_id=%s status=%s duration_ms=%s", record.run_id, result.summary.resume_status, self._duration_ms(started_at))
        except WorkerResumeSearchTrackError:
            await self._set_terminal(
                record, WorkerPipelineRunStatus.FAILED, result_available=False,
                error_code="invalid_search_track", error_summary="Некорректная конфигурация поискового трека",
                summary=None,
            )
        except WorkerPipelineCancelledError:
            await self._set_terminal(
                record, WorkerPipelineRunStatus.CANCELLED, result_available=False,
                error_code=None, error_summary=None, summary=None,
            )
        except OrchestratorClientError:
            await self._set_terminal(
                record, WorkerPipelineRunStatus.FAILED, result_available=False,
                error_code="orchestrator_resume_backlog_failed",
                error_summary="Не удалось прочитать или обновить persistent backlog в Orchestrator",
                summary=None,
            )
        except Exception:
            await self._set_terminal(
                record, WorkerPipelineRunStatus.FAILED, result_available=False,
                error_code="resume_processing_failed",
                error_summary="Worker не смог продолжить обработку persistent backlog",
                summary=None,
            )
            logger.exception("pipeline_resume_failed run_id=%s duration_ms=%s", record.run_id, self._duration_ms(started_at))
        finally:
            async with self._state_lock:
                if self._active_run_id == record.run_id:
                    self._active_run_id = None
                self._cleanup_terminal_history()

    def _validate_profiles(self, profile_ids: list[str] | None) -> None:
        try:
            profiles = self._profile_validator(profile_ids)
            if profiles is not None and len({profile.search_track for profile in profiles}) > 1:
                raise WorkerPipelineRunMixedSearchTracksError("Selected profiles belong to different search tracks")
        except HHUnknownSearchProfileError as exc:
            raise WorkerPipelineRunUnknownProfileError(exc.profile_id) from exc

    async def _set_terminal(
        self,
        record: _PipelineRunRecord,
        status: WorkerPipelineRunStatus,
        *,
        result_available: bool,
        error_code: str | None,
        error_summary: str | None,
        summary: WorkerPipelineRunSummary | None,
    ) -> None:
        async with self._state_lock:
            record.status = status
            record.completed_at = self._utc_now()
            record.result_available = result_available
            record.error_code = error_code
            record.error_summary = error_summary
            record.summary = summary

    def _cleanup_terminal_history(self) -> None:
        terminal_ids = [
            run_id
            for run_id, record in self._runs.items()
            if record.status != WorkerPipelineRunStatus.RUNNING
        ]
        overflow = len(terminal_ids) - self._terminal_history_limit
        for run_id in terminal_ids[: max(overflow, 0)]:
            self._runs.pop(run_id, None)

    @staticmethod
    def _result_state(result: Any) -> tuple[WorkerPipelineRunStatus, bool, str | None, str | None]:
        result_status = str(getattr(getattr(result, "status", None), "value", getattr(result, "status", "failed")))
        if result_status == "succeeded":
            return WorkerPipelineRunStatus.COMPLETED, True, None, None
        if result_status == "completed_with_errors":
            if getattr(getattr(result, "filter_stats", None), "preliminary_terminal_failed_count", 0):
                return WorkerPipelineRunStatus.COMPLETED_WITH_ERRORS, True, None, None
            if getattr(result, "persistence_stats", None) is not None:
                return WorkerPipelineRunStatus.COMPLETED, True, None, None
            return WorkerPipelineRunStatus.FAILED, False, "critical_persistence_failure", "Worker не сохранил полезный результат"
        errors = list(getattr(result, "errors", []))
        if errors:
            return WorkerPipelineRunStatus.FAILED, False, errors[0].error_code, errors[0].message
        return WorkerPipelineRunStatus.FAILED, False, "pipeline_failed", "Pipeline не завершился с полезным результатом"

    @staticmethod
    def _summary(result: Any) -> WorkerPipelineRunSummary:
        collection_stats = getattr(result, "collection_stats", None)
        filter_stats = getattr(result, "filter_stats", None)
        enrichment_stats = getattr(result, "enrichment_stats", None)
        persistence_stats = getattr(result, "persistence_stats", None)
        discovery_stats = getattr(result, "discovery_stats", None)
        persistence_status = getattr(persistence_stats, "status", None)
        return WorkerPipelineRunSummary(
            collection_unique_vacancy_count=getattr(collection_stats, "unique_vacancy_count", None),
            discovery_input_count=getattr(discovery_stats, "input_count", None),
            discovery_persisted_count=getattr(discovery_stats, "persisted_count", None),
            discovery_created_count=getattr(discovery_stats, "created_count", None),
            discovery_updated_count=getattr(discovery_stats, "updated_count", None),
            filter_processed_count=getattr(filter_stats, "processed_count", None),
            enriched_count=getattr(enrichment_stats, "enriched_count", None),
            persisted_count=getattr(persistence_stats, "persisted_count", None),
            persistence_status=str(getattr(persistence_status, "value", persistence_status)) if persistence_status is not None else None,
            duration_ms=getattr(result, "duration_ms", None),
            warnings=list(getattr(result, "warnings", [])),
            partial_failures=list(getattr(result, "partial_failures", [])),
        )

    @staticmethod
    def _utc_now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _duration_ms(started_at: float) -> int:
        return round((time.perf_counter() - started_at) * 1000)
