from app.repositories.vacancy_analysis import VacancyAnalysisRepository
from app.repositories.vacancy_user_state import VacancyUserStateRepository


def get_effective_priority(
    analysis_repository: VacancyAnalysisRepository,
    user_state_repository: VacancyUserStateRepository,
    *,
    vacancy_id: int,
    presentation_key: str,
    search_track: str = "career",
) -> str | None:
    manual = user_state_repository.get_manual_priority(presentation_key, search_track)
    analysis = analysis_repository.latest_by_vacancy_ids_for_track([vacancy_id], search_track).get(vacancy_id)
    return resolve_effective_priority(manual, analysis, search_track)


def resolve_effective_priority(manual: str | None, analysis, search_track: str) -> str | None:
    allowed = {"career": {"P1", "P2", "P3", "ALT"}, "side_work": {"SP1", "SP2", "SP3"}}
    if search_track not in allowed:
        raise ValueError("Invalid search track")
    if manual is not None:
        if manual not in allowed[search_track]:
            raise ValueError("Invalid manual priority for search track")
        return manual
    if analysis is None or analysis.priority is None:
        return None
    if analysis.priority not in allowed[search_track]:
        raise ValueError("Invalid analysis priority for search track")
    return analysis.priority
