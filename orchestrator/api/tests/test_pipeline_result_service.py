from app.repositories.vacancy import VacancyRepository
from app.repositories.vacancy_analysis import VacancyAnalysisRepository
from app.schemas.pipeline_result import PipelineResultsCreate
from app.services.pipeline_result import PipelineResultService
from tests.test_pipeline_result_api import make_client, pipeline_payload
from app.models.pipeline_run import PipelineRun
import pytest


def test_pipeline_result_service_partial_item_failure_keeps_other_items(db_session, monkeypatch) -> None:
    payload = pipeline_payload()
    second = pipeline_payload(run_id="run-001", external_id="456")["items"][0]
    payload["items"].append(second)
    service = PipelineResultService(db_session)
    original_create = service.analysis_repository.create

    def create_with_one_failure(vacancy_id, analysis_input):
        if analysis_input.vacancy_snapshot["external_id"] == "456":
            raise RuntimeError("synthetic item failure")
        return original_create(vacancy_id, analysis_input)

    monkeypatch.setattr(service.analysis_repository, "create", create_with_one_failure)

    result = service.persist(PipelineResultsCreate(**payload))

    assert result.status == "completed_with_errors"
    assert result.stats.persisted_count == 1
    assert result.stats.failed_count == 1
    assert [item.status for item in result.items] == ["persisted", "failed"]
    assert VacancyRepository(db_session).count() == 1
    assert VacancyAnalysisRepository(db_session).count() == 1


@pytest.mark.parametrize("priority", ["SP1", "SP2", "SP3"])
def test_side_work_priority_persists_per_run(db_session, priority):
    db_session.add(PipelineRun(run_id="side", trigger_source="manual", status="running", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    career = pipeline_payload(run_id="career")
    side = pipeline_payload(run_id="side")
    side["items"][0]["priority"] = priority
    side["items"][0]["semantic_assessment"]["prompt_version"] = "side-work-full-v1"
    service = PipelineResultService(db_session)
    assert service.persist(PipelineResultsCreate(**career)).stats.persisted_count == 1
    assert service.persist(PipelineResultsCreate(**side)).stats.persisted_count == 1
    career_analysis = service.analysis_repository.list_by_run_id("career")[0]
    side_analysis = service.analysis_repository.list_by_run_id("side")[0]
    assert career_analysis.id != side_analysis.id
    assert career_analysis.priority == "P1"
    assert side_analysis.priority == priority
    assert side_analysis.run_id == "side"


@pytest.mark.parametrize("track,priority", [("career", "SP1"), ("side_work", "P1"), ("side_work", "ALT")])
def test_cross_track_priority_is_rejected(db_session, track, priority):
    db_session.add(PipelineRun(run_id="run-001", trigger_source="manual", status="running", profile_ids=["test"], config_snapshot={"search_track": track}))
    db_session.commit()
    payload = pipeline_payload()
    payload["items"][0]["priority"] = priority
    result = PipelineResultService(db_session).persist(PipelineResultsCreate(**payload))
    assert result.stats.failed_count == 1
    assert VacancyAnalysisRepository(db_session).count() == 0


def test_side_work_priority_passes_http_pipeline_contract(db_session):
    db_session.add(PipelineRun(run_id="side-http", trigger_source="manual", status="running", profile_ids=["side_data_tasks"], config_snapshot={"search_track": "side_work"}))
    db_session.commit()
    payload = pipeline_payload(run_id="side-http")
    payload["items"][0]["priority"] = "SP1"
    payload["items"][0]["semantic_assessment"]["prompt_version"] = "side-work-full-v1"
    with make_client(db_session) as client:
        response = client.post("/pipeline-results", json=payload)
        result = client.get("/pipeline-results/runs/side-http")
    assert response.status_code == 201
    assert response.json()["stats"]["persisted_count"] == 1
    assert result.json()["analyses"][0]["priority"] == "SP1"
