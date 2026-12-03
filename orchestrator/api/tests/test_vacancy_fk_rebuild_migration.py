from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.repositories.vacancy_analysis import VacancyAnalysisRepository
from app.repositories.vacancy_user_state import VacancyUserStateRepository


def test_vacancy_rebuild_preserves_references_both_directions(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'rebuild.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = Config("alembic.ini")

    def enforce_fks(connection, _record):
        if connection.__class__.__module__.startswith("sqlite3"):
            connection.execute("PRAGMA foreign_keys=ON")

    event.listen(Engine, "connect", enforce_fks)
    engine = create_engine(database_url)
    try:
        command.upgrade(config, "20260910_0003")
        now = datetime.now(timezone.utc)
        with engine.begin() as connection:
            assert connection.scalar(text("PRAGMA foreign_keys")) == 1
            connection.execute(text("INSERT INTO vacancies (id,source,external_id,url,title,company,description,first_seen_at,last_seen_at,seen_count,collected_at,created_at,updated_at) VALUES (1,'hh','1','https://hh.ru/vacancy/1','Role','Company','Description',:now,:now,1,:now,:now,:now)"), {"now": now})
            connection.execute(text("INSERT INTO pipeline_runs (run_id,trigger_source,status,profile_ids,config_snapshot,started_at,created_at,updated_at) VALUES ('run-1','web_ui','completed','[\"python_expanded_search\"]','{}',:now,:now,:now)"), {"now": now})
            connection.execute(text("INSERT INTO vacancy_analyses (id,vacancy_id,run_id,provider,model,prompt_version,relevance,summary,reason,created_at,updated_at) VALUES (1,1,'run-1','local','test','v1',8,'summary','reason',:now,:now)"), {"now": now})
            connection.execute(text("INSERT INTO applications (id,vacancy_id,status,created_at,updated_at) VALUES (1,1,'submitted',:now,:now)"), {"now": now})
            connection.execute(text("INSERT INTO vacancy_user_states (id,presentation_key,user_priority,vacancy_status,created_at,updated_at) VALUES (1,'hh:1','P2','active',:now,:now)"), {"now": now})

        for revision in ("20260910_0004", "20260910_0003", "head", "head"):
            if revision == "20260910_0003":
                command.downgrade(config, revision)
            else:
                command.upgrade(config, revision)
            with engine.connect() as connection:
                for table in ("vacancies", "vacancy_analyses", "applications", "pipeline_runs", "vacancy_user_states"):
                    assert connection.scalar(text(f"SELECT COUNT(*) FROM {table}")) == 1
                assert connection.scalar(text("PRAGMA foreign_keys")) == 1
                assert connection.execute(text("PRAGMA foreign_key_check")).all() == []

        with Session(engine) as session:
            assert VacancyUserStateRepository(session).get_manual_priority("hh:1") == "P2"
            assert VacancyUserStateRepository(session).get_manual_priority("hh:1", "side_work") is None
            assert VacancyAnalysisRepository(session).latest_by_vacancy_ids_for_track([1], "career")[1].run_id == "run-1"
            with pytest.raises(IntegrityError):
                session.execute(text("UPDATE applications SET vacancy_id=999 WHERE id=1"))
            session.rollback()
    finally:
        engine.dispose()
        event.remove(Engine, "connect", enforce_fks)
        get_settings.cache_clear()


def test_application_track_upgrade_and_protected_downgrade(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'application-track.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20261202_0003")
    engine = create_engine(database_url)
    now = datetime.now(timezone.utc)
    try:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO vacancies (id,source,external_id,url,title,company,first_seen_at,last_seen_at,seen_count,collected_at,created_at,updated_at) VALUES (1,'hh','1','https://hh.ru/vacancy/1','Role','Company',:now,:now,1,:now,:now,:now)"), {"now": now})
            connection.execute(text("INSERT INTO applications (id,vacancy_id,status,created_at,updated_at) VALUES (1,1,'submitted',:now,:now)"), {"now": now})
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        with engine.begin() as connection:
            assert connection.scalar(text("SELECT search_track FROM applications WHERE id=1")) == "career"
            connection.execute(text("UPDATE applications SET search_track='side_work' WHERE id=1"))
        with pytest.raises(RuntimeError, match="Side Work applications"):
            command.downgrade(config, "20261202_0003")
        with engine.begin() as connection:
            assert connection.scalar(text("SELECT search_track FROM applications WHERE id=1")) == "side_work"
            assert connection.scalar(text("SELECT COUNT(*) FROM vacancies")) == 1
            connection.execute(text("UPDATE applications SET search_track='career' WHERE id=1"))
        command.downgrade(config, "20261202_0003")
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT search_track FROM applications WHERE id=1")) == "career"
    finally:
        engine.dispose()
        get_settings.cache_clear()


def test_preliminary_track_migration_and_backfill(tmp_path, monkeypatch):
    from app.scripts.classify_legacy_preliminary_outcomes import backfill_preliminary
    from app.services.web_vacancies import WebVacancyListService
    database_url = f"sqlite:///{tmp_path / 'preliminary-track.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20261203_0001")
    engine = create_engine(database_url)
    now = datetime.now(timezone.utc)
    try:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO vacancies (id,source,external_id,url,title,company,first_seen_at,last_seen_at,seen_count,collected_at,created_at,updated_at) VALUES (1,'hh','1','https://hh.ru/vacancy/1','Role','Company',:now,:now,1,:now,:now,:now)"), {"now": now})
            connection.execute(text("INSERT INTO vacancy_preliminary_outcomes (id,vacancy_id,run_id,outcome,outcome_source,processing_state,created_at,updated_at) VALUES (1,1,'orphan','rejected_by_ai','ai','preliminary_rejected',:now,:now)"), {"now": now})
        command.upgrade(config, "head")
        with Session(engine) as session:
            original_timestamps = session.execute(text("SELECT created_at,updated_at FROM vacancy_preliminary_outcomes WHERE id=1")).one()
            assert session.execute(text("SELECT search_track FROM vacancy_preliminary_outcomes WHERE id=1")).scalar_one() is None
            assert backfill_preliminary(session) == {"status": "dry_run", "eligible_count": 1}
            session.rollback()
            assert backfill_preliminary(session, apply=True) == {"status": "applied", "classified_count": 1}
            session.commit()
            session.execute(text("INSERT INTO vacancy_preliminary_outcomes (id,vacancy_id,run_id,outcome,outcome_source,processing_state,created_at,updated_at) VALUES (2,1,'future-unknown','keep_main','ai','preliminary_kept',:now,:now)"), {"now": now})
            session.commit()
            assert backfill_preliminary(session, apply=True) == {"status": "already_completed", "classified_count": 1}
            session.commit()
            row = session.execute(text("SELECT run_id,outcome,search_track FROM vacancy_preliminary_outcomes WHERE id=1")).one()
            assert tuple(row) == ("orphan", "rejected_by_ai", "career")
            assert session.execute(text("SELECT created_at,updated_at FROM vacancy_preliminary_outcomes WHERE id=1")).one() == original_timestamps
            assert WebVacancyListService(session).get("hh:1", "career").preliminary_outcome.run_id == "orphan"
            assert WebVacancyListService(session).get("hh:1", "side_work").preliminary_outcome is None
            assert session.execute(text("SELECT search_track FROM vacancy_preliminary_outcomes WHERE id=2")).scalar_one() is None
            session.execute(text("UPDATE vacancy_preliminary_outcomes SET search_track='side_work' WHERE id=2"))
            session.commit()
            session.execute(text("DELETE FROM legacy_analysis_backfill_checkpoints WHERE name='pre_side_work_preliminary_v1'"))
            session.commit()
            with pytest.raises(ValueError, match="Side Work"):
                backfill_preliminary(session, apply=True)
            session.rollback()
        with pytest.raises(RuntimeError, match="Side Work preliminary"):
            command.downgrade(config, "20261203_0001")
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT COUNT(*) FROM vacancy_preliminary_outcomes")) == 2
            assert connection.scalar(text("SELECT search_track FROM vacancy_preliminary_outcomes WHERE id=2")) == "side_work"
    finally:
        engine.dispose()
        get_settings.cache_clear()
