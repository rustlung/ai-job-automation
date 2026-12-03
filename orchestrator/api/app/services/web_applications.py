from collections.abc import Iterable
from datetime import date

from sqlalchemy.orm import Session

from app.models.application import Application
from app.repositories.application import ApplicationRepository
from app.repositories.vacancy import VacancyRepository
from app.repositories.vacancy_analysis import VacancyAnalysisRepository
from app.repositories.vacancy_user_state import VacancyUserStateRepository
from app.schemas.application import ApplicationListItem, ApplicationListResponse, ApplicationStatus
from app.services.application import ApplicationService
from app.services.business_vacancy_grouping import group_business_vacancies, latest_group_analysis
from app.services.effective_priority import resolve_effective_priority


class WebApplicationListService:
    """Build paginated application rows with backend-owned vacancy presentation keys."""

    def __init__(self, session: Session) -> None:
        self.application_repository = ApplicationRepository(session)
        self.vacancy_repository = VacancyRepository(session)
        self.analysis_repository = VacancyAnalysisRepository(session)
        self.user_states = VacancyUserStateRepository(session)

    def list(
        self,
        *,
        status: ApplicationStatus | None,
        date_from: date | None,
        date_to: date | None,
        platform: str | None,
        search: str | None,
        limit: int,
        offset: int,
    ) -> ApplicationListResponse:
        vacancies = self.vacancy_repository.list_all(include_deleted=True)
        groups = group_business_vacancies(vacancies)
        group_by_vacancy_id = {
            member.id: group
            for group in groups
            for member in group.members
        }
        applications = self.application_repository.list_filtered(
            status=status.value if status is not None else None,
            date_from=date_from,
            date_to=date_to,
            platform=platform,
        )
        states = {state.presentation_key: state for state in self.user_states.list_by_presentation_keys([group.presentation_key for group in groups])}
        ids = [vacancy.id for vacancy in vacancies]
        analyses = {track: self.analysis_repository.latest_by_vacancy_ids_for_track(ids, track) for track in ("career", "side_work")}
        normalized_search = search.casefold().strip() if search else ""
        items: list[ApplicationListItem] = []
        for application in applications:
            group = group_by_vacancy_id.get(application.vacancy_id)
            if group is None:
                continue
            representative = group.representative
            if normalized_search and normalized_search not in representative.company.casefold() and normalized_search not in representative.title.casefold():
                continue
            items.append(
                ApplicationListItem(
                    **ApplicationService.to_read(application).model_dump(),
                    presentation_key=group.presentation_key,
                    company=representative.company,
                    title=representative.title,
                    vacancy_url=representative.url,
                    effective_priority=resolve_effective_priority(
                        self.user_states.manual_priority_from_state(states.get(group.presentation_key), application.search_track),
                        latest_group_analysis(group, analyses[application.search_track]), application.search_track,
                    ),
                )
            )
        return ApplicationListResponse(
            items=items[offset : offset + limit],
            total=len(items),
            limit=limit,
            offset=offset,
        )
