from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.application import Application
from app.models.pipeline_run import PipelineRun
from app.models.vacancy import Vacancy
from app.models.vacancy_analysis import VacancyAnalysis
from app.models.vacancy_user_state import VacancyUserState
from app.repositories.vacancy_user_state import VacancyUserStateRepository
from app.schemas.vacancy_user_state import VacancyUserStateUpdate
from app.services.vacancy_user_state import VacancyUserStateService


def test_track_priority_repository_isolation_and_legacy_calls(db_session):
    repository = VacancyUserStateRepository(db_session)
    state = repository.create("hh:1", VacancyUserStateUpdate(user_priority="P2"))
    repository.set_manual_priority("hh:1", "SP1", "side_work")
    assert repository.get_manual_priority("hh:1") == "P2"
    assert repository.get_manual_priority("hh:1", "side_work") == "SP1"
    updated = state.updated_at
    repository.set_manual_priority("hh:1", "SP1", "side_work")
    assert state.updated_at == updated
    repository.set_manual_priority("hh:1", "ALT", "career")
    assert repository.get_manual_priority("hh:1") == "ALT"
    assert repository.get_manual_priority("hh:1", "side_work") == "SP1"
    repository.set_manual_priority("hh:1", None, "career")
    assert repository.get_manual_priority("hh:1") is None
    assert repository.get_manual_priority("hh:1", "side_work") == "SP1"
    repository.update(state, VacancyUserStateUpdate(user_priority="P1"))
    assert repository.get_manual_priority("hh:1") == "P1"
    repository.set_manual_priority("hh:1", None, "side_work")
    assert repository.get_manual_priority("hh:1", "side_work") is None
    assert repository.get_manual_priority("hh:1") == "P1"
    for track, value in [("career", "SP1"), ("side_work", "P1"), ("unknown", None)]:
        with pytest.raises(ValueError):
            repository.set_manual_priority("hh:1", value, track)


def test_track_priority_service_and_legacy_service_are_compatible(db_session, vacancy_payload):
    from app.repositories.vacancy import VacancyRepository
    from app.schemas.vacancy import VacancyCreate

    VacancyRepository(db_session).create(VacancyCreate(**vacancy_payload))
    db_session.commit()
    key = f"{vacancy_payload['source']}:{vacancy_payload['external_id']}"
    service = VacancyUserStateService(db_session)
    service.update(key, VacancyUserStateUpdate(user_priority="P2"))
    service.set_manual_priority(key, "SP1", "side_work")
    assert service.get(key).user_priority == "P2"
    assert service.get_manual_priority(key) == "P2"
    assert service.get_manual_priority(key, "side_work") == "SP1"
    service.set_manual_priority(key, "ALT")
    assert service.get_manual_priority(key) == "ALT"
    assert service.get_manual_priority(key, "side_work") == "SP1"


def test_migration_with_existing_history_and_safe_downgrade(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'priority-migration.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20261113_0001")
    engine = create_engine(database_url)

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    now = datetime.now(timezone.utc)
    # Insert legacy rows with SQL because the current ORM includes new columns.
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO vacancies (id,source,external_id,url,title,company,first_seen_at,last_seen_at,seen_count,collected_at,created_at,updated_at) VALUES (1,'hh','1','https://hh.ru/vacancy/1','Role','Company',:now,:now,1,:now,:now,:now)"), {"now": now})
        connection.execute(text("INSERT INTO vacancy_user_states (id,presentation_key,user_priority,vacancy_status,created_at,updated_at) VALUES (1,'hh:1','P2','active',:now,:now)"), {"now": now})
        connection.execute(text("INSERT INTO applications (id,vacancy_id,status,created_at,updated_at) VALUES (1,1,'submitted',:now,:now)"), {"now": now})
        connection.execute(text("INSERT INTO vacancy_analyses (id,vacancy_id,run_id,provider,model,prompt_version,relevance,summary,reason,created_at,updated_at) VALUES (1,1,'run-1','local','test','v1',8,'summary','reason',:now,:now)"), {"now": now})
        connection.execute(text("INSERT INTO pipeline_runs (run_id,trigger_source,status,profile_ids,config_snapshot,started_at,created_at,updated_at) VALUES ('run-1','web_ui','completed','[]','{}',:now,:now,:now)"), {"now": now})

    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with Session(engine) as session:
        repository = VacancyUserStateRepository(session)
        assert repository.get_manual_priority("hh:1") == "P2"
        assert repository.get_manual_priority("hh:1", "side_work") is None
        repository.set_manual_priority("hh:1", "SP1", "side_work")
        session.commit()
        assert repository.get_manual_priority("hh:1") == "P2"
        assert repository.get_manual_priority("hh:1", "side_work") == "SP1"
        for model in (Vacancy, VacancyAnalysis, PipelineRun, Application):
            assert session.scalar(select(model)) is not None
        session.add(VacancyUserState(presentation_key="hh:1", vacancy_status="active"))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    with pytest.raises(RuntimeError, match="track-specific"):
        command.downgrade(config, "20261113_0001")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT user_priority FROM vacancy_user_states WHERE id=1")) == "P2"
        assert connection.scalar(text("SELECT side_work_priority FROM vacancy_user_states WHERE id=1")) == "SP1"
        for table in ("vacancies", "vacancy_analyses", "pipeline_runs", "applications"):
            assert connection.scalar(text(f"SELECT COUNT(*) FROM {table}")) == 1
    with engine.begin() as connection:
        connection.execute(text("UPDATE vacancy_user_states SET side_work_priority=NULL"))
    command.downgrade(config, "20261113_0001")
    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT user_priority FROM vacancy_user_states WHERE id=1")) == "P2"
        for table in ("vacancies", "vacancy_analyses", "pipeline_runs", "applications"):
            assert connection.scalar(text(f"SELECT COUNT(*) FROM {table}")) == 1
    with engine.begin() as connection:
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE vacancy_user_states SET side_work_priority='P1' WHERE id=1"))
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE vacancy_user_states SET career_priority_alt='SP1' WHERE id=1"))
    engine.dispose()
