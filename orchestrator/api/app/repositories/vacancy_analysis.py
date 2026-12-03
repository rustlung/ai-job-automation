from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.vacancy_analysis import VacancyAnalysis
from app.models.pipeline_run import PipelineRun
from app.schemas.vacancy_analysis import VacancyAnalysisCreate


LEGACY_CAREER_PROFILES = {
    "ai_resume_recommendations", "python_resume_recommendations", "test_resume_recommendations",
    "test_expanded_search", "ai_expanded_search", "python_expanded_search", "alt_opportunities",
    "ai_automation_keywords", "vibecoding_keywords", "python_backend_keywords", "python_automation_keywords",
}


def persisted_search_track(run: PipelineRun | None) -> str | None:
    if run is None or not isinstance(run.config_snapshot, dict):
        return None
    snapshot = run.config_snapshot
    if snapshot.get("profile_ids") is not None and snapshot["profile_ids"] != run.profile_ids:
        return None
    track = snapshot.get("search_track")
    if track is None and isinstance(run.profile_ids, list) and run.profile_ids and all(
        isinstance(profile, str) and profile in LEGACY_CAREER_PROFILES for profile in run.profile_ids
    ):
        return "career"
    return track if track in {"career", "side_work"} else None


class VacancyAnalysisRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_id(self, analysis_id: int) -> VacancyAnalysis | None:
        return self.session.get(VacancyAnalysis, analysis_id)

    def get_by_vacancy_id(self, vacancy_id: int) -> list[VacancyAnalysis]:
        statement = (
            select(VacancyAnalysis)
            .where(VacancyAnalysis.vacancy_id == vacancy_id)
            .order_by(VacancyAnalysis.created_at, VacancyAnalysis.id)
        )
        return list(self.session.scalars(statement).all())

    def get_by_identity(
        self,
        vacancy_id: int,
        provider: str,
        model: str,
        prompt_version: str,
    ) -> VacancyAnalysis | None:
        statement = select(VacancyAnalysis).where(
            VacancyAnalysis.vacancy_id == vacancy_id,
            VacancyAnalysis.provider == provider,
            VacancyAnalysis.model == model,
            VacancyAnalysis.prompt_version == prompt_version,
        )
        return self.session.scalar(statement)

    def get_by_vacancy_run_id(self, vacancy_id: int, run_id: str) -> VacancyAnalysis | None:
        statement = select(VacancyAnalysis).where(
            VacancyAnalysis.vacancy_id == vacancy_id,
            VacancyAnalysis.run_id == run_id,
        )
        return self.session.scalar(statement)

    def list_by_run_id(self, run_id: str) -> list[VacancyAnalysis]:
        statement = (
            select(VacancyAnalysis)
            .where(VacancyAnalysis.run_id == run_id)
            .order_by(VacancyAnalysis.priority, VacancyAnalysis.final_score.desc(), VacancyAnalysis.id)
        )
        return list(self.session.scalars(statement).all())

    def list_by_vacancy_ids(self, vacancy_ids: list[int]) -> list[VacancyAnalysis]:
        if not vacancy_ids:
            return []
        statement = (
            select(VacancyAnalysis)
            .where(VacancyAnalysis.vacancy_id.in_(vacancy_ids))
            .order_by(VacancyAnalysis.created_at, VacancyAnalysis.id)
        )
        return list(self.session.scalars(statement).all())

    def latest_by_vacancy_ids(self, vacancy_ids: list[int]) -> dict[int, VacancyAnalysis]:
        latest: dict[int, VacancyAnalysis] = {}
        for analysis in self.list_by_vacancy_ids(vacancy_ids):
            latest[analysis.vacancy_id] = analysis
        return latest

    def count_analyses_without_pipeline_run(self) -> dict[str, int]:
        """Count records that cannot be classified from a persisted PipelineRun."""
        without_run_id = self.session.scalar(
            select(func.count()).select_from(VacancyAnalysis).where(VacancyAnalysis.run_id.is_(None))
        )
        missing_run = self.session.scalar(
            select(func.count()).select_from(VacancyAnalysis)
            .outerjoin(PipelineRun, VacancyAnalysis.run_id == PipelineRun.run_id)
            .where(VacancyAnalysis.run_id.is_not(None), PipelineRun.id.is_(None))
        )
        return {"without_run_id": without_run_id or 0, "missing_pipeline_run": missing_run or 0}

    def list_by_vacancy_ids_for_track(self, vacancy_ids: list[int], search_track: str) -> list[VacancyAnalysis]:
        """Return classified analyses in deterministic historical order."""
        if search_track not in {"career", "side_work"}:
            raise ValueError("Unknown search track")
        if not vacancy_ids:
            return []
        statement = (
            select(VacancyAnalysis, PipelineRun)
            .outerjoin(PipelineRun, VacancyAnalysis.run_id == PipelineRun.run_id)
            .where(VacancyAnalysis.vacancy_id.in_(vacancy_ids))
            .order_by(VacancyAnalysis.created_at, VacancyAnalysis.id)
        )
        result = []
        for analysis, run in self.session.execute(statement):
            if run is None:
                if analysis.legacy_search_track == search_track:
                    result.append(analysis)
                continue
            track = persisted_search_track(run)
            if track == search_track:
                result.append(analysis)
        return result

    def latest_by_vacancy_ids_for_track(self, vacancy_ids: list[int], search_track: str) -> dict[int, VacancyAnalysis]:
        latest: dict[int, VacancyAnalysis] = {}
        for analysis in self.list_by_vacancy_ids_for_track(vacancy_ids, search_track):
            latest[analysis.vacancy_id] = analysis
        return latest

    def list_latest(self, *, priority: str | None = None, limit: int = 100, offset: int = 0) -> list[VacancyAnalysis]:
        statement = select(VacancyAnalysis).where(VacancyAnalysis.run_id.is_not(None))
        if priority is not None:
            statement = statement.where(VacancyAnalysis.priority == priority)
        statement = statement.order_by(VacancyAnalysis.created_at.desc(), VacancyAnalysis.id.desc()).limit(limit).offset(offset)
        return list(self.session.scalars(statement).all())

    def count_latest(self, *, priority: str | None = None) -> int:
        statement = select(VacancyAnalysis.id).where(VacancyAnalysis.run_id.is_not(None))
        if priority is not None:
            statement = statement.where(VacancyAnalysis.priority == priority)
        return len(self.session.scalars(statement).all())

    def count(self) -> int:
        return len(self.session.scalars(select(VacancyAnalysis.id)).all())

    def create(self, vacancy_id: int, analysis_input: VacancyAnalysisCreate) -> VacancyAnalysis:
        analysis = VacancyAnalysis(vacancy_id=vacancy_id, **analysis_input.model_dump())
        self.session.add(analysis)
        try:
            self.session.flush()
        except IntegrityError:
            self.session.rollback()
            raise
        return analysis

    def update_from_input(self, analysis: VacancyAnalysis, analysis_input: VacancyAnalysisCreate) -> bool:
        changed = False
        for field, value in analysis_input.model_dump().items():
            if getattr(analysis, field) != value:
                setattr(analysis, field, value)
                changed = True

        if changed:
            analysis.updated_at = self._now()
            self.session.flush()
        return changed

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)
