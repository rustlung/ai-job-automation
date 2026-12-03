from contextlib import contextmanager
from datetime import datetime, timezone
import importlib
import inspect
from typing import Generator

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.routes.web import get_web_vacancy_list_service
from app.api.routes.vacancy_user_states import get_vacancy_user_state_service
from app.api.routes.applications import get_web_application_list_service
from app.main import app
from app.models.application import Application
from app.models.pipeline_run import PipelineRun
from app.models.vacancy import Vacancy
from app.models.vacancy_analysis import VacancyAnalysis
from app.models.vacancy_user_state import VacancyUserState
from app.schemas.manual_vacancy import ManualVacancyCreate
from app.services.web_vacancies import WebVacancyListService
from app.services.vacancy_user_state import VacancyUserStateService
from app.services.manual_vacancy import ManualVacancyService
from app.services.web_applications import WebApplicationListService


@contextmanager
def make_client(db_session) -> Generator[TestClient, None, None]:
    app.dependency_overrides[get_web_vacancy_list_service] = lambda: WebVacancyListService(db_session)
    app.dependency_overrides[get_web_application_list_service] = lambda: WebApplicationListService(db_session)
    app.dependency_overrides[get_vacancy_user_state_service] = lambda: VacancyUserStateService(db_session)
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def test_web_vacancy_service_imports_and_registers_the_api_route(db_session) -> None:
    module = importlib.import_module("app.services.web_vacancies")
    importlib.import_module("app.main")

    assert "from __future__ import annotations" in inspect.getsource(module).splitlines()[:3]
    assert isinstance(module.WebVacancyListService(db_session), WebVacancyListService)
    assert any(route.path == "/api/vacancies" for route in app.routes)


def test_list_and_detail_select_independent_search_track_priorities(db_session) -> None:
    vacancy = add_vacancy(db_session, external_id="track-1", company="Test", title="Role", fingerprint=None,
        url="https://hh.ru/vacancy/track-1", first_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        run_id="legacy-career", priority="P3")
    db_session.add(PipelineRun(run_id="side-run", trigger_source="web_ui", status="completed", profile_ids=["side"], config_snapshot={"search_track": "side_work"}))
    db_session.add(VacancyAnalysis(vacancy_id=vacancy.id, provider="ollama", model="test", prompt_version="side",
        run_id="side-run", priority="SP1", final_score=90, relevance=8, summary="side", reason="reason"))
    db_session.commit()
    with make_client(db_session) as client:
        career = client.get("/api/vacancies?processing=all").json()["items"][0]
        side = client.get("/api/vacancies?processing=all&search_track=side_work").json()["items"][0]
        career_detail = client.get("/api/vacancies/hh:track-1").json()
        side_detail = client.get("/api/vacancies/hh:track-1?search_track=side_work").json()
        assert client.patch("/api/vacancies/hh:track-1/user-state", json={"user_priority": "P1"}).status_code == 200
        assert client.patch("/api/vacancies/hh:track-1/user-state?search_track=side_work", json={"user_priority": "SP2"}).status_code == 200
        career_override = client.get("/api/vacancies?processing=all").json()["items"][0]
        side_override = client.get("/api/vacancies/hh:track-1?search_track=side_work").json()
        filtered_side = client.get("/api/vacancies?processing=all&search_track=side_work&priority=SP2&sort=priority&limit=1").json()
        filtered_career = client.get("/api/vacancies?processing=all&priority=P1").json()
        wrong_track = client.get("/api/vacancies?processing=all&search_track=side_work&priority=P1").json()
        assert client.get("/api/vacancies?search_track=other").status_code == 422
        assert client.get("/api/vacancies/hh:track-1?search_track=other").status_code == 422
    assert career["priority"] == career_detail["analysis"]["priority"] == "P3"
    assert side["priority"] == side_detail["analysis"]["priority"] == "SP1"
    assert career["effective_priority"] == career_detail["effective_priority"] == "P3"
    assert side["effective_priority"] == side_detail["effective_priority"] == "SP1"
    assert career_override["effective_priority"] == "P1"
    assert side_override["effective_priority"] == "SP2"
    assert filtered_side["total"] == 1 and filtered_side["items"][0]["effective_priority"] == "SP2"
    assert filtered_career["total"] == 1
    assert wrong_track["total"] == 0


