from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app


def test_search_profiles_endpoint_returns_registry_derived_safe_metadata(monkeypatch) -> None:
    monkeypatch.setenv("HH_AI_RESUME_SEARCH_URL", "https://hh.ru/search/vacancy?resume=private-resume-id")
    get_settings.cache_clear()
    client = TestClient(app)

    response = client.get("/hh/search-profiles")

    assert response.status_code == 200
    profiles = response.json()["profiles"]
    assert any(profile["id"] == "ai_resume_recommendations" and profile["enabled"] for profile in profiles)
    assert set(profiles[0]) == {"id", "name", "track", "search_track", "source_type", "enabled", "user_selectable", "is_test"}
    assert all(profile["search_track"] == "career" for profile in profiles if not profile["id"].startswith(("side_", "test_side_")))
    assert sum(profile["search_track"] == "side_work" for profile in profiles) == 7
    by_id = {profile["id"]: profile for profile in profiles}
    assert by_id["ai_resume_recommendations"]["user_selectable"] is True
    assert by_id["ai_resume_recommendations"]["is_test"] is False
    assert by_id["ai_expanded_search"]["enabled"] is True
    assert by_id["ai_expanded_search"]["user_selectable"] is False
    assert by_id["test_resume_recommendations"]["is_test"] is True
    assert by_id["test_expanded_search"]["is_test"] is True
    assert by_id["side_ai_development"]["search_track"] == "side_work"
    assert by_id["test_side_data_tasks"]["is_test"] is True
    assert by_id["test_side_data_tasks"]["enabled"] is True
    assert all(profile["enabled"] and profile["user_selectable"] for profile in profiles if profile["search_track"] == "side_work")
    body = response.text
    assert "private-resume-id" not in body
    assert "query_variants" not in body
    assert "base_url" not in body
    get_settings.cache_clear()
