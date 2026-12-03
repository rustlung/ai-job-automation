from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database.session import get_db_session
from app.schemas.vacancy_user_state import VacancyUserStateRead, TrackVacancyUserStateUpdate, VacancyUserStateWriteResponse
from app.schemas.web import SearchTrack
from app.services.vacancy_user_state import VacancyUserStateDatabaseError, VacancyUserStateNotFoundError, VacancyUserStateService

router = APIRouter(prefix="/api", tags=["vacancy user states"])


def get_vacancy_user_state_service(db: Session = Depends(get_db_session)) -> VacancyUserStateService:
    return VacancyUserStateService(db)


@router.get("/vacancies/{presentation_key}/user-state", response_model=VacancyUserStateRead)
def get_vacancy_user_state(presentation_key: str, search_track: SearchTrack = SearchTrack.CAREER, service: VacancyUserStateService = Depends(get_vacancy_user_state_service)) -> VacancyUserStateRead:
    try:
        return service.get_for_track(presentation_key, search_track.value)
    except VacancyUserStateNotFoundError as exc:
        raise HTTPException(status_code=404, detail={"error_code": "vacancy_not_found"}) from exc


@router.patch("/vacancies/{presentation_key}/user-state", response_model=VacancyUserStateWriteResponse)
def patch_vacancy_user_state(
    presentation_key: str,
    update: TrackVacancyUserStateUpdate,
    search_track: SearchTrack = SearchTrack.CAREER,
    service: VacancyUserStateService = Depends(get_vacancy_user_state_service),
) -> VacancyUserStateWriteResponse:
    try:
        user_state = service.update_for_track(presentation_key, update, search_track.value)
        return VacancyUserStateWriteResponse(user_state=user_state)
    except VacancyUserStateNotFoundError as exc:
        raise HTTPException(status_code=404, detail={"error_code": "vacancy_not_found"}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"error_code": "invalid_track_priority"}) from exc
    except VacancyUserStateDatabaseError as exc:
        raise HTTPException(status_code=500, detail={"error_code": "vacancy_user_state_storage_failed"}) from exc