def test_side_track_does_not_inherit_legacy_or_unscoped_analysis(db_session) -> None:
    vacancy = add_vacancy(db_session, external_id="career-only", company="Test", title="Role", fingerprint=None,
        url="https://hh.ru/vacancy/career-only", first_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        run_id="legacy-career", priority="P2")
    db_session.add(VacancyAnalysis(vacancy_id=vacancy.id, provider="ollama", model="test", prompt_version="legacy",
        run_id=None, priority="P1", relevance=8, summary="unscoped", reason="reason"))
    db_session.commit()
    with make_client(db_session) as client:
        items = client.get("/api/vacancies?processing=all&search_track=side_work").json()["items"]
        detail = client.get("/api/vacancies/hh:career-only?search_track=side_work").json()
    assert items == []
    assert detail["analysis"]["priority"] is None and detail["effective_priority"] is None


def test_group_projection_and_provenance_are_track_aware(db_session):
    from io import BytesIO
    from openpyxl import load_workbook
    from app.schemas.exports import ExportFormat, ExportRequest, VacancyExportFilters
    from app.schemas.statistics import StatisticsPeriod
    from app.services.exports import ExportService
    from app.services.statistics import VacancyStatisticsService
    from app.services.pipeline_result import PipelineResultService

    now = datetime(2026, 9, 1, tzinfo=timezone.utc)
    fingerprint = "c" * 64
    first = add_vacancy(db_session, external_id="group-1", company="Group", title="Role", fingerprint=fingerprint,
        url="https://samara.hh.ru/vacancy/group-1", first_seen_at=now, run_id="career-group", priority="P2", profiles=["ai_automation_keywords"])
    db_session.add(PipelineRun(run_id="side-group", trigger_source="web_ui", status="completed", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    second = add_vacancy(db_session, external_id="group-2", company="Group", title="Role", fingerprint=fingerprint,
        url="https://hh.ru/vacancy/group-2", first_seen_at=now, run_id="side-group", priority="SP1", profiles=["side_data_tasks"])
    analyses = db_session.scalars(select(VacancyAnalysis).where(VacancyAnalysis.vacancy_id.in_([first.id, second.id]))).all()
    for analysis in analyses:
        analysis.created_at = now
    db_session.add(VacancyAnalysis(vacancy_id=second.id, provider="ollama", model="test", prompt_version="legacy", run_id="orphan-career", legacy_search_track="career", priority="P3", final_score=30, relevance=3, summary="legacy", reason="legacy", created_at=datetime(2026, 8, 1, tzinfo=timezone.utc), provenance={"profile_ids": ["legacy-profile"]}))
    db_session.add(VacancyAnalysis(vacancy_id=second.id, provider="ollama", model="test", prompt_version="unknown", run_id="orphan-unknown", priority="P1", final_score=90, relevance=9, summary="unknown", reason="unknown", created_at=now, provenance={"profile_ids": ["unknown-profile"]}))
    db_session.add(Application(vacancy_id=second.id, search_track="side_work", status="submitted"))
    db_session.commit()
    key = f"business:{fingerprint}"
    run_results = PipelineResultService(db_session)
    side_grouped = run_results.get_grouped_run_results("side-group")
    career_grouped = run_results.get_grouped_run_results("career-group")
    assert side_grouped.analyses[0].priority == "SP1"
    assert career_grouped.analyses[0].priority == "P2"
    assert side_grouped.analyses[0].provenance["profile_ids"] == ["side_data_tasks"]
    with make_client(db_session) as client:
        side = client.get("/api/vacancies?search_track=side_work&processing=all&priority=SP1&sort=priority&limit=1").json()
        detail = client.get(f"/api/vacancies/{key}?search_track=side_work").json()
        career = client.get("/api/vacancies?search_track=career&processing=all&priority=P2").json()
        assert side["total"] == career["total"] == 1
        empty_page = client.get("/api/vacancies?search_track=side_work&processing=all&priority=SP1&sort=priority&limit=1&offset=1").json()
        assert empty_page["total"] == 1 and empty_page["items"] == []
        assert side["items"][0]["priority"] == detail["analysis"]["priority"] == "SP1"
        assert career["items"][0]["priority"] == "P2"
        assert client.get("/api/vacancies?search_track=career&processing=all&profile_id=side_data_tasks").json()["total"] == 0
        assert client.get("/api/vacancies?search_track=side_work&processing=all&profile_id=ai_automation_keywords").json()["total"] == 0
        assert client.get("/api/vacancies?search_track=career&processing=all&run_id=side-group").json()["total"] == 0
        assert client.get("/api/vacancies?search_track=side_work&processing=all&run_id=career-group").json()["total"] == 0
        assert client.get("/api/vacancies?search_track=side_work&processing=all&profile_id=side_data_tasks&run_id=side-group").json()["total"] == 1
        assert client.get("/api/vacancies?search_track=career&processing=all&profile_id=legacy-profile&run_id=orphan-career").json()["total"] == 1
        assert client.get("/api/vacancies?search_track=side_work&processing=all&profile_id=legacy-profile").json()["total"] == 0
        assert client.get("/api/vacancies?search_track=career&processing=all&profile_id=unknown-profile").json()["total"] == 0
        applications = client.get("/api/applications").json()["items"]
        assert applications[0]["effective_priority"] == "SP1"
        assert client.patch(f"/api/vacancies/{key}/user-state?search_track=side_work", json={"user_priority": "SP2"}).status_code == 200
        assert client.get(f"/api/vacancies/{key}?search_track=side_work").json()["effective_priority"] == "SP2"
        assert client.get(f"/api/vacancies/{key}").json()["effective_priority"] == "P2"
        assert client.get("/api/vacancies?search_track=side_work&processing=all&priority=SP2").json()["total"] == 1
        assert client.get("/api/vacancies?search_track=side_work&processing=all&priority=SP1").json()["total"] == 0
    request = ExportRequest(columns=["ai_priority", "user_priority"], vacancy_filters=VacancyExportFilters(search_track="side_work", processing="all"))
    exports = ExportService(db_session)
    dataset = exports.vacancies_dataset(request)
    assert dataset.rows == [["SP1", "SP2"]]
    csv, _ = exports.render(dataset, ExportFormat.CSV)
    xlsx, _ = exports.render(dataset, ExportFormat.XLSX)
    assert "SP1" in csv.decode("utf-8-sig")
    assert load_workbook(BytesIO(xlsx)).active.cell(2, 1).value == "SP1"
    stats = VacancyStatisticsService(db_session).get(period=StatisticsPeriod.ALL)
    assert stats.career_priorities["P2"] == 1 and stats.side_work_priorities["SP2"] == 1
    db_session.add(PipelineRun(run_id="side-tie", trigger_source="web_ui", status="completed", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.add(VacancyAnalysis(vacancy_id=first.id, provider="ollama", model="test", prompt_version="side", run_id="side-tie", priority="SP3", final_score=20, relevance=2, summary="tie", reason="tie", created_at=now))
    db_session.commit()
    with make_client(db_session) as client:
        tied = client.get(f"/api/vacancies/{key}?search_track=side_work").json()
    assert tied["analysis"]["priority"] == "SP3"
    assert tied["effective_priority"] == "SP2"


def add_vacancy(
    db_session,
    *,
    external_id: str,
    company: str,
    title: str,
    fingerprint: str | None,
    url: str,
    first_seen_at: datetime,
    run_id: str,
    priority: str = "P1",
    final_score: int = 85,
    profiles: list[str] | None = None,
    track: str = "main",
    description: str = "Полное описание вакансии",
    query_variant_ids: list[str] | None = None,
    provenance_tracks: list[str] | None = None,
    vacancy_snapshot: dict | None = None,
    deterministic_features: dict | None = None,
    risks: list[str] | None = None,
    hard_blockers: list[str] | None = None,
) -> Vacancy:
    if db_session.scalar(select(PipelineRun).where(PipelineRun.run_id == run_id)) is None:
        db_session.add(PipelineRun(run_id=run_id, trigger_source="web_ui", status="completed", profile_ids=profiles or ["ai_automation_keywords"], config_snapshot={}))
    vacancy = Vacancy(
        source="hh",
        external_id=external_id,
        url=url,
        title=title,
        company=company,
        location="Самара",
        salary_text="200 000 ₽",
        description=description,
        business_fingerprint=fingerprint,
        published_at=first_seen_at,
        first_seen_at=first_seen_at,
        last_seen_at=first_seen_at,
        seen_count=1,
        collected_at=first_seen_at,
    )
    db_session.add(vacancy)
    db_session.flush()
    db_session.add(
        VacancyAnalysis(
            vacancy_id=vacancy.id,
            provider="ollama",
            model="test",
            prompt_version="v4",
            run_id=run_id,
            final_score=final_score,
            priority=priority,
            relevance=8,
            summary=f"{title} summary",
            reason="test reason",
            semantic_snapshot={"target_track": track},
            deterministic_features=deterministic_features,
            vacancy_snapshot=vacancy_snapshot,
            provenance={
                "profile_ids": profiles or ["ai_automation_keywords"],
                "query_variant_ids": query_variant_ids or [],
                "tracks": provenance_tracks or [],
            },
            risks=risks,
            hard_blockers=hard_blockers,
        )
    )
    db_session.commit()
    return vacancy


def add_application(
    db_session,
    *,
    vacancy_id: int,
    status: str,
    updated_at: datetime,
    applied_at: datetime | None = None,
    platform: str | None = "hh",
) -> Application:
    application = Application(
        vacancy_id=vacancy_id,
        status=status,
        applied_at=applied_at,
        platform=platform,
        created_at=updated_at,
        updated_at=updated_at,
    )
    db_session.add(application)
    db_session.commit()
    db_session.refresh(application)
    return application


def test_global_vacancy_list_groups_regional_members_and_keeps_samara_representative(db_session) -> None:
    earlier = datetime(2026, 9, 1, 8, tzinfo=timezone.utc)
    add_vacancy(
        db_session,
        external_id="101",
        company="Solution",
        title="AI-разработчик",
        fingerprint="a" * 64,
        url="https://kazan.hh.ru/vacancy/101",
        first_seen_at=earlier,
        run_id="run-kazan",
        profiles=["ai_automation_keywords"],
    )
    add_vacancy(
        db_session,
        external_id="102",
        company="Solution",
        title="AI-разработчик",
        fingerprint="a" * 64,
        url="https://samara.hh.ru/vacancy/102",
        first_seen_at=datetime(2026, 9, 2, 8, tzinfo=timezone.utc),
        run_id="run-samara",
        profiles=["vibecoding_keywords"],
        final_score=90,
    )

    with make_client(db_session) as client:
        response = client.get("/api/vacancies")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["presentation_key"] == f"business:{'a' * 64}"
    assert item["external_id"] == "102"
    assert item["member_count"] == 2
    assert item["first_seen_at"].startswith("2026-09-01")
    assert item["profile_ids"] == ["ai_automation_keywords", "vibecoding_keywords"]


def test_global_vacancy_list_filters_group_provenance_and_paginates_logical_items(db_session) -> None:
    first = datetime(2026, 9, 1, 8, tzinfo=timezone.utc)
    add_vacancy(
        db_session,
        external_id="201",
        company="Alpha",
        title="Python Backend Developer",
        fingerprint="b" * 64,
        url="https://kazan.hh.ru/vacancy/201",
        first_seen_at=first,
        run_id="run-alpha",
        profiles=["python_backend_keywords"],
        final_score=80,
    )
    add_vacancy(
        db_session,
        external_id="202",
        company="Alpha",
        title="Python Backend Developer",
        fingerprint="b" * 64,
        url="https://izhevsk.hh.ru/vacancy/202",
        first_seen_at=datetime(2026, 9, 3, 8, tzinfo=timezone.utc),
        run_id="run-beta",
        profiles=["vibecoding_keywords"],
        final_score=70,
    )
    add_vacancy(
        db_session,
        external_id="203",
        company="Beta Labs",
        title="ML Engineer",
        fingerprint=None,
        url="https://hh.ru/vacancy/203",
        first_seen_at=datetime(2026, 9, 4, 8, tzinfo=timezone.utc),
        run_id="run-beta",
        priority="P2",
        final_score=95,
    )

    with make_client(db_session) as client:
        by_profile = client.get("/api/vacancies?profile_id=vibecoding_keywords&limit=1")
        by_run = client.get("/api/vacancies?run_id=run-beta")
        by_date = client.get("/api/vacancies?date_from=2026-09-02")
        by_search = client.get("/api/vacancies?search=beta&sort=final_score&sort_direction=desc")
        invalid_sort = client.get("/api/vacancies?sort=unsafe_sql")

    assert by_profile.status_code == 200
    assert by_profile.json()["total"] == 1
    assert by_profile.json()["items"][0]["company"] == "Alpha"
    assert by_run.json()["total"] == 2
    assert by_date.json()["total"] == 1
    assert by_search.json()["items"][0]["title"] == "ML Engineer"
    assert invalid_sort.status_code == 422


def test_non_groupable_vacancy_uses_canonical_presentation_key_and_priority_filter(db_session) -> None:
    add_vacancy(
        db_session,
        external_id="301",
        company="Gamma",
        title="QA Engineer",
        fingerprint=None,
        url="https://hh.ru/vacancy/301",
        first_seen_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        run_id="run-gamma",
        priority="ALT",
    )

    with make_client(db_session) as client:
        response = client.get("/api/vacancies?priority=ALT")

    assert response.status_code == 200
    assert response.json()["items"][0]["presentation_key"] == "hh:301"


def test_vacancy_list_accepts_nullable_analysis_semantic_snapshot(db_session) -> None:
    vacancy = add_vacancy(
        db_session,
        external_id="302",
        company="Nullable Analysis",
        title="Backend Developer",
        fingerprint=None,
        url="https://hh.ru/vacancy/302",
        first_seen_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        run_id="run-nullable-analysis",
    )
    analysis = db_session.scalar(select(VacancyAnalysis).where(VacancyAnalysis.vacancy_id == vacancy.id))
    analysis.semantic_snapshot = None
    db_session.commit()

    with make_client(db_session) as client:
        response = client.get("/api/vacancies?limit=25&offset=0&sort=first_seen&sort_direction=desc")

    assert response.status_code == 200
    assert response.json()["items"][0]["presentation_key"] == "hh:302"
    assert response.json()["items"][0]["track"] is None


def test_manual_vacancy_without_url_or_analysis_supports_list_filters_detail_and_user_state(db_session) -> None:
    created = ManualVacancyService(db_session).create(
        ManualVacancyCreate(
            company="Manual Co",
            title="Manual role",
            description="Useful manual description",
            origin="telegram",
            user_priority="P2",
            vacancy_status="archived",
            user_comment="Keep",
        )
    )
    encoded_key = created.presentation_key.replace(":", "%3A")

    with make_client(db_session) as client:
        listed = client.get("/api/vacancies?limit=25&offset=0&sort=first_seen&sort_direction=desc")
        by_status = client.get("/api/vacancies?vacancy_status=archived")
        by_priority = client.get("/api/vacancies?user_priority=P2")
        detail = client.get(f"/api/vacancies/{encoded_key}")
        user_state = client.get(f"/api/vacancies/{encoded_key}/user-state")

    assert listed.status_code == 200
    assert listed.json()["items"][0]["presentation_key"] == created.presentation_key
    assert listed.json()["items"][0]["url"] is None
    assert listed.json()["items"][0]["priority"] is None
    assert by_status.status_code == 200
    assert by_status.json()["total"] == 1
    assert by_priority.status_code == 200
    assert by_priority.json()["total"] == 1
    assert detail.status_code == 200
    assert detail.json()["presentation_key"] == created.presentation_key
    assert user_state.status_code == 200
    assert user_state.json()["presentation_key"] == created.presentation_key


def test_vacancy_api_delete_hides_logical_group_and_is_not_repeatable(db_session) -> None:
    created = ManualVacancyService(db_session).create(
        ManualVacancyCreate(company="Delete Co", title="Delete role", description="Delete me", origin="telegram")
    )
    encoded_key = created.presentation_key.replace(":", "%3A")

    with make_client(db_session) as client:
        deleted = client.delete(f"/api/vacancies/{encoded_key}")
        listed = client.get("/api/vacancies?limit=25&offset=0&sort=first_seen&sort_direction=desc")
        repeated = client.delete(f"/api/vacancies/{encoded_key}")

    assert deleted.status_code == 200
    assert deleted.json() == {"id": created.vacancy_id, "status": "deleted"}
    assert listed.status_code == 200
    assert listed.json()["items"] == []
    assert repeated.status_code == 404


def test_business_vacancy_detail_uses_samara_representative_and_group_provenance(db_session) -> None:
    add_vacancy(
        db_session,
        external_id="401",
        company="Solution",
        title="AI-разработчик",
        fingerprint="c" * 64,
        url="https://kazan.hh.ru/vacancy/401",
        first_seen_at=datetime(2026, 9, 1, 8, tzinfo=timezone.utc),
        run_id="run-kazan",
        profiles=["ai_automation_keywords"],
        query_variant_ids=["ai-ru"],
        provenance_tracks=["main"],
    )
    add_vacancy(
        db_session,
        external_id="402",
        company="Solution",
        title="AI-разработчик",
        fingerprint="c" * 64,
        url="https://samara.hh.ru/vacancy/402",
        first_seen_at=datetime(2026, 9, 2, 8, tzinfo=timezone.utc),
        run_id="run-samara",
        profiles=["vibecoding_keywords"],
        query_variant_ids=["vibe-builder"],
        provenance_tracks=["alternative"],
        description="Полное описание из сохраненной базы.\n\nВторой абзац.",
        vacancy_snapshot={"schedule_text": "Удалённо", "working_hours_text": "8 часов", "skills": ["Python", "FastAPI"]},
        deterministic_features={"required_experience_min_years": 1, "required_experience_max_years": 3},
        risks=["experience_stretch"],
        hard_blockers=["office_outside_samara"],
    )

    with make_client(db_session) as client:
        response = client.get(f"/api/vacancies/business:{'c' * 64}")

    assert response.status_code == 200
    body = response.json()
    assert body["external_id"] == "402"
    assert body["member_count"] == 2
    assert body["description"] == "Полное описание из сохраненной базы.\n\nВторой абзац."
    assert body["first_seen_at"].startswith("2026-09-01")
    assert body["analysis"]["track"] == "main"
    assert body["analysis"]["risks"] == ["experience_stretch"]
    assert body["profile_ids"] == ["ai_automation_keywords", "vibecoding_keywords"]
    assert body["query_variant_ids"] == ["ai-ru", "vibe-builder"]
    assert body["provenance_tracks"] == ["main", "alternative"]
    assert body["run_ids"] == ["run-kazan", "run-samara"]
    assert body["work_format"] == "Удалённо"
    assert body["experience_min_years"] == 1
    assert body["skills"] == ["Python", "FastAPI"]
    assert body["members"][0]["representative"] is True
    assert body["members"][0]["external_id"] == "402"


def test_non_groupable_vacancy_detail_and_missing_key(db_session) -> None:
    add_vacancy(
        db_session,
        external_id="501",
        company="Gamma",
        title="QA Engineer",
        fingerprint=None,
        url="https://hh.ru/vacancy/501",
        first_seen_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        run_id="run-gamma",
        priority="ALT",
    )

    with make_client(db_session) as client:
        canonical = client.get("/api/vacancies/hh:501")
        missing = client.get("/api/vacancies/business:not-found")

    assert canonical.status_code == 200
    assert canonical.json()["presentation_key"] == "hh:501"
    assert canonical.json()["member_count"] == 1
    assert canonical.json()["members"][0]["representative"] is True
    assert missing.status_code == 404
    assert missing.json()["detail"]["error_code"] == "vacancy_not_found"


def test_vacancy_list_and_detail_use_latest_application_across_regional_members(db_session) -> None:
    historical = add_vacancy(
        db_session,
        external_id="601",
        company="Solution",
        title="AI Developer",
        fingerprint="d" * 64,
        url="https://kazan.hh.ru/vacancy/601",
        first_seen_at=datetime(2026, 9, 1, 8, tzinfo=timezone.utc),
        run_id="run-kazan",
    )
    representative = add_vacancy(
        db_session,
        external_id="602",
        company="Solution",
        title="AI Developer",
        fingerprint="d" * 64,
        url="https://samara.hh.ru/vacancy/602",
        first_seen_at=datetime(2026, 9, 2, 8, tzinfo=timezone.utc),
        run_id="run-samara",
    )
    old_application = add_application(
        db_session,
        vacancy_id=historical.id,
        status="submitted",
        updated_at=datetime(2026, 9, 3, 8, tzinfo=timezone.utc),
    )
    current_application = add_application(
        db_session,
        vacancy_id=historical.id,
        status="rejected",
        updated_at=datetime(2026, 9, 4, 8, tzinfo=timezone.utc),
    )

    with make_client(db_session) as client:
        applied = client.get("/api/vacancies?application_status=submitted")
        response_received = client.get("/api/vacancies?application_status=response_received")
        listed = client.get("/api/vacancies?application_status=rejected")
        none = client.get("/api/vacancies?application_status=none")
        detail = client.get(f"/api/vacancies/business:{'d' * 64}")

    assert listed.status_code == 200
    assert applied.json()["total"] == 1
    assert response_received.json()["total"] == 1
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["application_id"] == current_application.id
    assert listed.json()["items"][0]["application_status"] == "rejected"
    assert none.json()["total"] == 0
    assert detail.json()["external_id"] == representative.external_id
    assert [item["application"]["id"] for item in detail.json()["applications"]] == [current_application.id, old_application.id]
    assert detail.json()["applications"][0]["current"] is True
    assert detail.json()["applications"][0]["external_id"] == historical.external_id


def test_application_list_uses_grouped_presentation_keys_and_filters(db_session) -> None:
    vacancy = add_vacancy(
        db_session,
        external_id="701",
        company="Gamma",
        title="Backend Developer",
        fingerprint=None,
        url="https://hh.ru/vacancy/701",
        first_seen_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        run_id="run-gamma",
    )
    application = add_application(
        db_session,
        vacancy_id=vacancy.id,
        status="interview",
        updated_at=datetime(2026, 9, 6, 8, tzinfo=timezone.utc),
        applied_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        platform="hh",
    )

    with make_client(db_session) as client:
        listed = client.get("/api/applications?status=interview&date_from=2026-09-05&platform=hh&limit=1")
        empty = client.get("/api/applications?status=rejected")

    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == application.id
    assert listed.json()["items"][0]["presentation_key"] == "hh:701"
    assert listed.json()["items"][0]["company"] == "Gamma"
    assert empty.json()["items"] == []


def test_application_list_accepts_manual_vacancy_without_url(db_session) -> None:
    created = ManualVacancyService(db_session).create(
        ManualVacancyCreate(
            company="Manual Co",
            title="Manual role",
            description="Useful manual description",
            origin="direct_contact",
        )
    )
    application = add_application(
        db_session,
        vacancy_id=created.vacancy_id,
        status="submitted",
        updated_at=datetime(2026, 9, 6, 8, tzinfo=timezone.utc),
        platform=None,
    )

    with make_client(db_session) as client:
        response = client.get("/api/applications?limit=25&offset=0")

    assert response.status_code == 200
    assert response.json()["items"][0]["id"] == application.id
    assert response.json()["items"][0]["presentation_key"] == created.presentation_key
    assert response.json()["items"][0]["vacancy_url"] is None


def test_application_list_paginates_multiple_canonical_records(db_session) -> None:
    first_vacancy = add_vacancy(
        db_session,
        external_id="801",
        company="First",
        title="First role",
        fingerprint=None,
        url="https://hh.ru/vacancy/801",
        first_seen_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        run_id="run-first",
    )
    second_vacancy = add_vacancy(
        db_session,
        external_id="802",
        company="Second",
        title="Second role",
        fingerprint=None,
        url="https://hh.ru/vacancy/802",
        first_seen_at=datetime(2026, 9, 5, 8, tzinfo=timezone.utc),
        run_id="run-second",
    )
    first = add_application(
        db_session,
        vacancy_id=first_vacancy.id,
        status="submitted",
        updated_at=datetime(2026, 9, 6, 8, tzinfo=timezone.utc),
    )
    second = add_application(
        db_session,
        vacancy_id=second_vacancy.id,
        status="submitted",
        updated_at=datetime(2026, 9, 7, 8, tzinfo=timezone.utc),
    )

    with make_client(db_session) as client:
        first_page = client.get("/api/applications?limit=1&offset=0")
        second_page = client.get("/api/applications?limit=1&offset=1")

    assert first_page.status_code == 200
    assert first_page.json()["total"] == 2
    assert first_page.json()["items"][0]["id"] == second.id
    assert second_page.json()["items"][0]["id"] == first.id


def test_group_user_state_is_stable_across_regional_members_and_filters(db_session) -> None:
    historical = add_vacancy(
        db_session, external_id="901", company="Stateful", title="AI Engineer", fingerprint="e" * 64,
        url="https://kazan.hh.ru/vacancy/901", first_seen_at=datetime(2026, 9, 1, 8, tzinfo=timezone.utc), run_id="run-kazan",
    )
    representative = add_vacancy(
        db_session, external_id="902", company="Stateful", title="AI Engineer", fingerprint="e" * 64,
        url="https://samara.hh.ru/vacancy/902", first_seen_at=datetime(2026, 9, 2, 8, tzinfo=timezone.utc), run_id="run-samara",
    )
    key = f"business:{'e' * 64}"
    db_session.add(VacancyUserState(presentation_key=key, user_priority="P3", comment="manual feedback", vacancy_status="archived"))
    db_session.commit()

    with make_client(db_session) as client:
        listed = client.get("/api/vacancies?vacancy_status=archived&user_priority=P3")
        detail = client.get(f"/api/vacancies/{key}")
        updated = client.patch(f"/api/vacancies/{key}/user-state", json={"user_priority": None, "comment": None, "vacancy_status": "closed"})
        none = client.get("/api/vacancies?user_priority=none")

    assert historical.id != representative.id
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["external_id"] == representative.external_id
    assert listed.json()["items"][0]["user_priority"] == "P3"
    assert listed.json()["items"][0]["user_comment"] == "manual feedback"
    assert detail.json()["user_state"]["comment"] == "manual feedback"
    assert updated.status_code == 200
    assert updated.json()["user_state"]["user_priority"] is None
    assert updated.json()["user_state"]["comment"] is None
    assert updated.json()["user_state"]["vacancy_status"] == "closed"
    assert "crm_sync" not in updated.json()
    assert none.json()["total"] == 1


def test_lazy_user_state_defaults_and_rejects_invalid_values(db_session) -> None:
    vacancy = add_vacancy(
        db_session, external_id="903", company="Defaults", title="Backend", fingerprint=None,
        url="https://hh.ru/vacancy/903", first_seen_at=datetime(2026, 9, 1, 8, tzinfo=timezone.utc), run_id="run-default",
    )
    with make_client(db_session) as client:
        state = client.get("/api/vacancies/hh:903/user-state")
        invalid_priority = client.patch("/api/vacancies/hh:903/user-state", json={"user_priority": "SP1"})
        invalid_status = client.patch("/api/vacancies/hh:903/user-state", json={"vacancy_status": None})

    assert vacancy.id
    assert state.json() == {"id": None, "presentation_key": "hh:903", "user_priority": None, "comment": None, "vacancy_status": "active", "created_at": None, "updated_at": None}
    assert invalid_priority.status_code == 422
    assert invalid_status.status_code == 422


def test_user_state_api_track_priorities_are_independent(db_session) -> None:
    add_vacancy(db_session, external_id="904", company="Test", title="Role", fingerprint=None,
                url="https://hh.ru/vacancy/904", first_seen_at=datetime(2026, 9, 1, tzinfo=timezone.utc), run_id="run-1")
    with make_client(db_session) as client:
        career = client.patch("/api/vacancies/hh:904/user-state", json={"user_priority": "ALT"})
        side = client.patch("/api/vacancies/hh:904/user-state?search_track=side_work", json={"user_priority": "SP1"})
        career_read = client.get("/api/vacancies/hh:904/user-state")
        side_read = client.get("/api/vacancies/hh:904/user-state?search_track=side_work")
        invalid = client.patch("/api/vacancies/hh:904/user-state?search_track=side_work", json={"user_priority": "P1"})
        invalid_track = client.get("/api/vacancies/hh:904/user-state?search_track=unknown")
    assert career.status_code == side.status_code == 200
    assert career_read.json()["user_priority"] == "ALT"
    assert side_read.json()["user_priority"] == "SP1"
    assert invalid.status_code == invalid_track.status_code == 422
