import json

import pytest
from pydantic import ValidationError

from app.services.side_work_prompts import (
    SIDE_WORK_FULL_PROMPT_VERSION,
    SIDE_WORK_FULL_RESPONSE_SCHEMA,
    SIDE_WORK_PRELIMINARY_PROMPT_VERSION,
    SIDE_WORK_PRELIMINARY_RESPONSE_SCHEMA,
    build_side_work_full_messages,
    build_side_work_preliminary_messages,
    SideWorkFullModelItem,
)


def test_side_work_prompt_versions_and_priority_contract_are_distinct():
    preliminary = build_side_work_preliminary_messages([])
    full = build_side_work_full_messages([])
    assert json.loads(preliminary[1]["content"])["prompt_version"] == SIDE_WORK_PRELIMINARY_PROMPT_VERSION
    assert json.loads(full[1]["content"])["prompt_version"] == SIDE_WORK_FULL_PROMPT_VERSION
    assert "отсутствие Python" in preliminary[0]["content"]
    assert "холодные звонки" in preliminary[0]["content"]
    assert "не выдумывай оплату" in full[0]["content"].lower()
    preliminary_item = SIDE_WORK_PRELIMINARY_RESPONSE_SCHEMA["properties"]["items"]["items"]
    full_item = SIDE_WORK_FULL_RESPONSE_SCHEMA["properties"]["items"]["items"]
    assert preliminary_item["properties"]["decision"]["enum"] == ["keep_main", "uncertain", "reject"]
    assert full_item["properties"]["priority"]["enum"] == ["SP1", "SP2", "SP3"]


@pytest.mark.parametrize("priority", ["P1", "P2", "P3", "ALT", "SP4"])
def test_side_work_full_contract_rejects_non_side_work_priority(priority):
    with pytest.raises(ValidationError):
        SideWorkFullModelItem(item_id=1, priority=priority, score=40, short_reason="reason", missing_information=[])
