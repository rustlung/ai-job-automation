from types import SimpleNamespace

import pytest

from app.services.effective_priority import get_effective_priority


class Analyses:
    def __init__(self, values):
        self.values = values

    def latest_by_vacancy_ids_for_track(self, ids, track):
        return {ids[0]: SimpleNamespace(priority=self.values[track])} if track in self.values else {}


class States:
    def __init__(self, values):
        self.values = values

    def get_manual_priority(self, key, track):
        return self.values.get(track)


def test_effective_priority_is_track_specific_and_manual_first():
    analyses = Analyses({"career": "P3", "side_work": "SP2"})
    states = States({"career": "P1", "side_work": "SP1"})
    def get(track):
        return get_effective_priority(analyses, states, vacancy_id=1, presentation_key="hh:1", search_track=track)
    assert get("career") == "P1"
    assert get("side_work") == "SP1"
    states.values.pop("career")
    assert get("career") == "P3"
    states.values.pop("side_work")
    assert get("side_work") == "SP2"
    analyses.values.pop("side_work")
    assert get("side_work") is None
    analyses.values["side_work"] = "P1"
    with pytest.raises(ValueError):
        get("side_work")
