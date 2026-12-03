from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.vacancy_user_state import VacancyUserState
from app.schemas.vacancy_user_state import VacancyUserStateUpdate


class VacancyUserStateRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_by_presentation_key(self, presentation_key: str) -> VacancyUserState | None:
        return self.session.scalar(select(VacancyUserState).where(VacancyUserState.presentation_key == presentation_key))

    def list_by_presentation_keys(self, presentation_keys: list[str]) -> list[VacancyUserState]:
        if not presentation_keys:
            return []
        return list(self.session.scalars(select(VacancyUserState).where(VacancyUserState.presentation_key.in_(presentation_keys))).all())

    def create(self, presentation_key: str, update: VacancyUserStateUpdate) -> VacancyUserState:
        values = update.model_dump(exclude_unset=True)
        state = VacancyUserState(presentation_key=presentation_key, **values)
        self.session.add(state)
        self.session.flush()
        return state

    def update(self, state: VacancyUserState, update: VacancyUserStateUpdate) -> bool:
        changed = False
        values = update.model_dump(exclude_unset=True)
        if "user_priority" in values and state.career_priority_alt is not None:
            state.career_priority_alt = None
            changed = True
        for field, value in values.items():
            if getattr(state, field) != value:
                setattr(state, field, value)
                changed = True
        if changed:
            state.updated_at = datetime.now(timezone.utc)
            self.session.flush()
        return changed

    def get_manual_priority(self, presentation_key: str, search_track: str = "career") -> str | None:
        return self.manual_priority_from_state(self.get_by_presentation_key(presentation_key), search_track)

    @classmethod
    def manual_priority_from_state(cls, state: VacancyUserState | None, search_track: str = "career") -> str | None:
        cls._validate_priority(search_track, None)
        if state is None:
            return None
        if search_track == "career":
            return state.career_priority_alt or state.user_priority
        return state.side_work_priority

    def set_manual_priority(self, presentation_key: str, priority: str | None, search_track: str = "career") -> VacancyUserState:
        self._validate_priority(search_track, priority)
        state = self.get_by_presentation_key(presentation_key)
        if state is None:
            state = self.create(presentation_key, VacancyUserStateUpdate())
        previous = self.get_manual_priority(presentation_key, search_track)
        if previous == priority:
            return state
        if search_track == "career":
            state.user_priority = priority if priority != "ALT" else None
            state.career_priority_alt = "ALT" if priority == "ALT" else None
        else:
            state.side_work_priority = priority
        state.updated_at = datetime.now(timezone.utc)
        self.session.flush()
        return state

    @staticmethod
    def _validate_priority(search_track: str, priority: str | None) -> None:
        allowed = {"career": {"P1", "P2", "P3", "ALT"}, "side_work": {"SP1", "SP2", "SP3"}}
        if search_track not in allowed or (priority is not None and priority not in allowed[search_track]):
            raise ValueError("Invalid priority for search track")
