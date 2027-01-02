---
name: cookflow
description: Uses the CookFlow repository to find official recipes, parse cooking steps into structured tasks, schedule multiple dishes around kitchen equipment, and replan after delays, device failures, or added dishes. 用于在灶序中查菜谱、提取烹饪任务、安排多菜并行烹饪或根据现场事件重新排程。
---

# 灶序烹饪调度

在 CookFlow 仓库根目录执行命令。先确认本地后端可访问（默认 `http://127.0.0.1:8000/health`）。启动方法见根目录 README 的「后端」。已有其他端口的后端时，把 `--base-url` 放在子命令前。

1. **查找并解析菜谱。** 用 `python3 scripts/cookflow.py recipes --query 鲈鱼` 获取名称和 `recipe_id`。有多个匹配且用户意图不明确时，先确认菜名。用 `python3 scripts/cookflow.py parse --recipe-id <recipe_id>` 获取任务，或以 `parse --file recipe.json` 解析符合 `contracts/v1/schemas/recipe.schema.json` 的自备菜谱。检查任务的 `field_status`，向用户确认会影响排程的缺失时长、设备和能力约束。
2. **生成排程。** 将已确认的任务、可用设备、人工资源和目标时间按 `contracts/v1/schemas/schedule-request.schema.json` 组织为请求。执行 `python3 scripts/cookflow.py schedule request.json > schedule.json`。仅演示时可使用 `fixtures/v1/four-dish-normal.json`。检查 `validation.valid`，再用 `tasks`、`metrics` 和 `notifications` 说明先后顺序、预计耗时和提醒。
3. **按事件重排。** 收集当前排程、与之对应的排程请求和实际事件，根据 `contracts/v1/schemas/replan-request.schema.json` 封装为 `current_schedule`、`schedule_request`、`event` 三个字段。延迟事件可参考 `contracts/v1/examples/event-request-v1.json`，使用当前排程中的 `schedule_id` 和 `task_id`，并提供新的 `event_id`。执行 `python3 scripts/cookflow.py replan replan.json`，检查返回的 `schedule.validation.valid`，并根据 `changes` 和 `schedule.notifications` 说明新的安排。连续重排时，沿用最新的排程和对应的设备、任务配置。

CLI 成功时将 JSON 写到标准输出，失败时在标准错误保留 API 错误并返回非零退出码。排程失败时，根据错误提示确认缺失约束或请用户选择调整项，再重新求解。
