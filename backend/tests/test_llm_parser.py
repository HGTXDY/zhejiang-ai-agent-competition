import json

import pytest

from app.parser import LLMParserAdapter, RecipeParser
from app.parser.adapter import ParsedTaskError
from app.parser.llm import extract_json_array


def _recipe(steps: list[str]) -> dict:
    return {
        "schema_version": "1.0",
        "recipe_id": "steamed_fish",
        "name": "清蒸鲈鱼",
        "ingredients": ["鲈鱼", "葱", "姜"],
        "steps_text": steps,
        "source": "test",
    }


class FakeClient:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def complete(self, system: str, user: str) -> str:
        assert "device_type" in system or "设备" in system
        return self.reply


def _parse(reply: str, *, steps: list[str] | None = None):
    steps = steps or ["鲈鱼处理干净后加入葱姜。", "放入蒸箱，普通蒸100度8分钟后取出装盘。"]
    return RecipeParser(LLMParserAdapter(FakeClient(reply)), provider="llm").parse(_recipe(steps))


def test_llm_fields_are_overlaid_onto_a_valid_task():
    reply = json.dumps(
        [
            {
                "source_step_index": 0,
                "device_type": None,
                "duration_sec": 300,
                "manual_required": True,
                "manual_duration_sec": 180,
                "manual_segments": [{"offset_sec": 0, "duration_sec": 180, "action": "处理腌制"}],
                "predecessors": [],
                "interruptible": False,
                "confidence": 0.9,
            },
            {
                "source_step_index": 1,
                "device_type": "steamer",
                "mode": "normal_steam",
                "temperature_c": 100,
                "duration_sec": 480,
                "manual_required": True,
                "manual_duration_sec": 60,
                "predecessors": [0],
                "interruptible": False,
                "confidence": 0.95,
            },
        ]
    )
    tasks = _parse(reply).tasks

    steam = tasks[1]
    assert steam["resource_type"] == "hybrid"
    assert steam["device_requirement"]["device_type"] == "steamer"
    assert steam["device_requirement"]["mode"] == "normal_steam"
    assert steam["device_requirement"]["temperature_c"] == 100
    assert steam["duration_sec"] == 480
    assert steam["manual_required"] is True
    assert steam["field_status"]["temperature_c"] == "provided"
    assert steam["confidence"] == 0.95


def test_unconfigured_adapter_raises():
    adapter = LLMParserAdapter(client=None)
    with pytest.raises(ParsedTaskError, match="not configured"):
        adapter.parse(_recipe(["步骤"]))


def test_invalid_predecessors_are_ignored_not_propagated():
    # Step 1 references a non-existent step 9; the reference must be dropped so
    # the task set remains schedulable rather than failing downstream.
    reply = json.dumps(
        [
            {"source_step_index": 0, "predecessors": []},
            {"source_step_index": 1, "predecessors": [9]},
        ]
    )
    tasks = _parse(reply).tasks
    assert tasks[1]["predecessors"] == []


def test_llm_nonlinear_dependency_is_respected():
    steps = [
        "鸡翅洗净划刀。",
        "烤箱预热180度。",
        "鸡翅放入烤箱180度烤15分钟。",
    ]
    reply = json.dumps(
        [
            {"source_step_index": 0, "predecessors": []},
            {"source_step_index": 1, "predecessors": []},
            # Step 2 depends on step 0 and step 1, not just the previous step.
            {"source_step_index": 2, "predecessors": [0, 1]},
        ]
    )
    tasks = _parse(reply, steps=steps).tasks
    assert tasks[2]["predecessors"] == [tasks[0]["task_id"], tasks[1]["task_id"]]


def test_malformed_llm_output_falls_back_to_deterministic_baseline():
    # The model answers with prose and no array: parsing raises rather than
    # inventing tasks, so the caller can retry with the deterministic path.
    with pytest.raises(ParsedTaskError, match="no JSON array"):
        _parse("抱歉，我无法解析。")


def test_extract_json_array_handles_fenced_and_wrapped_output():
    assert extract_json_array("```json\n[1, 2]\n```") == [1, 2]
    assert extract_json_array('{"tasks": [{"a": 1}]}') == [{"a": 1}]
    with pytest.raises(ParsedTaskError):
        extract_json_array("no json here")


def test_llm_adapter_output_passes_full_v1_validation():
    reply = json.dumps(
        [
            {"source_step_index": 0, "device_type": None, "manual_required": True},
            {
                "source_step_index": 1,
                "device_type": "steamer",
                "mode": "normal_steam",
                "temperature_c": 100,
                "duration_sec": 480,
            },
        ]
    )
    result = _parse(reply)
    assert result.provider == "llm"
    assert all(task["schema_version"] == "1.0" for task in result.tasks)


