from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy import select

from app.models.application import Application
from app.models.pipeline_run import PipelineRun
from app.models.vacancy_processing_state import VacancyProcessingState as DurableProcessingState
from app.repositories.application import ApplicationRepository
from app.repositories.vacancy import VacancyRepository
from app.repositories.vacancy_analysis import VacancyAnalysisRepository, persisted_search_track
from app.repositories.vacancy_user_state import VacancyUserStateRepository
from app.repositories.vacancy_preliminary_outcome import VacancyPreliminaryOutcomeRepository
from app.schemas.vacancy_analysis import VacancyAnalysisPriority
from app.schemas.web import (
    SortDirection,
    VacancyAnalysisDetail,
    VacancyCanonicalMember,
    VacancyDetail,
    VacancyListItem,
    VacancyListResponse,
    VacancyListSort,
    VacancyApplicationDetail,
    VacancyApplicationStatusFilter,
    VacancyStatusFilter,
    VacancyUserPriorityFilter,
    VacancyProcessingFilter,
)
from app.schemas.vacancy_preliminary_outcome import VacancyPreliminaryOutcomeRead, VacancyProcessingState
from app.schemas.vacancy_user_state import VacancyStatus, VacancyUserStateRead
from app.services.application import ApplicationService
from app.services.application_stage import matches_application_filter
from app.services.business_vacancy_grouping import group_business_vacancies, latest_group_analysis, merge_profile_ids
from app.services.logical_vacancy_dates import logical_vacancy_cohort_date
from app.services.effective_priority import resolve_effective_priority


