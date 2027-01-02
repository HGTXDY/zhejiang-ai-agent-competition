"""Lightweight orchestration helpers for the user-facing cooking agent.

The language model may help understand wording, but catalog matching and event
construction stay deterministic so the agent cannot invent recipes or unsafe
scheduler inputs.
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.agent_prompts import load_prompt, render_prompt
from app.catalog import list_recipe_summaries
from app.parser.adapter import ParsedTaskError
from app.parser.llm import LLMClient

_CN_NUMBERS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_DEVICE_COUNT_FIELDS = (
    "stove_count",
    "steamer_count",
    "oven_count",
    "refrigerator_count",
    "dishwasher_count",
    "range_hood_count",
    "water_purifier_count",
)
# Longest-first so "油烟机"/"净咖一体机"/"灶台" win over their substrings.
_DEVICE_TYPE_WORDS = (
    ("净咖一体机", "water_purifier"),
    ("油烟机", "range_hood"),
    ("洗碗机", "dishwasher"),
    ("净水机", "water_purifier"),
    ("蒸箱", "steamer"),
    ("蒸锅", "steamer"),
    ("烤箱", "oven"),
    ("冰箱", "refrigerator"),
    ("炉灶", "stove"),
    ("灶台", "stove"),
    ("烟机", "range_hood"),
    ("灶", "stove"),
)
_DEVICE_TYPE_LABELS = {
    "stove": "灶台",
    "steamer": "蒸箱",
    "oven": "烤箱",
    "refrigerator": "冰箱",
    "dishwasher": "洗碗机",
    "range_hood": "烟机",
    "water_purifier": "净水机",
}
_ADD_DEVICE_PATTERN = re.compile(
    r"(?:多|加|再|新增|来)\s*([一二两三四五六七八九十\d]+)?\s*[个台]?\s*("
    + "|".join(word for word, _ in _DEVICE_TYPE_WORDS)
    + r")"
)
_ADD_DEVICE_TRIGGERS = ("多一个", "多一台", "多加", "再加", "加一个", "加一台", "加两个", "多两个", "新增", "再来", "多几个", "加几个")


def _number(value: str) -> int | None:
    if value.isdigit():
        return int(value)
    return _CN_NUMBERS.get(value)


def _extract_json_object(text: str) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ParsedTaskError("Agent model returned an empty response")
    stripped = re.sub(r"```(?:json)?", "", text).strip()
    decoder = json.JSONDecoder()
    for index, character in enumerate(stripped):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(stripped[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ParsedTaskError("Agent model response contains no valid JSON object")


def _valid_count(value: Any, *, allow_zero: bool) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    minimum = 0 if allow_zero else 1
    return value if minimum <= value <= 20 else None


def _valid_time(value: Any) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        return None
    return value


def _catalog_index() -> tuple[list[dict[str, str]], dict[str, dict[str, str]], dict[str, list[dict[str, str]]]]:
    catalog = [
        {"recipe_id": str(item["recipe_id"]), "name": str(item["name"])}
        for item in list_recipe_summaries()["recipes"]
    ]
    by_name: dict[str, list[dict[str, str]]] = {}
    for item in catalog:
        by_name.setdefault(item["name"], []).append(item)
    return catalog, {item["recipe_id"]: item for item in catalog}, by_name


def _sanitize_recipes(
    value: Any,
    by_id: dict[str, dict[str, str]],
    by_name: dict[str, list[dict[str, str]]],
    *,
    rejected_names: list[str] | None = None,
) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    selected: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        recipe_id = str(raw.get("recipe_id") or "").strip()
        name = str(raw.get("name") or "").strip()
        if recipe_id:
            recipe = by_id.get(recipe_id)
        else:
            name_matches = by_name.get(name, [])
            recipe = name_matches[0] if len(name_matches) == 1 else None
        if recipe is None:
            if rejected_names is not None and (name or recipe_id):
                rejected_names.append((name or recipe_id)[:80])
            continue
        if recipe["recipe_id"] in seen:
            continue
        seen.add(recipe["recipe_id"])
        selected.append(dict(recipe))
    return selected[:5]


def _missing_fields(draft: dict[str, Any]) -> list[str]:
    missing: list[str] = []
    if not 3 <= len(draft["recipes"]) <= 5:
        missing.append("recipes")
    if not draft["target_time"]:
        missing.append("target_time")
    if not draft["operator_count"]:
        missing.append("operator_count")
    for field in _DEVICE_COUNT_FIELDS:
        if field not in draft["devices"]:
            missing.append(field)
    return missing


def _safe_reply(value: Any, draft: dict[str, Any], missing: list[str], unmatched_names: list[str], *, intent: str) -> str:
    labels = {
        "recipes": "请告诉我想做的 3～5 道菜（需来自菜谱库）。",
        "target_time": "希望几点开饭？",
        "operator_count": "有几个人一起做饭？",
        "stove_count": "有几个可用灶眼？没有也可以说 0 个。",
        "steamer_count": "有几台蒸箱？没有也可以说 0 台。",
        "oven_count": "有几台烤箱？没有也可以说 0 台。",
        "refrigerator_count": "有几台冰箱？没有也可以说 0 台。",
        "dishwasher_count": "有几台洗碗机？没有也可以说 0 台。",
        "range_hood_count": "有几台烟机？没有也可以说 0 台。",
        "water_purifier_count": "有几台净水机或净咖一体机？没有也可以说 0 台。",
    }
    if unmatched_names:
        names = "、".join(unmatched_names[:5])
        return f"以下菜品暂时无法从官方菜谱库中唯一确认：{names}。请重新选择，或补充能唯一确认的菜品信息。"
    # Prefer the model's conversational reply. The model sees the validated
    # catalog and current draft, so it can answer an in-scope question or ask
    # for missing information naturally instead of always sounding like a
    # generated form. Deterministic text remains a fail-safe only.
    if isinstance(value, str) and 1 <= len(value.strip()) <= 600:
        reply = value.strip()
        generic_planning_replies = {"好的", "收到", "明白", "明白了", "可以", "可以确认", "已记录", "记下了"}
        if intent == "answer_question" or not missing or reply not in generic_planning_replies:
            return reply
    if missing:
        return "我已经记下现有信息。" + "".join(labels[item] for item in missing[:2])
    return f"我理解了：{draft['target_time']} 开饭，{draft['operator_count']} 人操作，共 {len(draft['recipes'])} 道菜。请确认信息后进入菜谱步骤确认。"


def interpret_plan(payload: dict[str, Any], *, client: LLMClient) -> dict[str, Any]:
    """Use the configured model for dialogue understanding, then fail closed through catalog validation."""
    message = str(payload.get("message") or "").strip()
    if not message:
        raise ValueError("message 不能为空")
    context = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    catalog, by_id, by_name = _catalog_index()
    user_prompt = render_prompt(
        "user.txt",
        context_json=json.dumps(context, ensure_ascii=False, separators=(",", ":")),
        catalog_json=json.dumps(catalog, ensure_ascii=False, separators=(",", ":")),
        user_message=message,
    )
    raw = _extract_json_object(client.complete(load_prompt("system.txt"), user_prompt))
    raw_draft = raw.get("draft") if isinstance(raw.get("draft"), dict) else {}

    previous_recipes = _sanitize_recipes(context.get("recipes"), by_id, by_name)
    rejected_recipe_names: list[str] = []
    recipes = _sanitize_recipes(
        raw_draft.get("recipes"),
        by_id,
        by_name,
        rejected_names=rejected_recipe_names,
    ) or previous_recipes
    target_time = _valid_time(raw_draft.get("target_time")) or _valid_time(context.get("target_time"))
    operator_count = _valid_count(raw_draft.get("operator_count"), allow_zero=False) or _valid_count(context.get("operator_count"), allow_zero=False)
    previous_devices = context.get("devices") if isinstance(context.get("devices"), dict) else {}
    raw_devices = raw_draft.get("devices") if isinstance(raw_draft.get("devices"), dict) else {}
    devices: dict[str, int] = {}
    for field in _DEVICE_COUNT_FIELDS:
        count = _valid_count(raw_devices.get(field), allow_zero=True)
        if count is None:
            count = _valid_count(previous_devices.get(field), allow_zero=True)
        if count is not None:
            devices[field] = count

    draft = {"recipes": recipes, "target_time": target_time, "operator_count": operator_count, "devices": devices}
    intent = "answer_question" if raw.get("intent") == "answer_question" else "create_schedule"
    missing = _missing_fields(draft)
    unmatched = raw.get("unmatched_recipe_names")
    model_unmatched = [str(item).strip()[:80] for item in unmatched if isinstance(item, str) and item.strip()] if isinstance(unmatched, list) else []
    # Asking whether a dish exists is not the same as selecting an unmatched
    # dish for the plan. Only planning turns can create selection errors.
    unmatched_names = [] if intent == "answer_question" else list(dict.fromkeys([*model_unmatched, *rejected_recipe_names]))[:5]
    blocked = bool(missing or unmatched_names)
    if intent == "answer_question":
        tool_trace = [
            {"name": "understand_request", "status": "completed", "label": "大模型已理解本轮问题"},
            {"name": "reference_catalog", "status": "completed", "label": "已参考官方菜谱库回答"},
        ]
    else:
        tool_trace = [
            {"name": "understand_request", "status": "completed", "label": "大模型已理解本轮需求"},
            {"name": "match_recipes", "status": "completed", "label": f"菜谱库已确认 {len(recipes)} 道菜"},
            {"name": "validate_draft", "status": "waiting" if blocked else "completed", "label": "规划字段等待补充" if blocked else "规划字段校验通过"},
        ]
    return {
        "intent": intent,
        "reply": _safe_reply(raw.get("reply"), draft, missing, unmatched_names, intent=intent),
        "draft": draft,
        "missing_fields": missing,
        "unmatched_recipe_names": unmatched_names,
        "ready_to_confirm": not blocked,
        "tool_trace": tool_trace,
    }


_COMMAND_DEVICE_FAILURE_WORDS = (
    "坏了", "不可用", "故障", "用不了", "不能用", "罢工", "失灵", "出问题",
    "有问题", "不工作", "没反应", "挂了", "歇菜", "坏掉",
)
_COMMAND_DELAY_WORDS = ("慢了", "延迟", "晚了", "推迟", "耽搁")
_COMMAND_COMPLETE_WORDS = ("完成", "做好了", "已经好了", "出锅了", "弄完了", "搞定")
_COMMAND_START_WORDS = ("开始", "做上了", "蒸上了", "烤上了", "下锅了", "动工")
_COMMAND_STATUS_WORDS = (
    "来得及", "能开饭", "还能", "会不会", "还要多久", "进度", "情况",
    "怎么样", "有没有问题", "影响", "按时",
)


def _label_in_message(label: str, message: str) -> bool:
    label = label.strip()
    if not label:
        return False
    if label in message:
        return True
    if len(label) < 2:
        return False
    return any(label[index:index + 2] in message for index in range(len(label) - 1))


def _select_task(tasks: list[Any], message: str) -> dict[str, Any] | None:
    """Pick the task the user most likely means.

    Full action/dish-name matches win over two-character fragments, and a
    running step wins over an earlier pending prep step for the same dish.
    """
    scored: list[tuple[int, int, int, int, dict[str, Any]]] = []
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            continue
        action = str(task.get("action") or "")
        dish = str(task.get("dish_name") or "")
        score = 0
        if action and action in message:
            score += 120
        elif _label_in_message(action, message):
            score += 40
        if dish and dish in message:
            score += 90
        elif _label_in_message(dish, message):
            score += 30
        if score == 0:
            continue
        status_rank = {"RUNNING": 4, "DELAYED": 3, "PENDING": 2, "EXCEPTION": 1, "LOCKED": 0, "COMPLETED": -5}.get(
            str(task.get("status") or ""), 2
        )
        # A running step is what "slow"/"done"/"started" almost always refers
        # to. Weight status strongly enough that a two-character action
        # fragment on a later pending step cannot outrank it.
        score += status_rank * 30
        start = int(task.get("start_offset_sec") or 0)
        scored.append((score, status_rank, -start, index, task))
    if not scored:
        return None
    return max(scored, key=lambda item: item[:4])[4]


def _configured_devices(payload: dict[str, Any], tasks: list[Any]) -> tuple[list[dict[str, str]], bool]:
    """Return configured devices and whether the caller supplied an explicit list."""
    raw = payload.get("devices")
    if isinstance(raw, list):
        devices: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            device_id = str(item.get("device_id") or "").strip()
            device_type = str(item.get("device_type") or "").strip()
            if not device_type and "_" in device_id:
                device_type = device_id.rsplit("_", 1)[0]
            if not device_id or not device_type or device_id in seen:
                continue
            seen.add(device_id)
            devices.append({"device_id": device_id, "device_type": device_type})
        return devices, True

    inferred: list[dict[str, str]] = []
    seen = set()
    for task in tasks:
        if not isinstance(task, dict):
            continue
        for resource in task.get("assigned_resources") or []:
            resource = str(resource)
            if resource.startswith("operator_") or "_" not in resource or resource in seen:
                continue
            seen.add(resource)
            inferred.append({"device_id": resource, "device_type": resource.rsplit("_", 1)[0]})
    return inferred, False


def _mentioned_device_type(message: str) -> str | None:
    for word, device_type in _DEVICE_TYPE_WORDS:
        if word in message:
            return device_type
    return None


def _pick_device(device_type: str, message: str, configured: list[dict[str, str]]) -> tuple[str | None, list[str]]:
    candidates = sorted({item["device_id"] for item in configured if item["device_type"] == device_type})
    if not candidates:
        return None, []
    number_match = re.search(r"(?:第\s*)?([一二两三四五六七八九十\d]+)\s*号", message)
    if number_match:
        number = _number(number_match.group(1))
        if number is not None:
            preferred = f"{device_type}_{number}"
            if preferred in candidates:
                return preferred, candidates
    return candidates[0], candidates


def _device_short_label(device_id: str) -> str:
    match = re.search(r"_(\d+)$", device_id)
    device_type = device_id.rsplit("_", 1)[0]
    label = _DEVICE_TYPE_LABELS.get(device_type, device_type)
    return f"{match.group(1)}号{label}" if match else label


def _delay_minutes(message: str) -> int:
    minute_match = re.search(r"([一二两三四五六七八九十\d]+)\s*分钟", message)
    if minute_match:
        return _number(minute_match.group(1)) or 1
    if "半小时" in message:
        return 30
    hour_match = re.search(r"([一二两三四五六七八九十\d]+)\s*个?\s*小时", message)
    if hour_match:
        return (_number(hour_match.group(1)) or 1) * 60
    return 1


def _status_reply(payload: dict[str, Any], tasks: list[Any]) -> str:
    target_time = str(payload.get("target_time") or "").strip()
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    target_delay = metrics.get("target_delay_sec")
    spread = metrics.get("finish_spread_sec")
    conflicts = metrics.get("device_conflicts")
    latest_end = max(
        (int(task.get("end_offset_sec") or 0) for task in tasks if isinstance(task, dict)),
        default=None,
    )

    if target_time and isinstance(target_delay, int):
        if target_delay <= 0:
            parts = [f"按当前计划，最后一道菜能在 {target_time} 前出锅。"]
        else:
            parts = [f"按当前计划，最后一道菜预计比 {target_time} 晚约 {max(1, round(target_delay / 60))} 分钟。"]
    elif latest_end is not None:
        parts = [f"当前最后一道菜安排在计划开始后约 {max(1, round(latest_end / 60))} 分钟出锅。"]
    else:
        return "我还没有拿到可用的排程，请先生成计划。"

    if isinstance(spread, int):
        if spread > 300:
            parts.append(f"出锅间隔约 {max(1, round(spread / 60))} 分钟，超过 5 分钟目标，建议增加设备或调整上菜顺序。")
        else:
            parts.append(f"出锅间隔约 {max(1, round(spread / 60))} 分钟，符合 5 分钟目标。")
    if conflicts:
        parts.append(f"当前仍有 {conflicts} 个设备冲突，需要继续调整。")
    else:
        parts.append("设备没有冲突。")
    return "".join(parts)


def _interpret_single(payload: dict[str, Any], message: str) -> dict[str, Any]:
    tasks = payload.get("tasks") if isinstance(payload.get("tasks"), list) else []
    recipes = payload.get("recipes") if isinstance(payload.get("recipes"), list) else []
    configured, explicit_devices = _configured_devices(payload, tasks)
    selected = _select_task(tasks, message)

    if any(word in message for word in ("加一道", "加菜", "再做", "来一道", "添一道")):
        named = sorted(
            (item for item in recipes if isinstance(item, dict) and str(item.get("name") or "").strip()),
            key=lambda item: len(str(item.get("name") or "")),
            reverse=True,
        )
        recipe = next((item for item in named if str(item.get("name")) in message), None)
        if recipe:
            name = str(recipe.get("name"))
            already = any(task.get("dish_name") == name for task in tasks if isinstance(task, dict))
            reply = f"已识别{'再加一份' if already else '临时加菜'}：{name}，将追加到计划中。"
            return {"intent": "add_dish", "reply": reply, "recipe_id": recipe.get("recipe_id"), "ready": True}
        return {"intent": "add_dish", "reply": "你想临时加哪一道菜？请说出菜谱库中的菜名。", "recipe_id": None, "ready": False}

    if any(word in message for word in _ADD_DEVICE_TRIGGERS):
        add_device = _ADD_DEVICE_PATTERN.search(message)
        if add_device:
            count_token = add_device.group(1)
            count = _number(count_token) if count_token else 1
            device_word = add_device.group(2)
            device_type = next(value for word, value in _DEVICE_TYPE_WORDS if word == device_word)
            count = count or 1
            return {
                "intent": "add_device",
                "reply": _with_status_note(f"已识别新增{_DEVICE_TYPE_LABELS[device_type]} × {count}，将重新排程。", message),
                "device_type": device_type,
                "count": count,
                "ready": True,
            }
        return {"intent": "add_device", "reply": "请说明要新增哪种设备（如灶台、烤箱、蒸箱）。", "device_type": None, "count": 1, "ready": False}

    asks_status = any(word in message for word in _COMMAND_STATUS_WORDS)

    if any(word in message for word in _COMMAND_DEVICE_FAILURE_WORDS):
        device_type = _mentioned_device_type(message)
        if device_type is None:
            return {"intent": "device_unavailable", "reply": "请说明是哪台设备不可用（如蒸箱、烤箱、灶台、冰箱）。", "device_id": None, "ready": False}
        device_id, candidates = _pick_device(device_type, message, configured)
        if device_id is None and explicit_devices:
            label = _DEVICE_TYPE_LABELS.get(device_type, device_type)
            return {"intent": "device_unavailable", "reply": f"当前厨房没有配置{label}，不需要停用。", "device_id": None, "device_type": device_type, "ready": False}
        if device_id is None:
            # Backward-compatible fallback for callers that do not send a device list.
            device_id = f"{device_type}_1"
        label = _DEVICE_TYPE_LABELS.get(device_type, device_type)
        if len(candidates) > 1:
            reply = f"已识别{label}故障，先按{_device_short_label(device_id)}处理，将重新排程。"
        else:
            reply = "已识别设备异常，将重新安排。"
        if asks_status:
            reply += "重排后我会按最新计划告诉你能否按时开饭。"
        return {"intent": "device_unavailable", "reply": reply, "device_id": device_id, "ready": True}

    if any(word in message for word in _COMMAND_DELAY_WORDS):
        minutes = _delay_minutes(message)
        if not selected:
            return {"intent": "task_delayed", "reply": "请点选或说出发生延迟的菜/步骤。", "task_id": None, "delay_sec": minutes * 60, "ready": False}
        status = selected.get("status")
        if status == "PENDING":
            return {"intent": "task_delayed", "reply": "这一步还没开始，请先点“开始执行”，再上报延迟。", "task_id": selected.get("task_id"), "delay_sec": minutes * 60, "ready": False}
        if status in {"COMPLETED", "LOCKED"} or selected.get("locked"):
            return {"intent": "task_delayed", "reply": "这一步已经完成并锁定，不能再调整。", "task_id": selected.get("task_id"), "delay_sec": minutes * 60, "ready": False}
        return {"intent": "task_delayed", "reply": "已识别步骤延迟，将重新计算后续安排。", "task_id": selected.get("task_id"), "delay_sec": minutes * 60, "ready": True}

    if any(word in message for word in _COMMAND_COMPLETE_WORDS):
        if not selected:
            return {"intent": "task_completed", "reply": "请点选或说出已经完成的菜/步骤。", "task_id": None, "ready": False}
        status = selected.get("status")
        if status not in {None, "RUNNING", "DELAYED"}:
            return {"intent": "task_completed", "reply": "这一步还没开始或已经结束，不能直接标记完成。", "task_id": selected.get("task_id"), "ready": False}
        return {"intent": "task_completed", "reply": "已识别步骤完成。", "task_id": selected.get("task_id"), "ready": True}

    if any(word in message for word in _COMMAND_START_WORDS):
        if not selected:
            return {"intent": "task_started", "reply": "请点选或说出已经开始的菜/步骤。", "task_id": None, "ready": False}
        status = selected.get("status")
        if status not in {None, "PENDING"}:
            return {"intent": "task_started", "reply": "这一步已经开始了，不需要重复上报。", "task_id": selected.get("task_id"), "ready": False}
        return {"intent": "task_started", "reply": "已识别步骤开始。", "task_id": selected.get("task_id"), "ready": True}

    if asks_status:
        return {"intent": "status_answer", "reply": _status_reply(payload, tasks), "ready": False}

    return {"intent": "unknown", "reply": "我可以处理：步骤开始/完成/延迟、设备故障、临时加菜、新增设备，也可以回答能否按时开饭。", "ready": False}


def _split_command_clauses(message: str) -> list[str]:
    return [clause.strip() for clause in re.split(r"[，,；;。]", message) if clause.strip()]


def _interpret_command_rules(payload: dict[str, Any]) -> dict[str, Any]:
    message = str(payload.get("message") or "").strip()
    if not message:
        return {"intent": "unknown", "reply": "请告诉我现场发生了什么。", "ready": False}
    clauses = _split_command_clauses(message)
    if len(clauses) > 1:
        results = [_interpret_single(payload, clause) for clause in clauses]
        actionable = [item for item in results if item["intent"] not in {"unknown", "status_answer"}]
        if len(actionable) >= 2:
            if all(item.get("ready") for item in actionable):
                labels = []
                for item in actionable:
                    if item["intent"] == "task_delayed":
                        labels.append(f"步骤延迟 {max(1, round((item.get('delay_sec') or 60) / 60))} 分钟")
                    elif item["intent"] == "add_dish":
                        labels.append("临时加菜")
                    elif item["intent"] == "add_device":
                        labels.append(f"新增{_DEVICE_TYPE_LABELS.get(item.get('device_type'), '设备')} {item.get('count', 1)} 台")
                    elif item["intent"] == "device_unavailable":
                        labels.append("设备故障")
                    else:
                        labels.append("现场调整")
                return {
                    "intent": "multi",
                    "reply": "我识别到多项现场改动：" + "；".join(labels) + "。我会依次处理。",
                    "actions": actionable,
                    "ready": True,
                }
            first_waiting = next(item for item in actionable if not item.get("ready"))
            return {
                "intent": "multi",
                "reply": "有一项改动还需要确认：" + str(first_waiting.get("reply") or "请补充信息。"),
                "actions": actionable,
                "ready": False,
            }
    return _interpret_single(payload, message)


_COMMAND_MODEL_INTENTS = {
    "task_delayed", "task_completed", "task_started", "device_unavailable",
    "add_device", "add_dish", "status_answer", "multi", "unknown",
}
_COMMAND_INTENT_ALIASES = {
    "delay": "task_delayed", "delayed": "task_delayed", "delay_task": "task_delayed",
    "complete": "task_completed", "completed": "task_completed", "finish": "task_completed",
    "start": "task_started", "started": "task_started",
    "device_failure": "device_unavailable", "device_broken": "device_unavailable",
    "add_ingredient": "add_dish", "add_recipe": "add_dish",
    "status": "status_answer", "status_question": "status_answer",
    "compound": "multi", "multiple": "multi",
}


def _command_task_summary(tasks: list[Any]) -> list[dict[str, Any]]:
    summary = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        summary.append({
            "task_id": str(task.get("task_id") or ""),
            "action": str(task.get("action") or "")[:200],
            "dish_name": str(task.get("dish_name") or ""),
            "status": str(task.get("status") or ""),
            "start_offset_sec": task.get("start_offset_sec"),
            "end_offset_sec": task.get("end_offset_sec"),
            "assigned_resources": [
                str(resource) for resource in (task.get("assigned_resources") or [])
            ],
        })
    return summary


def _command_recent_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    raw = payload.get("recent_messages")
    if not isinstance(raw, list):
        return []
    messages = []
    for item in raw[-8:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        text = str(item.get("text") or "").strip()
        if role in {"user", "agent"} and text:
            messages.append({"role": role, "text": text[:500]})
    return messages


def _find_command_task(tasks: list[Any], raw: dict[str, Any], message: str) -> dict[str, Any] | None:
    task_id = str(raw.get("task_id") or "").strip()
    by_id = {str(task.get("task_id")): task for task in tasks if isinstance(task, dict)}
    if task_id and task_id in by_id:
        return by_id[task_id]
    reference = str(raw.get("dish_name") or raw.get("action") or "").strip()
    if reference:
        selected = _select_task(tasks, reference)
        if selected is not None:
            return selected
    return _select_task(tasks, message)


def _find_command_recipe(recipes: list[Any], raw: dict[str, Any], message: str) -> dict[str, Any] | None:
    recipe_id = str(raw.get("recipe_id") or "").strip()
    by_id = {str(item.get("recipe_id")): item for item in recipes if isinstance(item, dict)}
    if recipe_id and recipe_id in by_id:
        return by_id[recipe_id]
    dish_name = str(raw.get("dish_name") or "").strip()
    candidates = sorted(
        (item for item in recipes if isinstance(item, dict) and str(item.get("name") or "").strip()),
        key=lambda item: len(str(item.get("name") or "")),
        reverse=True,
    )
    for item in candidates:
        name = str(item.get("name"))
        if name == dish_name or name in message:
            return item
    return None


def _command_multi_response(actions: list[dict[str, Any]]) -> dict[str, Any]:
    labels = []
    for action in actions:
        if action["intent"] == "task_delayed":
            labels.append(f"步骤延迟 {max(1, round((action.get('delay_sec') or 60) / 60))} 分钟")
        elif action["intent"] == "add_dish":
            labels.append("临时加菜")
        elif action["intent"] == "add_device":
            labels.append(f"新增{_DEVICE_TYPE_LABELS.get(action.get('device_type'), '设备')} {action.get('count', 1)} 台")
        elif action["intent"] == "device_unavailable":
            labels.append("设备故障")
        else:
            labels.append("现场调整")
    return {
        "intent": "multi",
        "reply": "我识别到多项现场改动：" + "；".join(labels) + "。我会依次处理。",
        "actions": actions,
        "ready": True,
    }


def _with_status_note(reply: str, message: str) -> str:
    if any(word in message for word in _COMMAND_STATUS_WORDS) and "重排后" not in reply:
        return reply + "重排后我会按最新计划告诉你能否按时开饭。"
    return reply


def _sanitize_command_action(raw: dict[str, Any], payload: dict[str, Any], message: str) -> dict[str, Any] | None:
    tasks = payload.get("tasks") if isinstance(payload.get("tasks"), list) else []
    recipes = payload.get("recipes") if isinstance(payload.get("recipes"), list) else []
    configured, explicit_devices = _configured_devices(payload, tasks)

    intent = str(raw.get("intent") or "").strip()
    intent = _COMMAND_INTENT_ALIASES.get(intent, intent)
    if intent not in _COMMAND_MODEL_INTENTS:
        return None

    if intent == "unknown":
        reply = str(raw.get("reply") or "").strip()[:600]
        return {"intent": "unknown", "reply": reply or "我可以处理步骤开始/完成/延迟、设备故障、临时加菜和新增设备。", "ready": False}

    if intent == "status_answer":
        return {"intent": "status_answer", "reply": _status_reply(payload, tasks), "ready": False}

    if intent in {"task_delayed", "task_completed", "task_started"}:
        selected = _find_command_task(tasks, raw, message)
        if selected is None:
            return {
                "intent": intent,
                "reply": {
                    "task_delayed": "请点选或说出发生延迟的菜/步骤。",
                    "task_completed": "请点选或说出已经完成的菜/步骤。",
                    "task_started": "请点选或说出已经开始的菜/步骤。",
                }[intent],
                "task_id": None,
                **({"delay_sec": _delay_minutes(message) * 60} if intent == "task_delayed" else {}),
                "ready": False,
            }
        status = selected.get("status")
        locked = bool(selected.get("locked")) or status in {"COMPLETED", "LOCKED"}
        if intent == "task_delayed":
            delay_sec = raw.get("delay_sec")
            if isinstance(raw.get("delay_minutes"), (int, float)) and not isinstance(raw.get("delay_minutes"), bool):
                delay_sec = int(raw["delay_minutes"] * 60)
            if isinstance(delay_sec, bool) or not isinstance(delay_sec, int) or delay_sec < 1:
                delay_sec = _delay_minutes(message) * 60
            delay_sec = min(delay_sec, 86400)
            if status == "PENDING":
                return {"intent": intent, "reply": "这一步还没开始，请先点“开始执行”，再上报延迟。", "task_id": selected.get("task_id"), "delay_sec": delay_sec, "ready": False}
            if locked:
                return {"intent": intent, "reply": "这一步已经完成并锁定，不能再调整。", "task_id": selected.get("task_id"), "delay_sec": delay_sec, "ready": False}
            return {"intent": intent, "reply": _with_status_note("已识别步骤延迟，将重新计算后续安排。", message), "task_id": selected.get("task_id"), "delay_sec": delay_sec, "ready": True}
        if intent == "task_completed":
            if status not in {None, "RUNNING", "DELAYED"}:
                return {"intent": intent, "reply": "这一步还没开始或已经结束，不能直接标记完成。", "task_id": selected.get("task_id"), "ready": False}
            return {"intent": intent, "reply": _with_status_note("已识别步骤完成。", message), "task_id": selected.get("task_id"), "ready": True}
        if status not in {None, "PENDING"}:
            return {"intent": intent, "reply": "这一步已经开始了，不需要重复上报。", "task_id": selected.get("task_id"), "ready": False}
        return {"intent": intent, "reply": _with_status_note("已识别步骤开始。", message), "task_id": selected.get("task_id"), "ready": True}

    if intent == "device_unavailable":
        device_id = str(raw.get("device_id") or "").strip()
        device_id = device_id if device_id in {item["device_id"] for item in configured} else ""
        device_type = str(raw.get("device_type") or "").strip() or _mentioned_device_type(message)
        if not device_id and device_type:
            picked, candidates = _pick_device(device_type, message, configured)
            device_id = picked or ""
            if not picked and explicit_devices:
                label = _DEVICE_TYPE_LABELS.get(device_type, device_type)
                return {
                    "intent": intent,
                    "reply": f"当前厨房没有配置{label}，不需要停用。",
                    "device_id": None,
                    "device_type": device_type,
                    "ready": False,
                }
        if not device_id and not explicit_devices and device_type:
            device_id = f"{device_type}_1"
        if not device_id:
            return {"intent": intent, "reply": "请说明是哪台设备不可用（如蒸箱、烤箱、灶台、冰箱）。", "device_id": None, "ready": False}
        candidates = [item["device_id"] for item in configured if item["device_type"] == device_type] if device_type else []
        if device_type and len(candidates) > 1:
            reply = f"已识别{_DEVICE_TYPE_LABELS.get(device_type, device_type)}故障，先按{_device_short_label(device_id)}处理，将重新排程。"
        else:
            reply = "已识别设备异常，将重新安排。"
        if any(word in message for word in _COMMAND_STATUS_WORDS):
            reply += "重排后我会按最新计划告诉你能否按时开饭。"
        return {"intent": intent, "reply": reply, "device_id": device_id, "ready": True}

    if intent == "add_device":
        device_type = str(raw.get("device_type") or "").strip() or _mentioned_device_type(message)
        if device_type not in _DEVICE_TYPE_LABELS:
            return {"intent": intent, "reply": "请说明要新增哪种设备（如灶台、烤箱、蒸箱）。", "device_type": None, "count": 1, "ready": False}
        count = raw.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 20:
            count = 1
        return {
            "intent": intent,
            "reply": _with_status_note(f"已识别新增{_DEVICE_TYPE_LABELS[device_type]} × {count}，将重新排程。", message),
            "device_type": device_type,
            "count": count,
            "ready": True,
        }

    if intent == "add_dish":
        recipe = _find_command_recipe(recipes, raw, message)
        if recipe is None:
            return {"intent": intent, "reply": "你想临时加哪一道菜？请说出菜谱库中的菜名。", "recipe_id": None, "ready": False}
        name = str(recipe.get("name"))
        already = any(task.get("dish_name") == name for task in tasks if isinstance(task, dict))
        return {
            "intent": intent,
            "reply": _with_status_note(f"已识别{'再加一份' if already else '临时加菜'}：{name}，将追加到计划中。", message),
            "recipe_id": recipe.get("recipe_id"),
            "ready": True,
        }

    return None


def _sanitize_model_command(raw: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    message = str(payload.get("message") or "").strip()
    intent = _COMMAND_INTENT_ALIASES.get(str(raw.get("intent") or "").strip(), str(raw.get("intent") or "").strip())
    if intent == "multi":
        raw_actions = raw.get("actions")
        actions = []
        if isinstance(raw_actions, list):
            for item in raw_actions[:4]:
                if not isinstance(item, dict):
                    continue
                action = _sanitize_command_action(item, payload, message)
                if action is not None and action["intent"] not in {"unknown", "status_answer"}:
                    actions.append(action)
        if len(actions) >= 2:
            if all(action.get("ready") for action in actions):
                return _command_multi_response(actions)
            waiting = next(action for action in actions if not action.get("ready"))
            return {"intent": "multi", "reply": "有一项改动还需要确认：" + str(waiting.get("reply") or "请补充信息。"), "actions": actions, "ready": False}
        if len(actions) == 1:
            action = actions[0]
            if any(isinstance(item, dict) and _COMMAND_INTENT_ALIASES.get(str(item.get("intent")), str(item.get("intent"))) == "status_answer" for item in raw_actions):
                action = {**action, "reply": str(action.get("reply") or "") + "重排后我会按最新计划告诉你能否按时开饭。"}
            return action
        return None
    return _sanitize_command_action(raw, payload, message)


def _interpret_command_model(payload: dict[str, Any], client: LLMClient) -> dict[str, Any] | None:
    message = str(payload.get("message") or "").strip()
    if not message:
        return None
    tasks = payload.get("tasks") if isinstance(payload.get("tasks"), list) else []
    recipes = payload.get("recipes") if isinstance(payload.get("recipes"), list) else []
    configured, _ = _configured_devices(payload, tasks)
    metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    prompt = render_prompt(
        "command_user.txt",
        user_message=message,
        tasks_json=json.dumps(_command_task_summary(tasks), ensure_ascii=False, separators=(",", ":")),
        devices_json=json.dumps(configured, ensure_ascii=False, separators=(",", ":")),
        recipes_json=json.dumps(
            [
                {"recipe_id": str(item.get("recipe_id")), "name": str(item.get("name"))}
                for item in recipes
                if isinstance(item, dict)
            ][:120],
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        target_time=str(payload.get("target_time") or ""),
        metrics_json=json.dumps(metrics, ensure_ascii=False, separators=(",", ":")),
        recent_messages_json=json.dumps(_command_recent_messages(payload), ensure_ascii=False, separators=(",", ":")),
    )
    raw = _extract_json_object(client.complete(load_prompt("command_system.txt"), prompt))
    return _sanitize_model_command(raw, payload)


def interpret_command(payload: dict[str, Any], *, client: LLMClient | None = None) -> dict[str, Any]:
    """Understand an execution command with the model, then validate every field.

    The model only classifies intent and selects IDs from the supplied lists.
    Task/device/recipe validation, state checks and event construction remain
    deterministic. If the model is unavailable or returns an unusable object,
    the rule interpreter keeps the execution chat working offline.
    """
    message = str(payload.get("message") or "").strip()
    if not message:
        return {"intent": "unknown", "reply": "请告诉我现场发生了什么。", "ready": False}
    if client is not None:
        try:
            result = _interpret_command_model(payload, client)
        except Exception:  # noqa: BLE001 - model transport/JSON failures must not break chat
            result = None
        if result is not None:
            if result.get("intent") != "unknown":
                return result
            rule_result = _interpret_command_rules(payload)
            if rule_result.get("intent") != "unknown":
                return rule_result
            return result
    return _interpret_command_rules(payload)