def _schedule_parsed_tasks(tasks):
    from app.parser import default_device_config
    from app.scheduler import schedule

    return schedule(
        {
            "schema_version": "1.0",
            "request_id": "llm_parse_schedule_regression",
            "tasks": list(tasks),
            "device_config": default_device_config(),
        }
    )


def test_unsupported_llm_device_mode_keeps_deterministic_baseline():
    reply = json.dumps([
        {
            "source_step_index": 0,
            "device_type": "oven",
            "mode": "roast",
            "temperature_c": 180,
            "duration_sec": 900,
        }
    ])
    result = _parse(reply, steps=["放入烤箱180度烘烤15分钟。"])
    task = result.tasks[0]

    assert task["device_requirement"]["mode"] == "bake"
    assert task["field_status"]["device_mode"] == "inferred"
    assert _schedule_parsed_tasks(result.tasks)["solver"]["status"] in {"OPTIMAL", "FEASIBLE"}



def test_model_cannot_change_deterministic_device_type():
    reply = json.dumps([
        {
            "source_step_index": 0,
            "device_type": "oven",
            "mode": "normal_steam",
            "duration_sec": 480,
        }
    ])
    result = _parse(reply, steps=["放入蒸箱，普通蒸100度8分钟。"])
    requirement = result.tasks[0]["device_requirement"]

    assert requirement["device_type"] == "steamer"
    assert requirement["mode"] == "normal_steam"
    assert result.tasks[0]["field_status"]["device_type"] == "inferred"


def test_llm_added_device_gets_capacity_and_schedules_directly():
    reply = json.dumps(
        [
            {
                "source_step_index": 0,
                "device_type": "steamer",
                "mode": "normal_steam",
                "temperature_c": 100,
                "duration_sec": 600,
                "manual_required": False,
                "manual_duration_sec": 0,
                "manual_segments": [],
                "predecessors": [],
            }
        ]
    )
    result = _parse(reply, steps=["放入设备中处理十分钟。"])
    task = result.tasks[0]

    assert task["device_requirement"] == {
        "device_type": "steamer",
        "mode": "normal_steam",
        "temperature_c": 100,
        "capacity_units": 1,
    }
    assert _schedule_parsed_tasks(result.tasks)["solver"]["status"] in {"OPTIMAL", "FEASIBLE"}


def test_llm_shorter_duration_reconciles_inherited_manual_segments():
    reply = json.dumps(
        [
            {
                "source_step_index": 0,
                "duration_sec": 300,
                "predecessors": [],
            }
        ]
    )
    result = _parse(
        reply,
        steps=["放入蒸箱，普通蒸100度8分钟后取出装盘。"],
    )
    task = result.tasks[0]

    assert task["duration_sec"] == 300
    assert all(
        segment["offset_sec"] + segment["duration_sec"] <= task["duration_sec"]
        for segment in task["manual_segments"]
    )
    assert _schedule_parsed_tasks(result.tasks)["solver"]["status"] in {"OPTIMAL", "FEASIBLE"}


def test_llm_manual_false_clears_inherited_manual_fields_and_schedules():
    reply = json.dumps(
        [
            {
                "source_step_index": 0,
                "manual_required": False,
                "manual_duration_sec": 0,
                "manual_segments": [],
                "predecessors": [],
            }
        ]
    )
    result = _parse(
        reply,
        steps=["放入蒸箱，普通蒸100度8分钟后取出装盘。"],
    )
    task = result.tasks[0]

    assert task["manual_required"] is False
    assert task["manual_duration_sec"] == 0
    assert task["manual_segments"] == []
    assert task["resource_type"] == "device"
    assert _schedule_parsed_tasks(result.tasks)["solver"]["status"] in {"OPTIMAL", "FEASIBLE"}


def test_llm_take_out_step_does_not_reinherit_the_device_hold():
    steps = [
        "面团放入冰箱冷藏1小时。",
        "面团从冰箱中取出，案板上撒少许面粉，将面团擀开成圆形。",
    ]
    reply = json.dumps(
        [
            {
                "source_step_index": 0,
                "device_type": "refrigerator",
                "duration_sec": 3600,
                "manual_required": True,
                "manual_duration_sec": 60,
                "predecessors": [],
            },
            {
                "source_step_index": 1,
                "device_type": "refrigerator",
                "mode": "chill",
                "temperature_c": 4,
                "duration_sec": 3600,
                "manual_required": False,
                "predecessors": [0],
            },
        ]
    )
    tasks = _parse(reply, steps=steps).tasks
    take_out = tasks[1]

    assert take_out["resource_type"] == "manual"
    assert take_out.get("device_requirement") is None
    assert take_out["duration_sec"] == 120
    assert take_out["manual_required"] is True
