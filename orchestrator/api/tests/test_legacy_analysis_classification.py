from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.repositories.vacancy_analysis import VacancyAnalysisRepository
from app.scripts.classify_legacy_analyses import apply_manifest, backfill_pre_side_work
from app.models.application import Application


def test_legacy_classification_migration_and_fixed_manifest(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'legacy-analyses.db'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20261202_0001")
    engine = create_engine(database_url)
    now = datetime.now(timezone.utc)
    with engine.begin() as connection:
        connection.execute(text("PRAGMA foreign_keys=ON"))
        connection.execute(text("INSERT INTO vacancies (id,source,external_id,url,title,company,first_seen_at,last_seen_at,seen_count,collected_at,created_at,updated_at) VALUES (1,'hh','1','https://hh.ru/vacancy/1','Role','Company',:now,:now,1,:now,:now,:now)"), {"now": now})
        connection.execute(text("INSERT INTO vacancy_analyses (id,vacancy_id,run_id,provider,model,prompt_version,relevance,priority,summary,reason,created_at,updated_at) VALUES (1,1,'legacy-run','local','test','v1',8,'P3','summary','reason',:now,:now)"), {"now": now})

    command.upgrade(config, "head")
    command.upgrade(config, "head")
    manifest = [{"id": 1, "vacancy_id": 1, "run_id": "legacy-run"}]
    with Session(engine) as session:
        repo = VacancyAnalysisRepository(session)
        before = session.execute(text("SELECT run_id, priority, summary, reason, updated_at FROM vacancy_analyses WHERE id=1")).one()
        assert repo.latest_by_vacancy_ids_for_track([1], "career") == {}
        assert apply_manifest(session, manifest) == 1
        session.commit()
        assert session.execute(text("SELECT run_id, priority, summary, reason, updated_at FROM vacancy_analyses WHERE id=1")).one() == before
        assert repo.latest_by_vacancy_ids_for_track([1], "career")[1].priority == "P3"
        assert repo.latest_by_vacancy_ids_for_track([1], "side_work") == {}
        assert apply_manifest(session, manifest) == 1
        session.commit()

    with engine.begin() as connection:
        connection.execute(text("INSERT INTO vacancy_analyses (id,vacancy_id,run_id,provider,model,prompt_version,relevance,priority,summary,reason,created_at,updated_at) VALUES (2,1,'future-side','local','test','v1',8,'SP1','summary','reason',:now,:now)"), {"now": now})
    with Session(engine) as session:
        repo = VacancyAnalysisRepository(session)
        assert repo.latest_by_vacancy_ids_for_track([1], "career")[1].id == 1
        assert repo.latest_by_vacancy_ids_for_track([1], "side_work") == {}
        with pytest.raises(ValueError):
            apply_manifest(session, manifest + [{"id": 2, "vacancy_id": 1, "run_id": "future-side"}])
        session.rollback()
        assert session.execute(text("SELECT legacy_search_track FROM vacancy_analyses WHERE id=2")).scalar_one() is None
        assert session.execute(text("SELECT COUNT(*) FROM vacancy_analyses")).scalar_one() == 2
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO pipeline_runs (run_id,trigger_source,status,profile_ids,config_snapshot,started_at,created_at,updated_at) VALUES ('future-side','web_ui','completed','[\"side\"]','{\"search_track\":\"side_work\"}',:now,:now,:now)"), {"now": now})
    with Session(engine) as session:
        repo = VacancyAnalysisRepository(session)
        assert repo.latest_by_vacancy_ids_for_track([1], "career")[1].id == 1
        assert repo.latest_by_vacancy_ids_for_track([1], "side_work")[1].id == 2
        with pytest.raises(ValueError):
            apply_manifest(session, [{"id": 2, "vacancy_id": 1, "run_id": "future-side"}])
        session.rollback()
    with pytest.raises(RuntimeError, match="classifications exist"):
        command.downgrade(config, "20261202_0001")
    engine.dispose()


def test_one_time_backfill_dry_run_apply_and_side_work_guard(db_session, vacancy_payload, vacancy_analysis_payload):
    from app.models.pipeline_run import PipelineRun
    from app.models.vacancy_analysis import VacancyAnalysis
    from app.repositories.vacancy import VacancyRepository
    from app.schemas.vacancy import VacancyCreate

    db_session.execute(text("CREATE TABLE legacy_analysis_backfill_checkpoints (name VARCHAR(64) PRIMARY KEY, classified_count INTEGER NOT NULL)"))
    vacancy = VacancyRepository(db_session).create(VacancyCreate(**vacancy_payload))
    old = VacancyAnalysis(vacancy_id=vacancy.id, run_id="legacy", priority="P2", **vacancy_analysis_payload)
    db_session.add(old)
    db_session.commit()
    assert backfill_pre_side_work(db_session) == {"status": "dry_run", "eligible_count": 1}
    assert old.legacy_search_track is None
    db_session.rollback()
    assert backfill_pre_side_work(db_session, apply=True) == {"status": "applied", "classified_count": 1}
    db_session.commit()
    later = VacancyAnalysis(vacancy_id=vacancy.id, run_id="later", priority="P1", **vacancy_analysis_payload)
    db_session.add(later)
    db_session.commit()
    assert backfill_pre_side_work(db_session, apply=True) == {"status": "already_completed", "classified_count": 1}
    db_session.commit()
    db_session.refresh(later)
    assert later.legacy_search_track is None
    db_session.execute(text("DELETE FROM legacy_analysis_backfill_checkpoints"))
    db_session.add(PipelineRun(run_id="side", trigger_source="web_ui", status="completed", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    with pytest.raises(ValueError, match="Side Work"):
        backfill_pre_side_work(db_session, apply=True)
    db_session.rollback()
    db_session.refresh(later)
    assert later.legacy_search_track is None


def test_backfill_rejects_unlinked_side_priority_before_any_changes(db_session, vacancy_payload, vacancy_analysis_payload):
    from app.models.vacancy_analysis import VacancyAnalysis
    from app.repositories.vacancy import VacancyRepository
    from app.schemas.vacancy import VacancyCreate

    db_session.execute(text("CREATE TABLE legacy_analysis_backfill_checkpoints (name VARCHAR(64) PRIMARY KEY, classified_count INTEGER NOT NULL)"))
    vacancy = VacancyRepository(db_session).create(VacancyCreate(**vacancy_payload))
    career = VacancyAnalysis(vacancy_id=vacancy.id, run_id="legacy", priority="P2", **vacancy_analysis_payload)
    side = VacancyAnalysis(vacancy_id=vacancy.id, run_id="unlinked-side", priority="SP1", **vacancy_analysis_payload)
    db_session.add_all([career, side])
    db_session.commit()
    with pytest.raises(ValueError, match="Side Work"):
        backfill_pre_side_work(db_session, apply=True)
    db_session.rollback()
    db_session.refresh(career)
    assert career.legacy_search_track is None


def test_backfill_rejects_side_work_application(db_session, vacancy_payload):
    from app.repositories.vacancy import VacancyRepository
    from app.schemas.vacancy import VacancyCreate

    db_session.execute(text("CREATE TABLE legacy_analysis_backfill_checkpoints (name VARCHAR(64) PRIMARY KEY, classified_count INTEGER NOT NULL)"))
    vacancy = VacancyRepository(db_session).create(VacancyCreate(**vacancy_payload))
    db_session.add(Application(vacancy_id=vacancy.id, status="submitted", search_track="side_work"))
    db_session.commit()
    with pytest.raises(ValueError, match="Side Work application"):
        backfill_pre_side_work(db_session, apply=True)
    db_session.rollback()

