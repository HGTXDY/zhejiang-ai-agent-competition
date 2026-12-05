"""Deterministic CP-SAT baseline scheduler.

The scheduler accepts schema-shaped dictionaries after validation. It deliberately
keeps validation and API concerns outside this module so it can be tested alone.

The objective is lexicographic, matching the V1 hierarchy documented in
`app.metrics.multi_objective.hierarchical_objective`: hard constraints are always
enforced by the model, then finish spread (同出锅时间差), makespan (总时长), and
continuous manual operation are minimised in that order via staged solves. The
third stage models the V1 max-continuous-manual metric exactly (adjacent manual
segments within `manual_merge_gap_sec` merge into one block), so the optimised
quantity and the reported `max_continuous_manual_sec` are the same metric.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

from ortools.sat.python import cp_model

from app.metrics import (
    finish_spread_sec,
    makespan_compression_ratio,
    max_continuous_manual_sec,
    serial_baseline_makespan_sec,
)
from app.notifications import build_key_node_plan
from app.scheduler.continuity import fresh_prep_edges, unusually_idle_edges


@dataclass(frozen=True)
class SchedulerConfig:
    max_solve_time_sec: int = 4
    seed: int = 0
    # Benchmark switch; the production replan path uses warm starts by default.
    enable_replan_warm_start: bool = True
    # Level 3 target: dishes should finish within five minutes of each other.
    # The post-solve alignment pass only runs when the solver's spread misses
    # this target; it never delays a dish past the current latest finish.
    finish_spread_target_sec: int = 300


def _compatible_devices(task: dict[str, Any], devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    requirement = task.get("device_requirement")
    if requirement is None:
        return []
    result = []
    for device in devices:
        if not device.get("available", True):
            continue
        if device["device_type"] != requirement["device_type"]:
            continue
        mode = requirement.get("mode")
        if mode is not None and mode not in device["capabilities"].get("modes", []):
            continue
        temperature = requirement.get("temperature_c")
        capabilities = device["capabilities"]
        if temperature is not None and (
            (capabilities.get("temperature_min_c") is not None and temperature < capabilities["temperature_min_c"])
            or (capabilities.get("temperature_max_c") is not None and temperature > capabilities["temperature_max_c"])
        ):
            continue
        if device["capacity_units"] < requirement["capacity_units"]:
            continue
        result.append(device)
    return result


def _settings_conflict(req_a: dict[str, Any] | None, req_b: dict[str, Any] | None) -> bool:
    """True when two device requirements cannot share a steamer/oven at once.

    Matching the validator, a conflict only exists when both tasks specify a
    mode (and they differ) or both specify a temperature (and they differ).
    A task that omits the mode or temperature never conflicts on that axis.
    """
    if req_a is None or req_b is None:
        return False
    mode_a, mode_b = req_a.get("mode"), req_b.get("mode")
    if mode_a is not None and mode_b is not None and mode_a != mode_b:
        return True
    temp_a, temp_b = req_a.get("temperature_c"), req_b.get("temperature_c")
    if temp_a is not None and temp_b is not None and temp_a != temp_b:
        return True
    return False


def _status_name(status: int) -> str:
    return {
        cp_model.OPTIMAL: "OPTIMAL",
        cp_model.FEASIBLE: "FEASIBLE",
        cp_model.INFEASIBLE: "INFEASIBLE",
        cp_model.UNKNOWN: "UNKNOWN",
    }.get(status, "UNKNOWN")


def _add_continuous_manual_objective(
    model: cp_model.CpModel,
    segments: list[tuple[cp_model.IntVar, int, cp_model.IntVar]],
    merge_gap_sec: int,
    horizon: int,
) -> cp_model.IntVar | None:
    """Model the V1 max-continuous-manual metric exactly and return its variable.

    Each segment is ``(start, duration, end)``. Two segments whose gap is at most
    ``merge_gap_sec`` merge into one continuous block (the V1 contract), and the
    metric is the longest block's span. ``same`` is the transitive closure of the
    pairwise "gap <= merge_gap" relation, so a block's span is bounded by
    ``continuous_manual >= end_j - start_i`` for every same-block pair ``(i, j)``.
    The third solve stage therefore minimises the very quantity the response
    reports, instead of the operator busy span, which is not equivalent.

    Returns ``None`` when there are no segments (the metric is then 0).
    """
    m = len(segments)
    if m == 0:
        return None

    continuous_manual = model.NewIntVar(0, horizon, "continuous_manual")
    # Every segment is a length-1 block on its own.
    for _, duration, _ in segments:
        model.Add(continuous_manual >= duration)

    if m == 1:
        return continuous_manual

    # `link[i][j]` = segment i ends before segment j starts and the gap between
    # them is at most merge_gap_sec (i.e. the merge scan would join them).
    link: dict[tuple[int, int], Any] = {}
    for i in range(m):
        start_i, _, end_i = segments[i]
        for j in range(m):
            if i == j:
                continue
            start_j = segments[j][0]
            before = model.NewBoolVar(f"cm_before_{i}_{j}")
            model.Add(end_i <= start_j).OnlyEnforceIf(before)
            model.Add(end_i >= start_j + 1).OnlyEnforceIf(before.Not())
            gap_ok = model.NewBoolVar(f"cm_gapok_{i}_{j}")
            model.Add(start_j - end_i <= merge_gap_sec).OnlyEnforceIf(gap_ok)
            model.Add(start_j - end_i >= merge_gap_sec + 1).OnlyEnforceIf(gap_ok.Not())
            key = (i, j)
            link[key] = model.NewBoolVar(f"cm_link_{i}_{j}")
            model.Add(link[key] <= before)
            model.Add(link[key] <= gap_ok)
            model.Add(link[key] >= before + gap_ok - 1)

    # `same` is the symmetric transitive closure of `link`: an equivalence
    # relation grouping segments into the blocks the merge scan would produce.
    same: dict[tuple[int, int], Any] = {}
    for i in range(m):
        for j in range(i + 1, m):
            same[(i, j)] = model.NewBoolVar(f"cm_same_{i}_{j}")

    def _same(a: int, b: int) -> Any:
        if a == b:
            return None  # reflexive: always true
        if a > b:
            a, b = b, a
        return same[(a, b)]

    for (i, j), var in same.items():
        model.Add(var >= link[(i, j)])
        model.Add(var >= link[(j, i)])
    for a in range(m):
        for b in range(m):
            if b == a:
                continue
            for c in range(m):
                if c == a or c == b:
                    continue
                model.Add(_same(a, c) >= _same(a, b) + _same(b, c) - 1)

    # A block's span bounds the metric in both directions (either end may be the
    # earlier one); the metric is minimised so it settles on the longest block.
    for (i, j), var in same.items():
        start_i = segments[i][0]
        end_i = segments[i][2]
        start_j = segments[j][0]
        end_j = segments[j][2]
        model.Add(continuous_manual >= end_j - start_i).OnlyEnforceIf(var)
        model.Add(continuous_manual >= end_i - start_j).OnlyEnforceIf(var)

    return continuous_manual


def _capacity_exceeded(intervals: list[tuple[int, int, int]], capacity: int) -> bool:
    """Whether interval demand ever exceeds capacity (end-before-start at ties)."""
    events: list[tuple[int, int, int]] = []
    for start, end, demand in intervals:
        if start >= end:
            continue
        events.append((start, 1, demand))
        events.append((end, -1, demand))
    active = 0
    for _, delta, demand in sorted(events, key=lambda item: (item[0], item[1])):
        active += delta * demand
        if active > capacity:
            return True
    return False


def _shift_is_valid(
    scheduled_tasks: list[dict[str, Any]],
    definitions: dict[str, dict[str, Any]],
    request: dict[str, Any],
    shift_ids: set[str],
    shift_sec: int,
) -> bool:
    """Check every hard constraint after delaying the given tasks by ``shift_sec``.

    The caller only passes a suffix of one dish (or its final serving step), so
    shifting does not increase the makespan. Every hard constraint is re-checked
    because a suffix may move independently of the dish's earlier tasks.
    """
    if shift_sec <= 0 or not shift_ids:
        return False
    adjusted: dict[str, tuple[int, int]] = {}
    for item in scheduled_tasks:
        delta = shift_sec if item["task_id"] in shift_ids else 0
        start = item["start_offset_sec"] + delta
        end = item["end_offset_sec"] + delta
        adjusted[item["task_id"]] = (start, end)
        if start < 0:
            return False

    for item in scheduled_tasks:
        task_id = item["task_id"]
        start, _ = adjusted[task_id]
        definition = definitions.get(task_id, {})
        for predecessor in definition.get("predecessors", []):
            if predecessor in adjusted and adjusted[predecessor][1] > start:
                return False

    devices = {device["device_id"]: device for device in request["device_config"]["devices"]}
    for device_id, device in devices.items():
        intervals: list[tuple[int, int, int]] = []
        settings_refs: list[tuple[int, int, dict[str, Any] | None]] = []
        for item in scheduled_tasks:
            if device_id not in item.get("assigned_resources", []):
                continue
            start, end = adjusted[item["task_id"]]
            definition = definitions.get(item["task_id"], {})
            requirement = definition.get("device_requirement") or {}
            intervals.append((start, end, int(requirement.get("capacity_units", 1))))
            settings_refs.append((start, end, requirement))
        if _capacity_exceeded(intervals, int(device.get("capacity_units", 1))):
            return False
        if device.get("device_type") in {"steamer", "oven"}:
            for index, (start_a, end_a, req_a) in enumerate(settings_refs):
                for start_b, end_b, req_b in settings_refs[index + 1:]:
                    if start_a < end_b and start_b < end_a and _settings_conflict(req_a, req_b):
                        return False

    operator_intervals: list[tuple[int, int, int]] = []
    for item in scheduled_tasks:
        definition = definitions.get(item["task_id"], {})
        if not definition.get("manual_required"):
            continue
        segments = definition.get("manual_segments") or [
            {"offset_sec": 0, "duration_sec": int(definition.get("manual_duration_sec", 0))}
        ]
        start, _ = adjusted[item["task_id"]]
        for segment in segments:
            duration = int(segment.get("duration_sec", 0))
            if duration > 0:
                operator_intervals.append((start + int(segment.get("offset_sec", 0)), start + int(segment.get("offset_sec", 0)) + duration, 1))
    if _capacity_exceeded(operator_intervals, int(request["device_config"]["operator_count"])):
        return False
    return True


def _align_dish_finishes(
    scheduled_tasks: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    request: dict[str, Any],
    locked_tasks: dict[str, dict[str, Any]],
    *,
    target_spread_sec: int,
) -> int:
    """Delay early dishes toward the latest finish without touching history.

    CP-SAT minimises spread first, but a time-limited stage can return a
    feasible schedule whose dishes still finish far apart. Because delaying a
    dish never increases the makespan (it only consumes slack up to the current
    latest finish), a deterministic post-pass can close the gap while
    re-checking every hard constraint. Dishes with locked/completed work are
    left untouched.
    """
    definitions = {task["task_id"]: task for task in tasks}
    finishes: dict[str, int] = {}
    for item in scheduled_tasks:
        finishes[item["dish_id"]] = max(finishes.get(item["dish_id"], 0), item["end_offset_sec"])
    if len(finishes) < 2:
        return 0
    max_finish = max(finishes.values())
    if max_finish - min(finishes.values()) <= target_spread_sec:
        return 0

    locked_dishes = {
        item["dish_id"]
        for item in scheduled_tasks
        if item["task_id"] in locked_tasks
    }
    locked_ids = set(locked_tasks)
    shifted_tasks = 0
    for dish_id in sorted(finishes, key=lambda key: finishes[key]):
        if dish_id in locked_dishes:
            continue
        target_shift = max_finish - finishes[dish_id]
        if target_shift <= 0:
            continue
        dish_tasks = sorted(
            (item for item in scheduled_tasks if item["dish_id"] == dish_id),
            key=lambda item: (item["start_offset_sec"], item["end_offset_sec"]),
        )
        if not dish_tasks:
            continue
        finish_task_id = max(dish_tasks, key=lambda item: item["end_offset_sec"])["task_id"]
        # Try the largest useful shift first, then progressively shorter ones.
        # For each shift, move the smallest suffix that can absorb it: often
        # only the final serving step needs to wait, which avoids disturbing
        # earlier prep/cook work and the single operator.
        applied = 0
        applied_ids: set[str] = set()
        candidate = target_shift
        while candidate > 0 and not applied:
            for count in range(1, len(dish_tasks) + 1):
                shift_ids = {item["task_id"] for item in dish_tasks[-count:]}
                if finish_task_id not in shift_ids or shift_ids & locked_ids:
                    continue
                if _shift_is_valid(scheduled_tasks, definitions, request, shift_ids, candidate):
                    applied = candidate
                    applied_ids = shift_ids
                    break
            if not applied:
                candidate -= 300 if candidate > 300 else candidate
        if not applied:
            continue
        for item in scheduled_tasks:
            if item["task_id"] in applied_ids:
                item["start_offset_sec"] += applied
                item["end_offset_sec"] += applied
                shifted_tasks += 1
        finishes[dish_id] = max(
            item["end_offset_sec"] for item in scheduled_tasks if item["dish_id"] == dish_id
        )
    return shifted_tasks


def _error_response(
    request: dict[str, Any], code: str, message: str, elapsed_ms: int, *, status: str = "INFEASIBLE"
) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "request_id": request["request_id"],
        "schedule_id": f"{request['request_id']}_schedule",
        "solver": {"status": status, "objective_value": None, "best_bound": None, "gap": None, "duration_ms": elapsed_ms},
        "metrics": {"makespan_sec": 0, "finish_spread_sec": 0, "max_continuous_manual_sec": 0, "device_conflicts": 0, "dependency_violations": 0, "target_delay_sec": 0, "serial_baseline_sec": 0, "makespan_compression_ratio": 1.0},
        "tasks": [],
        "validation": {"valid": False, "errors": [{"code": code, "message": message, "path": None}]},
        "timings_ms": {"parse": 0, "validation": 0, "solve": elapsed_ms, "notification": 0, "total": elapsed_ms},
        "notifications": [],
    }


def schedule(
    request: dict[str, Any],
    config: SchedulerConfig | None = None,
    *,
    locked_tasks: dict[str, dict[str, Any]] | None = None,
    start_floors: dict[str, int] | None = None,
    include_notifications: bool = True,
    previous_schedule: dict[str, Any] | None = None,
    stage_diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a V1-shaped schedule from a validated schedule request."""
    config = config or SchedulerConfig()
    started = perf_counter()
    tasks = request["tasks"]
    locked_tasks = locked_tasks or {}
    start_floors = start_floors or {}
    devices = request["device_config"]["devices"]
    objective = request.get("objective") or {}
    max_solve_time_sec = float(objective.get("max_solve_time_sec") or config.max_solve_time_sec)
    manual_merge_gap_sec = (
        int(objective["manual_merge_gap_sec"]) if objective.get("manual_merge_gap_sec") is not None else 30
    )
    # The aggregate duration is a useful baseline, but dynamic replanning may
    # pin a task far into the future (for example after a delay event).  The
    # model horizon must cover every fixed lower bound as well as the work
    # itself; otherwise a valid delayed/locked schedule is rejected merely
    # because its end lies beyond the old aggregate horizon.
    baseline_horizon = sum(task["duration_sec"] for task in tasks)
    task_ids = {task["task_id"] for task in tasks}
    latest_fixed_start = max(
        [
            *[start_floors[task_id] for task_id in start_floors if task_id in task_ids],
            *[locked["start_offset_sec"] for task_id, locked in locked_tasks.items() if task_id in task_ids],
            0,
        ]
    )
    # Keep one aggregate-duration worth of slack after the latest fixed start,
    # because dependent or resource-conflicting tasks may all have to follow it.
    horizon = max(baseline_horizon + latest_fixed_start, 1)
    model = cp_model.CpModel()
    starts: dict[str, cp_model.IntVar] = {}
    ends: dict[str, cp_model.IntVar] = {}
    intervals: dict[str, cp_model.IntervalVar] = {}
    device_choices: dict[str, list[tuple[dict[str, Any], cp_model.BoolVar]]] = {}
    device_intervals: dict[str, list[tuple[cp_model.IntervalVar, int]]] = {}
    operator_intervals: list[tuple[cp_model.IntervalVar, int]] = []
    manual_segments: list[tuple[cp_model.IntVar, int, cp_model.IntVar]] = []

    for task in tasks:
        task_id = task["task_id"]
        duration = task["duration_sec"]
        starts[task_id] = model.NewIntVar(0, horizon, f"start_{task_id}")
        ends[task_id] = model.NewIntVar(0, horizon, f"end_{task_id}")
        intervals[task_id] = model.NewIntervalVar(starts[task_id], duration, ends[task_id], f"interval_{task_id}")
        if task_id in start_floors:
            model.Add(starts[task_id] >= start_floors[task_id])
        locked = locked_tasks.get(task_id)
        if locked is not None:
            model.Add(starts[task_id] == locked["start_offset_sec"])
        for predecessor in task["predecessors"]:
            model.Add(starts[task_id] >= ends[predecessor])

        requirement = task.get("device_requirement")
        if requirement:
            candidates = _compatible_devices(task, devices)
            # Completed/locked work is history, not future device demand: retain
            # its original assignment even when that device has since failed.
            if locked is not None:
                assigned = set(locked.get("assigned_resources", []))
                historical = [
                    device for device in devices
                    if device["device_id"] in assigned
                    and device["device_id"] not in {item["device_id"] for item in candidates}
                    and _compatible_devices(task, [{**device, "available": True}])
                ]
                candidates.extend(historical)
            if not candidates:
                elapsed_ms = int((perf_counter() - started) * 1000)
                return _error_response(request, "NO_COMPATIBLE_DEVICE", f"任务 {task_id} 没有可用的兼容设备", elapsed_ms)
            choices: list[tuple[dict[str, Any], cp_model.BoolVar]] = []
            for device in candidates:
                selected = model.NewBoolVar(f"assign_{task_id}_{device['device_id']}")
                optional = model.NewOptionalIntervalVar(
                    starts[task_id], duration, ends[task_id], selected, f"device_{task_id}_{device['device_id']}"
                )
                device_intervals.setdefault(device["device_id"], []).append((optional, requirement["capacity_units"]))
                choices.append((device, selected))
            model.AddExactlyOne(selected for _, selected in choices)
            if task_id in locked_tasks:
                assigned = set(locked_tasks[task_id].get("assigned_resources", []))
                matching = [device for device, _ in choices if device["device_id"] in assigned]
                if len(matching) != 1:
                    elapsed_ms = int((perf_counter() - started) * 1000)
                    return _error_response(request, "LOCKED_RESOURCE_INVALID", f"Locked task {task_id} has no compatible assigned device", elapsed_ms)
                for device, selected in choices:
                    model.Add(selected == (device["device_id"] == matching[0]["device_id"]))
            device_choices[task_id] = choices

        segments = task.get("manual_segments", [])
        if task.get("manual_required") and not segments:
            segments = [{"offset_sec": 0, "duration_sec": task["manual_duration_sec"]}]
        for index, segment in enumerate(segments):
            manual_start = model.NewIntVar(0, horizon, f"manual_start_{task_id}_{index}")
            manual_end = model.NewIntVar(0, horizon, f"manual_end_{task_id}_{index}")
            model.Add(manual_start == starts[task_id] + segment["offset_sec"])
            model.Add(manual_end == manual_start + segment["duration_sec"])
            manual_interval = model.NewIntervalVar(
                manual_start, segment["duration_sec"], manual_end, f"manual_{task_id}_{index}"
            )
            operator_intervals.append((manual_interval, 1))
            manual_segments.append((manual_start, segment["duration_sec"], manual_end))

    # Steamer/oven settings mutex: the V1 contract forbids overlapping tasks
    # that require different modes or temperatures on the same device, even
    # when the device has spare capacity (capacity_units >= 2). The independent
    # validator checks the same rule, so modelling it here keeps the solver from
    # ever producing a conflict the post-hoc check would reject.
    for device in devices:
        if device["device_type"] not in {"steamer", "oven"}:
            continue
        device_id = device["device_id"]
        refs: list[tuple[str, dict[str, Any] | None, Any]] = []
        for task in tasks:
            task_id = task["task_id"]
            if task_id not in device_choices:
                continue
            for candidate, selected in device_choices[task_id]:
                if candidate["device_id"] == device_id:
                    refs.append((task_id, task.get("device_requirement"), selected))
                    break
        for i in range(len(refs)):
            task_a, req_a, sel_a = refs[i]
            for j in range(i + 1, len(refs)):
                task_b, req_b, sel_b = refs[j]
                if not _settings_conflict(req_a, req_b):
                    continue
                both = model.NewBoolVar(f"settings_both_{device_id}_{task_a}_{task_b}")
                model.Add(both <= sel_a)
                model.Add(both <= sel_b)
                model.Add(both >= sel_a + sel_b - 1)
                order = model.NewBoolVar(f"settings_order_{device_id}_{task_a}_{task_b}")
                model.Add(ends[task_a] <= starts[task_b]).OnlyEnforceIf([order, both])
                model.Add(ends[task_b] <= starts[task_a]).OnlyEnforceIf([order.Not(), both])

    for device_id, resource_intervals in device_intervals.items():
        device = next(item for item in devices if item["device_id"] == device_id)
        model.AddCumulative(
            [interval for interval, _ in resource_intervals],
            [demand for _, demand in resource_intervals],
            device["capacity_units"],
        )
    if operator_intervals:
        model.AddCumulative(
            [interval for interval, _ in operator_intervals],
            [demand for _, demand in operator_intervals],
            request["device_config"]["operator_count"],
        )

    # Dish finish times and finish spread (max dish end - min dish end).
    dish_ids = sorted({task["dish_id"] for task in tasks})
    dish_ends: dict[str, cp_model.IntVar] = {}
    for dish_id in dish_ids:
        dish_ends[dish_id] = model.NewIntVar(0, horizon, f"dish_end_{dish_id}")
        model.AddMaxEquality(
            dish_ends[dish_id], [ends[task["task_id"]] for task in tasks if task["dish_id"] == dish_id]
        )
    finish_spread = model.NewIntVar(0, horizon, "finish_spread")
    max_dish_end = model.NewIntVar(0, horizon, "max_dish_end")
    min_dish_end = model.NewIntVar(0, horizon, "min_dish_end")
    model.AddMaxEquality(max_dish_end, list(dish_ends.values()))
    model.AddMinEquality(min_dish_end, list(dish_ends.values()))
    model.Add(finish_spread == max_dish_end - min_dish_end)

    makespan = model.NewIntVar(0, horizon, "makespan")
    model.AddMaxEquality(makespan, list(ends.values()))

    # Continuous manual operation (the V1 max-continuous-manual metric). Two
    # manual segments whose gap is at most `manual_merge_gap_sec` merge into one
    # block, and the objective is the longest block's span. This is modelled
    # exactly (see `_add_continuous_manual_objective`) so the third solve stage
    # optimises the same quantity the response reports.
    continuous_manual = _add_continuous_manual_objective(
        model, manual_segments, manual_merge_gap_sec, horizon
    )

    # Hints are advisory only. They never replace locked-task equalities, device
    # capacity, dependencies or the lexicographic objectives. Initial scheduling
    # deliberately follows its original, hint-free path.
    use_hints = previous_schedule is not None and config.enable_replan_warm_start
    if use_hints:
        old_tasks = {task["task_id"]: task for task in previous_schedule.get("tasks", [])}
        for task_id, start in starts.items():
            old = old_tasks.get(task_id)
            if old is None or task_id in locked_tasks:
                continue  # New dishes have no previous position; history is fixed.
            old_start = old.get("start_offset_sec")
            if (isinstance(old_start, int) and 0 <= old_start <= horizon
                    and old_start >= start_floors.get(task_id, 0)):
                model.AddHint(start, old_start)
            assignments = set(old.get("assigned_resources", []))
            choices = device_choices.get(task_id, [])
            # Do not hint all-false after a device fails; ExactlyOne requires
            # selecting a *currently* compatible unit instead.
            if any(device["device_id"] in assignments for device, _ in choices):
                for device, selected in choices:
                    model.AddHint(selected, int(device["device_id"] in assignments))

    deadline = perf_counter() + max_solve_time_sec
    solved_var_counts: dict[int, int] = {}

    def solve_stage(
        name: str, incumbent: cp_model.CpSolver | None = None, *, time_cap_sec: float | None = None
    ) -> tuple[cp_model.CpSolver | None, int]:
        prepared_at = perf_counter()
        if use_hints and incumbent is not None:
            # Every phase receives one consistent incumbent, including the
            # continuous-manual auxiliary booleans. ClearHints avoids duplicate
            # hints when switching objectives (and after adding tie-break vars).
            model.ClearHints()
            for index in range(solved_var_counts[id(incumbent)]):
                var = model.GetIntVarFromProtoIndex(index)
                model.AddHint(var, incumbent.Value(var))
        hint_count = len(model.Proto().solution_hint.vars) if stage_diagnostics is not None else 0
        remaining = deadline - perf_counter()
        if time_cap_sec is not None:
            remaining = min(remaining, time_cap_sec)
        if remaining <= 0:
            if stage_diagnostics is not None:
                stage_diagnostics.append({"stage": name, "status": "NO_BUDGET", "solve_ms": 0.0,
                                          "prepare_ms": round((perf_counter() - prepared_at) * 1000, 3),
                                          "hint_count": hint_count, "remaining_ms": 0.0})
            return None, cp_model.UNKNOWN
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = remaining
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = config.seed
        solve_started = perf_counter()
        status = solver.Solve(model)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            solved_var_counts[id(solver)] = len(model.Proto().variables)
        if stage_diagnostics is not None:
            stage_diagnostics.append({
                "stage": name, "status": _status_name(status),
                "solve_ms": round((perf_counter() - solve_started) * 1000, 3),
                "prepare_ms": round((solve_started - prepared_at) * 1000, 3),
                "hint_count": hint_count, "remaining_ms": round(remaining * 1000, 3),
                "objective_value": solver.ObjectiveValue() if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None,
                "best_bound": solver.BestObjectiveBound() if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None,
            })
        return solver, status

    # Stage 1: minimise finish spread (highest-priority soft objective).
    model.Minimize(finish_spread)
    solver, status = solve_stage("finish_spread")
    if solver is None or status == cp_model.UNKNOWN:
        return _error_response(
            request,
            "SOLVER_TIMEOUT",
            "求解器在时限内没有找到可行排程",
            int((perf_counter() - started) * 1000),
            status="UNKNOWN",
        )
    if status == cp_model.INFEASIBLE:
        return _error_response(request, "NO_FEASIBLE_SCHEDULE", "当前约束下无法生成可行排程", int((perf_counter() - started) * 1000))
    model.Add(finish_spread <= solver.Value(finish_spread))
    final_solver = solver
    all_optimal = status == cp_model.OPTIMAL
    makespan_bound: int | None = None

    # Stage 2: minimise makespan subject to the pinned finish spread.
    model.ClearObjective()
    model.Minimize(makespan)
    solver, status = solve_stage("makespan", final_solver)
    if solver is not None and status not in {cp_model.INFEASIBLE, cp_model.UNKNOWN}:
        model.Add(makespan <= solver.Value(makespan))
        makespan_bound = solver.BestObjectiveBound()
        final_solver = solver
        all_optimal = all_optimal and status == cp_model.OPTIMAL

        # Stage 3: minimise continuous manual operation subject to the pinned
        # spread and makespan. When there are no manual segments the metric is
        # already 0, so there is nothing left to optimise.
        if continuous_manual is not None:
            model.ClearObjective()
            model.Minimize(continuous_manual)
            solver, status = solve_stage("continuous_manual", final_solver)
            if solver is not None and status not in {cp_model.INFEASIBLE, cp_model.UNKNOWN}:
                final_solver = solver
                all_optimal = all_optimal and status == cp_model.OPTIMAL
            else:
                all_optimal = False
    else:
        all_optimal = False

    # Optional initial-schedule tie-break: a short washing/cutting task may be
    # left idle for hours while other dishes cook. Never force it into place.
    # Only consider a >3-hour DIRECT gap when the three official Level 3
    # objectives have already been PROVEN optimal. Normal 1-2 hour gaps are
    # deliberately ignored, as are every dynamic replan and required hold.
    #
    # The extra solve receives at most 80 ms INSIDE the existing solve budget,
    # and only runs with >=1 s spare and total elapsed time under 3.5 s. It
    # must not jeopardise the <5 s excellent-band target.
    spare = deadline - perf_counter()
    if (previous_schedule is None and all_optimal and spare >= 1.0
            and perf_counter() - started < 3.5):
        candidate_edges = fresh_prep_edges(tasks)
        delayed_edges = unusually_idle_edges(candidate_edges, starts, ends, final_solver)
        if delayed_edges:
            old_solver = final_solver
            # The first two objectives have already been pinned by stages 1/2.
            # The third is pinned here. Thus the tie-break CANNOT trade away
            # finish spread, makespan, or continuous manual operation.
            if continuous_manual is not None:
                model.Add(continuous_manual <= old_solver.Value(continuous_manual))
            model.ClearObjective()
            model.Minimize(sum(starts[consumer] - ends[prep] for prep, consumer in delayed_edges))
            candidate_solver, candidate_status = solve_stage("fresh_prep_tiebreak", old_solver, time_cap_sec=0.08)
            if candidate_solver is not None and candidate_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                objectives = [finish_spread, makespan]
                if continuous_manual is not None:
                    objectives.append(continuous_manual)
                old_gap = sum(old_solver.Value(starts[c]) - old_solver.Value(ends[p]) for p, c in delayed_edges)
                new_gap = sum(candidate_solver.Value(starts[c]) - candidate_solver.Value(ends[p]) for p, c in delayed_edges)
                if (all(candidate_solver.Value(v) == old_solver.Value(v) for v in objectives)
                        and new_gap < old_gap):
                    final_solver = candidate_solver

    # Replan-only lexicographic tie-break. Never relax the existing Level 3
    # objectives: apply this only after all three stages proved optimal, and
    # pin their optimal values before solving any disturbance objective.
    # A timeout at either tie-break stage retains the last valid solution.
    if previous_schedule is not None and all_optimal:
        if continuous_manual is not None:
            model.Add(continuous_manual <= final_solver.Value(continuous_manual))
        old_tasks = {task["task_id"]: task for task in previous_schedule.get("tasks", [])}
        displacement = []
        resource_changes = []
        for task_id, old in old_tasks.items():
            if task_id not in starts or task_id in locked_tasks:
                continue
            shift = model.NewIntVar(0, horizon, f"replan_shift_{task_id}")
            model.AddAbsEquality(shift, starts[task_id] - old["start_offset_sec"])
            displacement.append(shift)
            old_resources = set(old.get("assigned_resources", []))
            if task_id in device_choices:
                for device, selected in device_choices[task_id]:
                    if device["device_id"] in old_resources:
                        resource_changes.append(1 - selected)
        if displacement or resource_changes:
            if displacement:
                total_shift = model.NewIntVar(0, horizon * len(displacement), "replan_total_shift")
                model.Add(total_shift == sum(displacement))
                model.ClearObjective()
                model.Minimize(total_shift)
                candidate_solver, tie_status = solve_stage("start_displacement", final_solver)
                if candidate_solver is not None and tie_status in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
                    final_solver = candidate_solver
                    if tie_status == cp_model.OPTIMAL and resource_changes:
                        model.Add(total_shift == candidate_solver.Value(total_shift))
                        model.ClearObjective()
                        model.Minimize(sum(resource_changes))
                        resource_solver, resource_status = solve_stage("resource_changes", final_solver)
                        if resource_solver is not None and resource_status in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
                            final_solver = resource_solver
            elif resource_changes:
                model.ClearObjective()
                model.Minimize(sum(resource_changes))
                candidate_solver, tie_status = solve_stage("resource_changes", final_solver)
                if candidate_solver is not None and tie_status in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
                    final_solver = candidate_solver

    if previous_schedule is not None and not all_optimal and stage_diagnostics is not None:
        stage_diagnostics.append({
            "stage": "disturbance_tiebreak", "status": "SKIPPED_LEVEL3_NOT_OPTIMAL",
            "solve_ms": 0.0, "prepare_ms": 0.0, "hint_count": 0,
            "remaining_ms": round(max(0.0, deadline - perf_counter()) * 1000, 3),
        })

    elapsed_ms = int((perf_counter() - started) * 1000)
    status_name = "OPTIMAL" if all_optimal else "FEASIBLE"

    scheduled_tasks = []
    for task in tasks:
        task_id = task["task_id"]
        resources: list[str] = []
        if task_id in device_choices:
            resources.extend(device["device_id"] for device, selected in device_choices[task_id] if final_solver.Value(selected))
        if task.get("manual_required"):
            resources.append("operator_1")
        scheduled_tasks.append(
            {
                "task_id": task_id,
                "dish_id": task["dish_id"],
                "start_offset_sec": final_solver.Value(starts[task_id]),
                "end_offset_sec": final_solver.Value(ends[task_id]),
                "assigned_resources": resources,
                "status": "PENDING",
                "locked": False,
                "notification_points": [],
            }
        )

    # Close a residual finish-spread gap left by a time-limited CP-SAT stage.
    # This only moves mutable dishes later, never touches locked history, and
    # every candidate shift is re-checked against all hard constraints.
    spread_target = objective.get("finish_spread_target_sec")
    if spread_target is None:
        spread_target = config.finish_spread_target_sec
    shifted_tasks = _align_dish_finishes(
        scheduled_tasks,
        tasks,
        request,
        locked_tasks,
        target_spread_sec=int(spread_target),
    )
    if stage_diagnostics is not None and shifted_tasks:
        stage_diagnostics.append({
            "stage": "finish_alignment",
            "status": "APPLIED",
            "shifted_task_count": shifted_tasks,
            "target_spread_sec": int(spread_target),
        })
    finish_spread_value = finish_spread_sec(scheduled_tasks)
    max_continuous_manual_value = max_continuous_manual_sec(
        scheduled_tasks, tasks, merge_gap_sec=manual_merge_gap_sec
    )
    objective_value = final_solver.Value(makespan)
    gap = max(0.0, objective_value - makespan_bound) if makespan_bound is not None else None
    serial_baseline = serial_baseline_makespan_sec(tasks)

    notification_ms = 0
    notifications: list[dict[str, Any]] = []
    if include_notifications:
        notification_started = perf_counter()
        notifications, points_by_task = build_key_node_plan(scheduled_tasks, tasks)
        created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        for notification in notifications:
            notification["created_at"] = created_at
        for scheduled_task in scheduled_tasks:
            scheduled_task["notification_points"] = points_by_task.get(scheduled_task["task_id"], [])
        notification_ms = int((perf_counter() - notification_started) * 1000)

    return {
        "schema_version": "1.0",
        "request_id": request["request_id"],
        "schedule_id": f"{request['request_id']}_schedule",
        "solver": {
            "status": status_name,
            "objective_value": objective_value,
            "best_bound": makespan_bound,
            "gap": gap,
            "duration_ms": elapsed_ms,
        },
        "metrics": {
            "makespan_sec": objective_value,
            "finish_spread_sec": finish_spread_value,
            "max_continuous_manual_sec": max_continuous_manual_value,
            "device_conflicts": 0,
            "dependency_violations": 0,
            "target_delay_sec": 0,
            "serial_baseline_sec": serial_baseline,
            "makespan_compression_ratio": makespan_compression_ratio(objective_value, serial_baseline),
        },
        "tasks": scheduled_tasks,
        "validation": {"valid": True, "errors": []},
        "timings_ms": {"parse": 0, "validation": 0, "solve": elapsed_ms, "notification": notification_ms, "total": elapsed_ms + notification_ms},
        "notifications": notifications,
    }