class WebVacancyListService:
    """Build the global presentation list from canonical vacancy records."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.vacancy_repository = VacancyRepository(session)
        self.analysis_repository = VacancyAnalysisRepository(session)
        self.application_repository = ApplicationRepository(session)
        self.vacancy_user_state_repository = VacancyUserStateRepository(session)
        self.preliminary_outcome_repository = VacancyPreliminaryOutcomeRepository(session)

    def list(
        self,
        *,
        date_from: date | None,
        date_to: date | None,
        priorities: list[VacancyAnalysisPriority] | None,
        track: str | None,
        profile_id: str | None,
        application_status: VacancyApplicationStatusFilter | None,
        vacancy_status: VacancyStatusFilter | None,
        user_priority: VacancyUserPriorityFilter | None,
        processing: VacancyProcessingFilter = VacancyProcessingFilter.WORKING,
        run_id: str | None,
        search: str | None,
        limit: int,
        offset: int,
        sort: VacancyListSort,
        sort_direction: SortDirection,
        search_track: str | None = None,
    ) -> VacancyListResponse:
        vacancies = self.vacancy_repository.list_all()
        vacancy_ids = [vacancy.id for vacancy in vacancies]
        analyses = (self.analysis_repository.list_by_vacancy_ids_for_track(vacancy_ids, search_track)
                    if search_track is not None else self.analysis_repository.list_by_vacancy_ids(vacancy_ids))
        all_outcomes = self.preliminary_outcome_repository.list_by_vacancy_ids([vacancy.id for vacancy in vacancies])
        outcomes_by_vacancy_id = self._latest_outcomes_by_vacancy_id(
            [outcome for outcome in all_outcomes if search_track is None or outcome.search_track == search_track]
        )
        applications_by_vacancy_id = self._applications_by_vacancy_id(
            self.application_repository.list_by_vacancy_ids([vacancy.id for vacancy in vacancies])
        )
        groups = group_business_vacancies(vacancies)
        user_states_by_key = {
            state.presentation_key: state
            for state in self.vacancy_user_state_repository.list_by_presentation_keys([group.presentation_key for group in groups])
        }
        analyses_by_vacancy_id: dict[int, list] = {}
        latest_analyses = {analysis.vacancy_id: analysis for analysis in analyses}
        known_tracks_by_vacancy: dict[int, set[str]] = {}
        unknown_outcome_vacancies: set[int] = set()
        if search_track is not None and processing == VacancyProcessingFilter.ALL:
            for outcome in all_outcomes:
                if outcome.search_track in {"career", "side_work"}:
                    known_tracks_by_vacancy.setdefault(outcome.vacancy_id, set()).add(outcome.search_track)
                else:
                    unknown_outcome_vacancies.add(outcome.vacancy_id)
            for family in ("career", "side_work"):
                family_analyses = latest_analyses if family == search_track else self.analysis_repository.latest_by_vacancy_ids_for_track([vacancy.id for vacancy in vacancies], family)
                for vacancy_id in family_analyses:
                    known_tracks_by_vacancy.setdefault(vacancy_id, set()).add(family)
            if vacancies:
                states = self.session.execute(
                    select(DurableProcessingState.vacancy_id, PipelineRun)
                    .join(PipelineRun, PipelineRun.run_id == DurableProcessingState.run_id)
                    .where(DurableProcessingState.vacancy_id.in_([vacancy.id for vacancy in vacancies]))
                )
                for vacancy_id, run in states:
                    family = persisted_search_track(run)
                    if family is not None:
                        known_tracks_by_vacancy.setdefault(vacancy_id, set()).add(family)
        for analysis in analyses:
            analyses_by_vacancy_id.setdefault(analysis.vacancy_id, []).append(analysis)
            if search_track is None:
                latest_analyses[analysis.vacancy_id] = analysis

        items: list[VacancyListItem] = []
        for group in groups:
            if search_track is not None and processing == VacancyProcessingFilter.ALL:
                known = set().union(*(known_tracks_by_vacancy.get(member.id, set()) for member in group.members))
                state = user_states_by_key.get(group.presentation_key)
                for family in ("career", "side_work"):
                    if self.vacancy_user_state_repository.manual_priority_from_state(state, family) is not None:
                        known.add(family)
                if known and search_track not in known:
                    continue
                if not known and (search_track == "side_work" or any(member.id in unknown_outcome_vacancies for member in group.members)):
                    continue
            cohort_date = logical_vacancy_cohort_date(group)
            representative_analysis = latest_group_analysis(group, latest_analyses)
            group_outcome = self._group_outcome(group.members, outcomes_by_vacancy_id)

            member_analyses = [
                analysis
                for member in group.members
                for analysis in analyses_by_vacancy_id.get(member.id, [])
            ]
            group_applications = [
                application
                for member in group.members
                for application in applications_by_vacancy_id.get(member.id, [])
            ]
            current_application = self._current_application(group_applications)
            user_state = user_states_by_key.get(group.presentation_key)
            manual_priority = self.vacancy_user_state_repository.manual_priority_from_state(user_state, search_track or "career")
            first_seen_at = min(self._as_utc(member.first_seen_at) for member in group.members)
            semantic_snapshot = representative_analysis.semantic_snapshot or {} if representative_analysis is not None else {}
            track_value = semantic_snapshot.get("target_track")
            item = VacancyListItem(
                presentation_key=group.presentation_key,
                vacancy_id=group.representative.id,
                source=group.representative.source,
                external_id=group.representative.external_id,
                company=group.representative.company,
                title=group.representative.title,
                salary_text=group.representative.salary_text,
                location=group.representative.location,
                published_at=group.representative.published_at,
                first_seen_at=first_seen_at,
                url=group.representative.url,
                priority=representative_analysis.priority if representative_analysis is not None else None,
                effective_priority=(resolve_effective_priority(manual_priority, representative_analysis, search_track) if search_track is not None else manual_priority or (representative_analysis.priority if representative_analysis else None)),
                final_score=representative_analysis.final_score if representative_analysis is not None else None,
                track=track_value if isinstance(track_value, str) and track_value else None,
                summary=representative_analysis.summary if representative_analysis is not None else "",
                profile_ids=merge_profile_ids(member_analyses),
                run_id=representative_analysis.run_id if representative_analysis is not None else None,
                member_count=len(group.members),
                application_id=current_application.id if current_application is not None else None,
                application_status=current_application.status if current_application is not None else None,
                application_updated_at=(self._as_utc(current_application.updated_at) if current_application is not None else None),
                vacancy_status=user_state.vacancy_status if user_state is not None else VacancyStatus.ACTIVE,
                user_priority=manual_priority,
                user_comment=user_state.comment if user_state is not None else None,
                processing_state=(
                    group_outcome.processing_state
                    if group_outcome is not None
                    else VacancyProcessingState.ENRICHED
                    if representative_analysis is not None
                    else None
                ),
                preliminary_outcome=VacancyPreliminaryOutcomeRead.model_validate(group_outcome) if group_outcome is not None else None,
            )
            if self._matches_filters(
                item,
                cohort_date=cohort_date,
                member_analyses=member_analyses,
                date_from=date_from,
                date_to=date_to,
                priorities=priorities,
                track=track,
                profile_id=profile_id,
                application_status=application_status,
                vacancy_status=vacancy_status,
                user_priority=user_priority,
                processing=processing,
                preliminary_outcome=group_outcome,
                has_full_analysis=(any(member.id in latest_analyses for member in group.members) if search_track is not None else bool(member_analyses)),
                current_application=current_application,
                run_id=run_id,
                search=search,
                search_track=search_track,
            ):
                items.append(item)

        ordered_items = self._sort(items, sort=sort, sort_direction=sort_direction)
        return VacancyListResponse(
            items=ordered_items[offset : offset + limit],
            total=len(ordered_items),
            limit=limit,
            offset=offset,
        )

    def get(self, presentation_key: str, search_track: str = "career") -> VacancyDetail:
        group = self.find_group(presentation_key)
        member_ids = [member.id for member in group.members]
        analyses = self.analysis_repository.list_by_vacancy_ids_for_track(member_ids, search_track)
        outcomes_by_vacancy_id = self._latest_outcomes_by_vacancy_id(
            [outcome for outcome in self.preliminary_outcome_repository.list_by_vacancy_ids(member_ids) if outcome.search_track == search_track]
        )
        applications_by_vacancy_id = self._applications_by_vacancy_id(
            self.application_repository.list_by_vacancy_ids(member_ids)
        )
        latest_analyses = {analysis.vacancy_id: analysis for analysis in analyses}

        representative_analysis = latest_group_analysis(group, latest_analyses)
        group_outcome = self._group_outcome(group.members, outcomes_by_vacancy_id)

        member_analyses = analyses
        group_applications = [
            application
            for member in group.members
            for application in applications_by_vacancy_id.get(member.id, [])
        ]
        current_application = self._current_application(group_applications)
        member_by_id = {member.id: member for member in group.members}
        user_state = self.vacancy_user_state_repository.get_by_presentation_key(group.presentation_key)
        manual_priority = self.vacancy_user_state_repository.manual_priority_from_state(user_state, search_track)
        provenance = representative_analysis.provenance or {} if representative_analysis is not None else {}
        snapshot = representative_analysis.vacancy_snapshot or {} if representative_analysis is not None else {}
        semantic_snapshot = representative_analysis.semantic_snapshot or {} if representative_analysis is not None else {}
        deterministic_features = representative_analysis.deterministic_features or {} if representative_analysis is not None else {}
        track = semantic_snapshot.get("target_track")
        return VacancyDetail(
            effective_priority=resolve_effective_priority(manual_priority, representative_analysis, search_track),
            presentation_key=group.presentation_key,
            vacancy_id=group.representative.id,
            source=group.representative.source,
            external_id=group.representative.external_id,
            member_count=len(group.members),
            company=group.representative.company,
            title=group.representative.title,
            salary_text=group.representative.salary_text,
            location=group.representative.location,
            work_format=self._string_value(snapshot, "schedule_text"),
            working_hours=self._string_value(snapshot, "working_hours_text"),
            experience_min_years=self._integer_value(deterministic_features, "required_experience_min_years"),
            experience_max_years=self._integer_value(deterministic_features, "required_experience_max_years"),
            published_at=group.representative.published_at,
            first_seen_at=min(self._as_utc(member.first_seen_at) for member in group.members),
            last_seen_at=max(self._as_utc(member.last_seen_at) for member in group.members),
            url=group.representative.url,
            description=group.representative.description,
            skills=self._string_list(snapshot, "skills"),
            analysis=VacancyAnalysisDetail(
                priority=representative_analysis.priority if representative_analysis is not None else None,
                final_score=representative_analysis.final_score if representative_analysis is not None else None,
                relevance=representative_analysis.relevance if representative_analysis is not None else 0,
                track=track if isinstance(track, str) and track else None,
                summary=representative_analysis.summary if representative_analysis is not None else "",
                reason=representative_analysis.reason if representative_analysis is not None else "",
                risks=list(representative_analysis.risks or []) if representative_analysis is not None else [],
                hard_blockers=list(representative_analysis.hard_blockers or []) if representative_analysis is not None else [],
            ),
            preliminary_outcome=VacancyPreliminaryOutcomeRead.model_validate(group_outcome) if group_outcome is not None else None,
            profile_ids=merge_profile_ids(member_analyses),
            query_variant_ids=self._merge_provenance_values(member_analyses, "query_variant_ids"),
            provenance_tracks=self._merge_provenance_values(member_analyses, "tracks"),
            run_ids=self._run_ids(member_analyses),
            members=[
                VacancyCanonicalMember(
                    source=member.source,
                    external_id=member.external_id,
                    url=member.url,
                    title=member.title,
                    company=member.company,
                    location=member.location,
                    representative=member.id == group.representative.id,
                )
                for member in sorted(group.members, key=lambda member: (member.id != group.representative.id, member.id))
            ],
            applications=[
                VacancyApplicationDetail(
                    application=ApplicationService.to_read(application),
                    source=member_by_id[application.vacancy_id].source,
                    external_id=member_by_id[application.vacancy_id].external_id,
                    url=member_by_id[application.vacancy_id].url,
                    representative_member=application.vacancy_id == group.representative.id,
                    current=application.id == current_application.id if current_application is not None else False,
                )
                for application in self._ordered_applications(group_applications)
            ],
            user_state=VacancyUserStateRead(
                id=user_state.id if user_state is not None else None,
                presentation_key=group.presentation_key,
                user_priority=manual_priority,
                comment=user_state.comment if user_state is not None else None,
                vacancy_status=user_state.vacancy_status if user_state is not None else VacancyStatus.ACTIVE,
                created_at=self._as_utc(user_state.created_at) if user_state is not None else None,
                updated_at=self._as_utc(user_state.updated_at) if user_state is not None else None,
            ),
        )

    def delete(self, presentation_key: str) -> int:
        group = self.find_group(presentation_key)
        self._mark_group_deleted(group)
        self.vacancy_repository.session.commit()
        return group.representative.id

    def delete_many(self, presentation_keys: list[str]) -> dict[str, int]:
        unique_keys = list(dict.fromkeys(presentation_keys))
        result = {"requested_count": len(unique_keys), "deleted_count": 0, "already_deleted_count": 0, "not_found_count": 0}
        for presentation_key in unique_keys:
            try:
                group = self.find_group(presentation_key, include_deleted=True)
            except WebVacancyNotFoundError:
                result["not_found_count"] += 1
                continue
            if all(member.deleted_at is not None for member in group.members):
                result["already_deleted_count"] += 1
                continue
            self._mark_group_deleted(group)
            result["deleted_count"] += 1
        self.vacancy_repository.session.commit()
        return result

    def _mark_group_deleted(self, group) -> None:
        self.vacancy_repository.mark_deleted(group.members)

    def find_group(self, presentation_key: str, *, include_deleted: bool = False):
        if presentation_key.startswith("business:"):
            fingerprint = presentation_key.removeprefix("business:")
            if not fingerprint:
                raise WebVacancyNotFoundError
            members = self.vacancy_repository.list_by_business_fingerprints([fingerprint], include_deleted=include_deleted)
        else:
            source, separator, external_id = presentation_key.partition(":")
            if not separator or not source or not external_id:
                raise WebVacancyNotFoundError
            vacancy = self.vacancy_repository.get_by_source_external_id(source, external_id)
            members = [vacancy] if vacancy is not None and (include_deleted or vacancy.deleted_at is None) and vacancy.business_fingerprint is None else []

        for group in group_business_vacancies(members):
            if group.presentation_key == presentation_key:
                return group
        raise WebVacancyNotFoundError

    @staticmethod
    def _merge_provenance_values(analyses: Iterable[object], key: str) -> list[str]:
        values: list[str] = []
        for analysis in sorted(analyses, key=lambda item: (item.created_at, item.id)):
            source_values = (analysis.provenance or {}).get(key, [])
            if not isinstance(source_values, list):
                continue
            for value in source_values:
                if isinstance(value, str) and value and value not in values:
                    values.append(value)
        return values

    @staticmethod
    def _run_ids(analyses: Iterable[object]) -> list[str]:
        run_ids: list[str] = []
        for analysis in sorted(analyses, key=lambda item: (item.created_at, item.id)):
            if isinstance(analysis.run_id, str) and analysis.run_id not in run_ids:
                run_ids.append(analysis.run_id)
        return run_ids

    @staticmethod
    def _string_value(snapshot: dict, key: str) -> str | None:
        value = snapshot.get(key)
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _integer_value(snapshot: dict, key: str) -> int | None:
        value = snapshot.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @staticmethod
    def _string_list(snapshot: dict, key: str) -> list[str]:
        value = snapshot.get(key, [])
        return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []

    @staticmethod
    def _matches_filters(
        item: VacancyListItem,
        *,
        cohort_date: date | None,
        member_analyses: Iterable[object],
        date_from: date | None,
        date_to: date | None,
        priorities: list[VacancyAnalysisPriority] | None,
        track: str | None,
        profile_id: str | None,
        application_status: VacancyApplicationStatusFilter | None,
        vacancy_status: VacancyStatusFilter | None,
        user_priority: VacancyUserPriorityFilter | None,
        processing: VacancyProcessingFilter,
        preliminary_outcome,
        has_full_analysis: bool,
        current_application: Application | None,
        run_id: str | None,
        search: str | None,
        search_track: str | None,
    ) -> bool:
        if date_from is not None or date_to is not None:
            if cohort_date is None:
                return False
            if date_from is not None and cohort_date < date_from:
                return False
            if date_to is not None and cohort_date > date_to:
                return False
        if priorities and item.effective_priority not in {priority.value for priority in priorities}:
            return False
        if track and item.track != track:
            return False
        if profile_id and profile_id not in item.profile_ids:
            return False
        if not matches_application_filter(
            current_application,
            application_status.value if application_status is not None else None,
        ):
            return False
        if vacancy_status is not None and item.vacancy_status != vacancy_status:
            return False
        if user_priority is not None:
            if user_priority == VacancyUserPriorityFilter.NONE and item.user_priority is not None:
                return False
            if user_priority != VacancyUserPriorityFilter.NONE and item.user_priority != user_priority.value:
                return False
        if not WebVacancyListService._matches_processing_filter(
            processing,
            preliminary_outcome,
            has_full_analysis=has_full_analysis,
            is_manual=item.source == "manual" and search_track != "side_work",
        ):
            return False
        if run_id and not any(getattr(analysis, "run_id", None) == run_id for analysis in member_analyses):
            return False
        if search:
            normalized_search = search.casefold().strip()
            if normalized_search and normalized_search not in item.company.casefold() and normalized_search not in item.title.casefold():
                return False
        return True

    @staticmethod
    def _latest_outcomes_by_vacancy_id(outcomes):
        latest = {}
        for outcome in outcomes:
            current = latest.get(outcome.vacancy_id)
            if current is None or (outcome.updated_at, outcome.id) > (current.updated_at, current.id):
                latest[outcome.vacancy_id] = outcome
        return latest

    @staticmethod
    def _group_outcome(members, outcomes_by_vacancy_id):
        outcomes = [outcomes_by_vacancy_id.get(member.id) for member in members]
        outcomes = [outcome for outcome in outcomes if outcome is not None]
        if not outcomes:
            return None
        working = [outcome for outcome in outcomes if outcome.processing_state in {"preliminary_kept", "enriched"}]
        if working:
            return max(working, key=lambda outcome: (outcome.updated_at, outcome.id))
        errors = [outcome for outcome in outcomes if outcome.processing_state in {"enrichment_failed", "processing_failed"}]
        if errors:
            return max(errors, key=lambda outcome: (outcome.updated_at, outcome.id))
        return max(outcomes, key=lambda outcome: (outcome.updated_at, outcome.id))

    @staticmethod
    def _matches_processing_filter(
        processing: VacancyProcessingFilter,
        outcome,
        *,
        has_full_analysis: bool = False,
        is_manual: bool = False,
    ) -> bool:
        if processing == VacancyProcessingFilter.ALL:
            return True
        # A historical full analysis and a user-created manual vacancy are known
        # working records, even though they predate preliminary outcomes. Raw
        # records with neither remain unknown and require the all-history view.
        if outcome is None:
            return processing == VacancyProcessingFilter.WORKING and (has_full_analysis or is_manual)
        if processing == VacancyProcessingFilter.WORKING:
            return outcome.processing_state in {"preliminary_kept", "enriched"}
        if processing == VacancyProcessingFilter.REJECTED:
            return outcome.processing_state == "preliminary_rejected"
        return outcome.processing_state in {"enrichment_failed", "processing_failed"}

    @staticmethod
    def _applications_by_vacancy_id(applications: Iterable[Application]) -> dict[int, list[Application]]:
        result: dict[int, list[Application]] = {}
        for application in applications:
            result.setdefault(application.vacancy_id, []).append(application)
        return result

    @classmethod
    def _current_application(cls, applications: Iterable[Application]) -> Application | None:
        ordered = cls._ordered_applications(applications)
        return ordered[0] if ordered else None

    @classmethod
    def _ordered_applications(cls, applications: Iterable[Application]) -> list[Application]:
        return sorted(applications, key=lambda application: (cls._as_utc(application.updated_at), application.id), reverse=True)

    @staticmethod
    def _sort(
        items: list[VacancyListItem],
        *,
        sort: VacancyListSort,
        sort_direction: SortDirection,
    ) -> list[VacancyListItem]:
        direction = -1 if sort_direction == SortDirection.DESC else 1
        priority_order = {"P1": 0, "P2": 1, "P3": 2, "ALT": 3, "SP1": 0, "SP2": 1, "SP3": 2, None: 4}

        def sort_key(item: VacancyListItem) -> tuple:
            if sort == VacancyListSort.FINAL_SCORE:
                return (item.final_score is None, direction * (item.final_score or 0), item.presentation_key)
            if sort == VacancyListSort.PRIORITY:
                priority = item.effective_priority
                return (priority is None, direction * priority_order.get(priority, 4), item.presentation_key)
            timestamp = item.first_seen_at.timestamp()
            return (direction * timestamp, item.presentation_key)

        return sorted(items, key=sort_key)

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class WebVacancyNotFoundError(Exception):
    pass
