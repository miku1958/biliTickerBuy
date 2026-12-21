import datetime
import html
import json
import os
import threading
import time
import uuid

import gradio as gr
from gradio import SelectData
from loguru import logger

from app_cmd.config.BuyConfig import BuyConfig
from app_cmd.config.ConfigBasic import (
    DEFAULT_SQUAT_INTERVAL_MS,
    MIN_SQUAT_INTERVAL_MS,
)
from tab.log import (
    TASK_COMPLETED_MARKER,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_EXITED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_STOPPED,
    TASK_STOPPED_MARKER,
    log_contains_marker,
    refresh_task_panel,
    render_task_manager_panel,
    stop_all_running_tasks,
    visible_task_entries,
)
from task.buy import buy_new_terminal
from util import (
    ConfigDB,
    GlobalStatusInstance,
    LOG_DIR,
    TEMP_PATH,
    runtime_state_reader,
    runtime_state_writer,
)
from util.Constant import (
    BEIJING_TZ,
    DEFAULT_MAX_LOG_FILES,
    DEFAULT_MAX_RUN_DIRS,
    DEFAULT_REQUEST_INTERVAL,
    DEFAULT_START_DELAY_MS,
    GO_LAST_STATE_KEY,
    GO_SAVED_CONFIG_FILES_STATE_KEY,
    GO_UPLOADED_FILES_STATE_KEY,
)
from util.TimeUtil import create_time_service
from util.proxy.ProxyManager import ProxyManager


def withTimeString(string):
    return (
        f"{datetime.datetime.now(BEIJING_TZ).strftime('%Y-%m-%d %H:%M:%S')}: {string}"
    )


def _build_task_log_path(filename: str) -> str:
    filename_only = os.path.splitext(os.path.basename(filename))[0]
    safe_name = "".join(
        ch if ch.isalnum() or ch in "-_." else "_" for ch in filename_only
    )
    safe_name = safe_name.strip("._") or "task"
    return os.path.join(LOG_DIR, f"{safe_name}_{uuid.uuid4().hex[:8]}.log")


def _build_task_proxy_list(
    proxy_string: str | None, *, include_direct: bool
) -> list[str]:
    proxies = ProxyManager.parse_proxy_list(proxy_string)
    proxies = [proxy for proxy in proxies if proxy.lower() != "none"]
    if include_direct:
        return ["none", *proxies]
    return proxies


def _parse_sale_start(value) -> datetime.datetime | None:
    if isinstance(value, (int, float)):
        return datetime.datetime.fromtimestamp(value, tz=BEIJING_TZ)
    if isinstance(value, str) and value.strip():
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.datetime.strptime(value, fmt).replace(tzinfo=BEIJING_TZ)
            except ValueError:
                continue
    return None


def _preview_value(value) -> str:
    if value in (None, "", []):
        return "-"
    if isinstance(value, list):
        return "、".join(str(item) for item in value) if value else "-"
    return str(value)


def _format_price_cents(value) -> str:
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return _preview_value(value)
    return f"¥{amount / 100:.2f}"


def _format_buyer_identity(buyer_info) -> str:
    if not isinstance(buyer_info, list) or not buyer_info:
        return "-"

    id_type_map = {
        0: "身份证",
        1: "护照",
        2: "港澳居民来往内地通行证",
        3: "台湾居民来往大陆通行证",
        4: "外国人永久居留身份证",
    }
    items: list[str] = []
    for buyer in buyer_info:
        if not isinstance(buyer, dict):
            continue
        name = _preview_value(buyer.get("name"))
        id_type = id_type_map.get(buyer.get("id_type"), "未知证件")
        items.append(f"{name}（{id_type}）")
    return "、".join(items) if items else "-"


def _render_ticket_preview(config: dict) -> str:
    items = [
        ("账号", _preview_value(config.get("username"))),
        ("票数", _preview_value(config.get("count"))),
        ("单价", _format_price_cents(config.get("pay_money"))),
    ]
    item_html = "".join(
        (
            '<div class="btb-mini-card">'
            f"<strong>{html.escape(label)}</strong>"
            f"<span>{html.escape(value)}</span>"
            "</div>"
        )
        for label, value in items
    )
    return f"""
    <div class="btb-ticket-panel btb-ticket-panel--compact">
        <div class="btb-mini-grid btb-mini-grid--triple">{item_html}</div>
        <div class="btb-mini-card btb-ticket-panel__delivery">
            <strong>详细信息</strong>
            <span>{html.escape(_preview_value(config.get("detail") or "-"))}</span>
            <span>{html.escape(f"实名：{_format_buyer_identity(config.get('buyer_info'))}")}</span>
        </div>
    </div>
    """


_KEEP_DATETIME_VALUE = "__BTB_KEEP_DATETIME__"
_SYNC_DATETIME_JS = f"""
(value) => {{
    const input = document.getElementById("datetime");
    if (value === "{_KEEP_DATETIME_VALUE}") {{
        return input ? input.value : "";
    }}
    if (input) {{
        input.value = value || "";
    }}
    return value || "";
}}
"""
RESTORE_GO_UI_JS = """
(payloadText) => {
    let payload = {};
    try {
        payload = JSON.parse(payloadText || "{}");
    } catch (_err) {
        payload = {};
    }
    const timeStart = typeof payload.time_start === "string" ? payload.time_start : "";
    const input = document.getElementById("datetime");
    if (input) {
        input.value = timeStart;
        if (!input.dataset.btbTimeSyncBound) {
            input.dataset.btbTimeSyncBound = "1";
            const pushTimeToGradio = () => {
                const syncBox = document.querySelector(
                    "#btb-go-time-sync textarea, #btb-go-time-sync input"
                );
                if (!syncBox || syncBox.value === input.value) {
                    return;
                }
                const proto = Object.getPrototypeOf(syncBox);
                const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
                if (setter) {
                    setter.call(syncBox, input.value);
                } else {
                    syncBox.value = input.value;
                }
                syncBox.dispatchEvent(new Event("input", { bubbles: true }));
            };
            input.addEventListener("change", pushTimeToGradio);
            input.addEventListener("input", pushTimeToGradio);
        }
    }
    if (payload.scroll_to_go_btn) {
        let attempts = 0;
        const focusGoBtn = () => {
            attempts += 1;
            const target = document.getElementById("btb-go-start-btn");
            const btn = target
                ? (target.tagName === "BUTTON" ? target : target.querySelector("button") || target)
                : null;
            if (btn && btn.offsetParent !== null) {
                btn.scrollIntoView({ behavior: "smooth", block: "center" });
                try {
                    btn.focus({ preventScroll: true });
                } catch (_err) {
                    // ignore focus restrictions
                }
                return;
            }
            if (attempts < 30) {
                window.setTimeout(focusGoBtn, 80);
            }
        };
        window.requestAnimationFrame(focusGoBtn);
    }
    return input ? input.value : timeStart;
}
"""
_GO_STATE_LOCK = threading.Lock()
_VALID_SQUAT_SOURCES = {"stock_check", "getv2"}
_MAX_PERSISTED_GO_TASKS = 50


def _coerce_int(value, default: int, *, minimum: int | None = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if minimum is not None:
        parsed = max(minimum, parsed)
    return parsed


def _normalize_canonical_paths(files) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for path in _normalize_file_paths(files):
        canonical = os.path.abspath(path)
        if canonical in seen:
            continue
        seen.add(canonical)
        normalized.append(canonical)
    return normalized


def _normalize_task_records(raw_tasks) -> list[dict]:
    if not isinstance(raw_tasks, list):
        return []
    records: list[dict] = []
    seen_logs: set[str] = set()
    for item in raw_tasks:
        if not isinstance(item, dict):
            continue
        log_file = item.get("log_file")
        if not isinstance(log_file, str) or not log_file.strip():
            continue
        canonical_log = os.path.abspath(log_file.strip())
        if canonical_log in seen_logs:
            continue
        seen_logs.add(canonical_log)
        title = str(item.get("title") or os.path.basename(canonical_log))
        mode = str(item.get("mode") or "终端")
        raw_pid = item.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        raw_owner_pid = item.get("owner_pid")
        owner_pid = (
            int(raw_owner_pid)
            if isinstance(raw_owner_pid, int) and not isinstance(raw_owner_pid, bool)
            else None
        )
        raw_created = item.get("created_at")
        try:
            created_at = float(raw_created) if raw_created is not None else 0.0
        except (TypeError, ValueError):
            created_at = 0.0
        records.append(
            {
                "title": title,
                "mode": mode,
                "log_file": canonical_log,
                "pid": pid,
                "owner_pid": owner_pid,
                "created_at": created_at,
                "completed": bool(item.get("completed")),
            }
        )
    return records[:_MAX_PERSISTED_GO_TASKS]


def _default_persisted_go_state() -> dict:
    return {
        "saved_config_files": [],
        "uploaded_config_files": [],
        "time_start": "",
        "start_delay_ms": DEFAULT_START_DELAY_MS,
        "use_local_time": False,
        "squat_mode": False,
        "squat_tier_filter": "",
        "squat_interval_ms": DEFAULT_SQUAT_INTERVAL_MS,
        "squat_source": "stock_check",
        "expected_task_count": 0,
        "run_completed": False,
        "tasks": [],
    }


def _normalize_persisted_go_state(raw) -> dict:
    state = _default_persisted_go_state()
    if not isinstance(raw, dict):
        return state
    if "saved_config_files" in raw:
        state["saved_config_files"] = _normalize_canonical_paths(
            raw.get("saved_config_files")
        )
    if "uploaded_config_files" in raw:
        state["uploaded_config_files"] = _normalize_canonical_paths(
            raw.get("uploaded_config_files")
        )
    if "time_start" in raw and isinstance(raw.get("time_start"), str):
        state["time_start"] = raw["time_start"].strip()
    if "start_delay_ms" in raw:
        state["start_delay_ms"] = _coerce_int(
            raw.get("start_delay_ms"), DEFAULT_START_DELAY_MS, minimum=0
        )
    if "use_local_time" in raw:
        state["use_local_time"] = bool(raw.get("use_local_time"))
    if "squat_mode" in raw:
        state["squat_mode"] = bool(raw.get("squat_mode"))
    if "squat_tier_filter" in raw and raw.get("squat_tier_filter") is not None:
        state["squat_tier_filter"] = str(raw.get("squat_tier_filter")).strip()
    if "squat_interval_ms" in raw:
        state["squat_interval_ms"] = _coerce_int(
            raw.get("squat_interval_ms"),
            DEFAULT_SQUAT_INTERVAL_MS,
            minimum=MIN_SQUAT_INTERVAL_MS,
        )
    raw_source = str(raw.get("squat_source") or "").strip().lower()
    if raw_source in _VALID_SQUAT_SOURCES:
        state["squat_source"] = raw_source
    if "expected_task_count" in raw:
        state["expected_task_count"] = _coerce_int(
            raw.get("expected_task_count"), 0, minimum=0
        )
    if "run_completed" in raw:
        state["run_completed"] = bool(raw.get("run_completed"))
    if "tasks" in raw:
        state["tasks"] = _normalize_task_records(raw.get("tasks"))
    return state


def _load_persisted_go_state() -> dict:
    return _normalize_persisted_go_state(ConfigDB.get(GO_LAST_STATE_KEY))


def _apply_task_completion_from_logs(state: dict) -> tuple[dict, bool]:
    changed = False
    updated_tasks: list[dict] = []
    for task in state["tasks"]:
        item = dict(task)
        if (
            not item["completed"]
            and os.path.isfile(item["log_file"])
            and log_contains_marker(item["log_file"], TASK_COMPLETED_MARKER)
        ):
            item["completed"] = True
            changed = True
        updated_tasks.append(item)

    required_count = max(state["expected_task_count"], len(updated_tasks))
    run_completed = bool(state["run_completed"])
    if (
        not run_completed
        and required_count > 0
        and len(updated_tasks) >= required_count
        and all(item["completed"] for item in updated_tasks)
    ):
        run_completed = True
        changed = True

    if not changed:
        return state, False
    updated = dict(state)
    updated["tasks"] = updated_tasks
    updated["run_completed"] = run_completed
    return updated, True


def sync_persisted_go_task_completion() -> dict:
    with _GO_STATE_LOCK:
        current = _load_persisted_go_state()
        updated, changed = _apply_task_completion_from_logs(current)
        if changed:
            ConfigDB.insert(GO_LAST_STATE_KEY, updated)
        return updated


def _save_persisted_go_state(**updates) -> dict:
    with _GO_STATE_LOCK:
        current = _load_persisted_go_state()
        merged_raw = dict(current)
        merged_raw.update(updates)
        merged = _normalize_persisted_go_state(merged_raw)
        if merged != current:
            ConfigDB.insert(GO_LAST_STATE_KEY, merged)
        return merged


def _append_persisted_go_task(
    *,
    title: str,
    mode: str,
    log_file: str,
    pid: int | None,
    created_at: float,
    owner_pid: int | None = None,
) -> dict:
    with _GO_STATE_LOCK:
        current = _load_persisted_go_state()
        canonical_log = os.path.abspath(log_file)
        remaining = [
            item
            for item in current["tasks"]
            if os.path.abspath(item["log_file"]) != canonical_log
        ]
        new_entry = {
            "title": title,
            "mode": mode,
            "log_file": canonical_log,
            "pid": pid,
            "owner_pid": os.getpid() if owner_pid is None else owner_pid,
            "created_at": created_at,
            "completed": False,
        }
        updated_tasks = [new_entry, *remaining][:_MAX_PERSISTED_GO_TASKS]
        merged = dict(current)
        merged["tasks"] = updated_tasks
        ConfigDB.insert(GO_LAST_STATE_KEY, merged)
        return merged


def prune_persisted_go_tasks(log_files: list[str] | set[str]) -> dict:
    targets = {os.path.abspath(path) for path in log_files if isinstance(path, str) and path.strip()}
    if not targets:
        return _load_persisted_go_state()
    with _GO_STATE_LOCK:
        current = _load_persisted_go_state()
        synced, changed = _apply_task_completion_from_logs(current)
        kept = [
            item
            for item in synced["tasks"]
            if os.path.abspath(item["log_file"]) not in targets
        ]
        if len(kept) != len(synced["tasks"]):
            changed = True
        if changed:
            updated = dict(synced)
            updated["tasks"] = kept
            ConfigDB.insert(GO_LAST_STATE_KEY, updated)
            return updated
        return synced


def restore_persisted_go_tasks(state: dict | None = None) -> int:
    current = (
        sync_persisted_go_task_completion()
        if state is None
        else _apply_task_completion_from_logs(_normalize_persisted_go_state(state))[0]
    )
    existing_logs = {
        os.path.abspath(entry.log_file)
        for entry in GlobalStatusInstance.get_task_logs()
        if entry.log_file
    }
    current_pid = os.getpid()
    restored = 0
    for task in reversed(current["tasks"]):
        log_file = task["log_file"]
        if not os.path.isfile(log_file):
            continue
        canonical_log = os.path.abspath(log_file)
        if canonical_log in existing_logs:
            continue
        same_owner = task["owner_pid"] == current_pid and task["pid"] is not None
        if same_owner:
            restored_pid = task["pid"]
            restored_status = TASK_STATUS_RUNNING
        else:
            # Never reuse a PID from a previous UI process; OS PID recycling could
            # misidentify an unrelated process as running and send signals to it.
            restored_pid = None
            if task["completed"] or log_contains_marker(
                canonical_log, TASK_COMPLETED_MARKER
            ):
                restored_status = TASK_STATUS_COMPLETED
            elif log_contains_marker(canonical_log, TASK_STOPPED_MARKER):
                restored_status = TASK_STATUS_STOPPED
            else:
                restored_status = TASK_STATUS_EXITED
        GlobalStatusInstance.register_task_log(
            title=task["title"],
            mode=task["mode"],
            log_file=canonical_log,
            pid=restored_pid,
            created_at=task["created_at"] or None,
            status=restored_status,
        )
        existing_logs.add(canonical_log)
        restored += 1
    return restored


def has_unfinished_go_state(state: dict | None = None) -> bool:
    current = (
        sync_persisted_go_task_completion()
        if state is None
        else _apply_task_completion_from_logs(_normalize_persisted_go_state(state))[0]
    )
    selected_files = _resolve_selected_config_files(
        current["saved_config_files"],
        current["uploaded_config_files"],
    )
    if not selected_files:
        return False
    if current["run_completed"]:
        return False
    tasks = current["tasks"]
    required_count = max(current["expected_task_count"], len(tasks))
    if (
        required_count > 0
        and len(tasks) >= required_count
        and all(task["completed"] for task in tasks)
    ):
        return False
    return True


def _build_go_restore_payload(state: dict | None = None) -> str:
    current = _load_persisted_go_state() if state is None else _normalize_persisted_go_state(state)
    return json.dumps(
        {
            "time_start": current["time_start"],
            "scroll_to_go_btn": has_unfinished_go_state(current),
        },
        ensure_ascii=False,
    )


def get_persisted_uploaded_config_files() -> list[str]:
    state = _load_persisted_go_state()
    return _resolve_selected_config_files([], state["uploaded_config_files"])


def _is_ticket_config_dict(content) -> bool:
    return (
        isinstance(content, dict)
        and content.get("project_id") is not None
        and content.get("screen_id") is not None
        and content.get("sku_id") is not None
    )


def _normalize_file_paths(files) -> list[str]:
    if not files:
        return []
    raw_items = [files] if isinstance(files, str) else list(files)
    normalized: list[str] = []
    for item in raw_items:
        path = item if isinstance(item, str) else getattr(item, "name", "")
        if isinstance(path, str) and path.strip():
            normalized.append(path.strip())
    return normalized


def _resolve_selected_config_files(saved_files, uploaded_files) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for path in (
        *_normalize_file_paths(saved_files),
        *_normalize_file_paths(uploaded_files),
    ):
        if not os.path.isfile(path):
            continue
        canonical = os.path.abspath(path)
        if canonical in seen:
            continue
        seen.add(canonical)
        resolved.append(canonical)
    return resolved


def _list_generated_config_choices(
    config_dir: str | None = None,
) -> list[tuple[str, str]]:
    target_dir = TEMP_PATH if config_dir is None else config_dir
    if not target_dir or not os.path.isdir(target_dir):
        return []

    records: list[tuple[float, str, str, str]] = []
    try:
        with os.scandir(target_dir) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".json"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat_result = entry.stat()
                    with open(entry.path, "r", encoding="utf-8") as handle:
                        content = json.load(handle)
                except (OSError, ValueError, TypeError) as exc:
                    logger.warning(
                        f"_list_generated_config_choices 读取已生成配置文件失败，已跳过 {entry.name}: {exc}"
                    )
                    continue
                if not _is_ticket_config_dict(content):
                    continue
                detail = str(content.get("detail") or "").strip()
                display_name = detail or os.path.splitext(entry.name)[0]
                mtime_text = datetime.datetime.fromtimestamp(
                    stat_result.st_mtime, tz=BEIJING_TZ
                ).strftime("%Y-%m-%d %H:%M:%S")
                records.append(
                    (
                        stat_result.st_mtime,
                        entry.name,
                        f"{display_name} ({mtime_text})",
                        os.path.abspath(entry.path),
                    )
                )
    except OSError as exc:
        logger.error(
            f"_list_generated_config_choices 扫描已生成配置目录失败 ({target_dir}): {exc}"
        )
        return []

    records.sort(key=lambda item: (-item[0], item[1]))
    label_counts: dict[str, int] = {}
    for _, _, label, _ in records:
        label_counts[label] = label_counts.get(label, 0) + 1

    choices: list[tuple[str, str]] = []
    for _, filename, label, abs_path in records:
        final_label = f"{label} [{filename}]" if label_counts[label] > 1 else label
        choices.append((final_label, abs_path))
    return choices


def _render_ticket_preview_for_path(
    filepath: str | None, *, error_prefix: str = "配置预览失败"
) -> str:
    if not filepath:
        return _render_ticket_preview({})
    try:
        with open(filepath, "r", encoding="utf-8") as file:
            content = json.load(file)
        return _render_ticket_preview(content)
    except Exception as e:
        return (
            f'<div class="btb-card-note">{error_prefix}：{html.escape(str(e))}</div>'
        )


@runtime_state_reader(GO_UPLOADED_FILES_STATE_KEY, kind="path_list")
def _get_session_upload_files() -> list[str]:
    return get_persisted_uploaded_config_files()


@runtime_state_reader(GO_SAVED_CONFIG_FILES_STATE_KEY, kind="path_list")
def _get_session_saved_config_files() -> list[str]:
    return _resolve_selected_config_files(
        _load_persisted_go_state()["saved_config_files"],
        [],
    )


def _persist_selected_config_files(
    *,
    saved_files=None,
    uploaded_files=None,
) -> None:
    with _GO_STATE_LOCK:
        current = _load_persisted_go_state()
        updates: dict = {}
        selection_changed = False
        if saved_files is not None:
            normalized_saved = _resolve_selected_config_files(saved_files, [])
            existing_saved = _resolve_selected_config_files(
                current["saved_config_files"], []
            )
            if normalized_saved != existing_saved:
                updates["saved_config_files"] = normalized_saved
                selection_changed = True
        if uploaded_files is not None:
            normalized_uploaded = _resolve_selected_config_files([], uploaded_files)
            existing_uploaded = _resolve_selected_config_files(
                [], current["uploaded_config_files"]
            )
            if normalized_uploaded != existing_uploaded:
                updates["uploaded_config_files"] = normalized_uploaded
                selection_changed = True
        if selection_changed:
            updates["tasks"] = []
            updates["expected_task_count"] = 0
            updates["run_completed"] = False
            merged_raw = dict(current)
            merged_raw.update(updates)
            merged = _normalize_persisted_go_state(merged_raw)
            if merged != current:
                ConfigDB.insert(GO_LAST_STATE_KEY, merged)


def _filter_valid_saved_selection(
    selected_files, choices: list[tuple[str, str]]
) -> list[str]:
    valid_paths = {path for _, path in choices}
    filtered: list[str] = []
    seen: set[str] = set()
    for path in _normalize_file_paths(selected_files):
        canonical = os.path.abspath(path)
        if canonical in valid_paths and canonical not in seen:
            seen.add(canonical)
            filtered.append(canonical)
    return filtered


def _build_session_ticket_preview() -> str:
    files = _resolve_selected_config_files(
        _get_session_saved_config_files(),
        _get_session_upload_files(),
    )
    if not files:
        return _render_ticket_preview({})
    return _render_ticket_preview_for_path(files[0], error_prefix="配置预览恢复失败")


def _auto_fill_time(saved_files, uploaded_files, start_delay_ms, use_local_time):
    files = _resolve_selected_config_files(saved_files, uploaded_files)
    if not files:
        gr.Warning("请先选择或上传至少一个抢票配置文件。")
        return ""

    sale_start_items: list[tuple[str, datetime.datetime]] = []
    for filepath in files:
        with open(filepath, "r", encoding="utf-8") as file:
            config = json.load(file)

        sale_start = _parse_sale_start(
            config.get("sale_start", config.get("saleStart"))
        )
        if sale_start is None:
            raise gr.Error("缺少有效的 sale_start，请重新生成该配置。")
        sale_start_items.append((os.path.basename(filepath), sale_start))

    latest_sale_start = max(sale_start for _, sale_start in sale_start_items)
    unique_sale_starts = sorted({sale_start for _, sale_start in sale_start_items})
    clock = create_time_service(use_local_time=use_local_time)
    delay_ms = DEFAULT_START_DELAY_MS if start_delay_ms is None else start_delay_ms
    seconds_until_sale = latest_sale_start.timestamp() - clock.now()
    if seconds_until_sale + delay_ms / 1000 <= 0:
        gr.Warning("计划开抢时间已过，不需要填写抢票时间。\n")
        _save_persisted_go_state(time_start="")
        return ""

    autofill_value = latest_sale_start.strftime("%Y-%m-%dT%H:%M:%S")
    _save_persisted_go_state(time_start=autofill_value)
    if len(unique_sale_starts) == 1:
        gr.Info("已自动填写抢票时间。\n")
        return autofill_value

    gr.Warning(
        "抢票的起始时间不一样，已自动填写为最晚的起售时间，确保所有票档届时都已开始抢票。\n"
    )
    return autofill_value


def _maybe_auto_fill_time(saved_files, uploaded_files, start_delay_ms, use_local_time):
    if not ConfigDB.get("autoFillTime"):
        return _KEEP_DATETIME_VALUE
    if not _resolve_selected_config_files(saved_files, uploaded_files):
        return _KEEP_DATETIME_VALUE
    return _auto_fill_time(
        saved_files, uploaded_files, start_delay_ms, use_local_time
    )


def go_start_tab():
    restore_persisted_go_tasks()
    initial_state = _load_persisted_go_state()
    initial_saved_choices = _list_generated_config_choices()
    initial_saved_values = _filter_valid_saved_selection(
        _get_session_saved_config_files(),
        initial_saved_choices,
    )
    with gr.Column(elem_classes="btb-page-section"):
        with gr.Column(elem_classes="btb-card btb-card-sky btb-layout-card"):
            with gr.Row(elem_classes="!items-stretch !gap-3"):
                with gr.Column(scale=5):
                    with gr.Row(elem_classes="!items-end !gap-2"):
                        saved_config_ui = gr.Dropdown(
                            label="直接选择已生成的配置（可多选，无需重新上传）",
                            choices=initial_saved_choices,
                            value=initial_saved_values,
                            multiselect=True,
                            interactive=True,
                            info="在「生成配置」页生成的配置文件会自动出现在这里，按最新生成排序。",
                            scale=5,
                        )
                        refresh_saved_configs_btn = gr.Button(
                            "刷新列表",
                            elem_classes="btb-soft-button",
                            scale=0,
                            min_width=100,
                        )
                    upload_ui = gr.Files(
                        label="或手动上传本地配置文件（每个配置都会启动一个抢票程序）",
                        file_count="multiple",
                        value=_get_session_upload_files,
                    )
                with gr.Column(scale=4):
                    ticket_ui = gr.HTML(
                        value=_build_session_ticket_preview,
                        visible=True,
                    )
            with gr.Column(elem_classes="btb-card btb-card-sky btb-layout-card"):
                gr.HTML(
                    """
                    <div class="btb-card-head">
                        <div>
                            <h4>选择抢票时间</h4>
                            <p>
                                这里的时间按<strong>北京时间（UTC+8）</strong>填写。
                            </p>
                        </div>
                    </div>
                    """,
                    label="选择抢票的时间",
                )
                with gr.Row(elem_classes="btb-inline-actions !items-center"):
                    gr.HTML(
                        """
                        <div class="btb-time-picker-card">
                            <label class="btb-time-picker-card__label" for="datetime">
                                抢票开始时间
                            </label>
                            <input
                                type="datetime-local"
                                id="datetime"
                                name="datetime"
                                step="1"
                                class="btb-native-datetime-input"
                            >
                        </div>
                        """,
                        scale=0,
                    )
                    auto_fill_time_btn = gr.Button(
                        "自动填写抢票时间",
                        elem_classes="btb-soft-button",
                        scale=0,
                        min_width=220,
                    )
                with gr.Row():
                    start_delay_ms_ui = gr.Number(
                        label="开抢延迟（毫秒）",
                        value=initial_state["start_delay_ms"],
                        minimum=0,
                        precision=0,
                        step=1,
                        info="填写抢票开始时间后生效。",
                    )
                    use_local_time_ui = gr.Checkbox(
                        label="使用本机时间",
                        value=initial_state["use_local_time"],
                        info="跳过 NTP 校时。",
                    )
                with gr.Row():
                    squat_mode_ui = gr.Checkbox(
                        label="蹲回流票模式（监控同档位全部场次）",
                        value=initial_state["squat_mode"],
                        info="预热后轮询全部匹配场次库存，有退票/回流票时零延迟切换场次立即下单。",
                    )
                    squat_tier_filter_ui = gr.Textbox(
                        label="蹲票档位过滤",
                        value=initial_state["squat_tier_filter"],
                        placeholder="留空自动匹配当前配置档位（如 S档）；支持逗号分隔多档；填 * 监控全部档位",
                        info="仅在开启蹲回流票模式时生效。",
                    )
                    squat_interval_ms_ui = gr.Number(
                        label="蹲票轮询间隔（毫秒）",
                        value=initial_state["squat_interval_ms"],
                        minimum=MIN_SQUAT_INTERVAL_MS,
                        precision=0,
                        step=100,
                        info=f"默认 {DEFAULT_SQUAT_INTERVAL_MS}ms（每秒查一次）。",
                    )
                    squat_source_ui = gr.Dropdown(
                        label="蹲票检测接口",
                        choices=[
                            ("stock_check（实时，推荐）", "stock_check"),
                            ("getv2（单请求）", "getv2"),
                        ],
                        value=initial_state["squat_source"],
                        info="仅在开启蹲回流票模式时生效。",
                    )

        with gr.Row(elem_classes="btb-inline-actions !justify-end"):
            interval_ui = gr.Number(
                label="抢票间隔",
                value=ConfigDB.get_as_int("requestInterval", DEFAULT_REQUEST_INTERVAL),
                minimum=1,
                info="默认抢票请求间隔（单位：毫秒）",
            )

    @runtime_state_writer(GO_UPLOADED_FILES_STATE_KEY, kind="path_list")
    def upload(filepath):
        paths = _resolve_selected_config_files([], filepath)
        _persist_selected_config_files(uploaded_files=paths)
        return gr.update(
            value=_render_ticket_preview_for_path(paths[0] if paths else None),
            visible=True,
        )

    @runtime_state_writer(GO_SAVED_CONFIG_FILES_STATE_KEY, kind="path_list")
    def on_saved_configs_change(saved_files, uploaded_files):
        saved_paths = _resolve_selected_config_files(saved_files, [])
        _persist_selected_config_files(saved_files=saved_paths)
        if saved_paths:
            preview_target = saved_paths[-1]
        else:
            uploaded_paths = _resolve_selected_config_files([], uploaded_files)
            preview_target = uploaded_paths[0] if uploaded_paths else None
        return gr.update(
            value=_render_ticket_preview_for_path(preview_target),
            visible=True,
        )

    def persist_request_interval(interval):
        parsed_interval = _coerce_int(
            interval,
            ConfigDB.get_as_int("requestInterval", DEFAULT_REQUEST_INTERVAL),
            minimum=1,
        )
        if parsed_interval != ConfigDB.get_as_int(
            "requestInterval", DEFAULT_REQUEST_INTERVAL
        ):
            ConfigDB.insert("requestInterval", parsed_interval)
        return None

    def persist_go_options(
        start_delay_ms,
        use_local_time,
        squat_mode,
        squat_tier_filter,
        squat_interval_ms,
        squat_source,
    ):
        _save_persisted_go_state(
            start_delay_ms=start_delay_ms,
            use_local_time=bool(use_local_time),
            squat_mode=bool(squat_mode),
            squat_tier_filter=str(squat_tier_filter or "").strip(),
            squat_interval_ms=squat_interval_ms,
            squat_source=squat_source,
        )
        return None

    def persist_time_start(time_start):
        _save_persisted_go_state(time_start=str(time_start or "").strip())
        return None

    def refresh_saved_configs(current_selected):
        choices = _list_generated_config_choices()
        preserved = _filter_valid_saved_selection(current_selected, choices)
        return gr.update(choices=choices, value=preserved)

    def file_select_handler(select_data: SelectData, files):
        file_label = files[select_data.index]
        return _render_ticket_preview_for_path(file_label)

    def split_proxies(https_proxy_list: list[str], task_num: int) -> list[list[str]]:
        assigned_proxies: list[list[str]] = [[] for _ in range(task_num)]
        for i, proxy in enumerate(https_proxy_list):
            assigned_proxies[i % task_num].append(proxy)
        return assigned_proxies

    def launch_task(
        filename: str,
        *,
        config: BuyConfig,
    ):
        with open(filename, "r", encoding="utf-8") as file:
            content = file.read()
        filename_only = os.path.basename(filename)
        logger.info(f"启动 {filename_only}")
        log_file_path = _build_task_log_path(filename_only)
        logger.info(f"任务 {filename_only} 的日志文件：{log_file_path}")
        proc = buy_new_terminal(
            config=config.with_overrides(tickets_info=content),
            log_file_path=log_file_path,
        )
        created_at = time.time()
        GlobalStatusInstance.register_task_log(
            title=filename_only,
            mode="终端",
            log_file=log_file_path,
            pid=proc.pid,
            created_at=created_at,
        )
        _append_persisted_go_task(
            title=filename_only,
            mode="终端",
            log_file=log_file_path,
            pid=proc.pid,
            created_at=created_at,
        )
        return proc

    def start_go(
        saved_files,
        uploaded_files,
        time_start,
        interval,
        start_delay_ms,
        use_local_time,
        squat_mode=False,
        squat_tier_filter="",
        squat_interval_ms=DEFAULT_SQUAT_INTERVAL_MS,
        squat_source="stock_check",
    ):
        files = _resolve_selected_config_files(saved_files, uploaded_files)
        if not files:
            gr.Warning("未选择或上传抢票配置。")
            return gr.update(visible=False), gr.skip(), gr.skip()

        try:
            interval = int(interval)
        except (TypeError, ValueError):
            interval = DEFAULT_REQUEST_INTERVAL
        interval = max(1, interval)
        ConfigDB.insert("requestInterval", interval)

        try:
            parsed_squat_interval_ms = int(squat_interval_ms)
        except (TypeError, ValueError):
            parsed_squat_interval_ms = DEFAULT_SQUAT_INTERVAL_MS

        https_proxys = ConfigDB.get("https_proxy") or ""
        include_direct_proxy = ConfigDB.get_as_bool("proxyIncludeDirect", True)
        https_proxy_list = _build_task_proxy_list(
            https_proxys,
            include_direct=include_direct_proxy,
        )
        if not https_proxy_list:
            gr.Warning("已关闭直连，请至少配置一个代理。")
            return gr.update(visible=False), gr.skip(), gr.skip()
        assigned_proxies: list[list[str]] = []
        assigned_proxies_next_idx = 0
        # 从配置文件加载
        buy_config = BuyConfig.from_config_db(
            time_start=time_start,
            interval=interval,
            start_delay_ms=start_delay_ms,
            use_local_time=use_local_time,
            squat_mode=bool(squat_mode),
            squat_tier_filter=str(squat_tier_filter or "").strip(),
            squat_interval_ms=parsed_squat_interval_ms,
            squat_source=squat_source,
        )
        _save_persisted_go_state(
            saved_config_files=_resolve_selected_config_files(saved_files, []),
            uploaded_config_files=_resolve_selected_config_files([], uploaded_files),
            time_start=str(time_start or "").strip(),
            start_delay_ms=start_delay_ms,
            use_local_time=bool(use_local_time),
            squat_mode=bool(squat_mode),
            squat_tier_filter=str(squat_tier_filter or "").strip(),
            squat_interval_ms=parsed_squat_interval_ms,
            squat_source=squat_source,
            expected_task_count=len(files),
            run_completed=False,
            tasks=[],
        )
        started = gr.update(visible=True), gr.skip(), gr.skip()
        proxy_assignment_strategy = str(
            ConfigDB.get("proxyAssignmentStrategy") or "balanced"
        ).lower()
        if proxy_assignment_strategy not in {"balanced", "queue", "local_fanout"}:
            proxy_assignment_strategy = "balanced"
        queue_concurrency_limit = ConfigDB.get_as_int("queueConcurrencyLimit", 0)
        log_retention_days = buy_config.log_retention_days
        auto_cleanup_logs = ConfigDB.get("autoCleanupLogs")
        if auto_cleanup_logs is None:
            auto_cleanup_logs = True
        if auto_cleanup_logs:
            from util.Storage.CleanupUtil import cleanup_runtime_artifacts

            cleanup_runtime_artifacts(
                logs_dir=LOG_DIR,
                runs_dir=os.path.join(os.path.dirname(LOG_DIR), "btb_runs"),
                retention_days=log_retention_days,
                max_log_files=ConfigDB.get_as_int("maxLogFiles", DEFAULT_MAX_LOG_FILES),
                max_run_dirs=ConfigDB.get_as_int("maxRunDirs", DEFAULT_MAX_RUN_DIRS),
            )
        if proxy_assignment_strategy == "queue":
            worker_count = len(https_proxy_list)
            if queue_concurrency_limit > 0:
                worker_count = min(worker_count, queue_concurrency_limit)
            worker_count = max(1, min(worker_count, len(files)))
            pending_files = list(files)
            pending_lock = threading.Lock()

            def queue_worker(proxy_slot: str):
                while True:
                    with pending_lock:
                        if not pending_files:
                            return
                        current_file = pending_files.pop(0)
                    try:
                        proc = launch_task(
                            current_file,
                            config=buy_config.with_overrides(
                                https_proxys=proxy_slot,
                            ),
                        )
                        proc.wait()
                    except Exception as exc:
                        logger.exception(exc)

            for worker_idx in range(worker_count):
                threading.Thread(
                    target=queue_worker,
                    args=(https_proxy_list[worker_idx % len(https_proxy_list)],),
                    name=f"btb-queue-worker-{worker_idx + 1}",
                    daemon=True,
                ).start()
            gr.Info("抢票任务已按队列模式启动。")
            return started

        if proxy_assignment_strategy == "local_fanout":
            fanout_proxy_pool = ",".join(https_proxy_list)
            for filename in files:
                launch_task(
                    filename,
                    config=buy_config.with_overrides(
                        https_proxys=fanout_proxy_pool,
                        create_request_proxy_strategy="local_fanout",
                    ),
                )
            gr.Info("抢票任务已按代理池并发策略启动。")
            return started

        for idx, filename in enumerate(files):
            if assigned_proxies == []:
                left_task_num = len(files) - idx
                assigned_proxies = split_proxies(https_proxy_list, left_task_num)
            launch_task(
                filename,
                config=buy_config.with_overrides(
                    https_proxys=",".join(assigned_proxies[assigned_proxies_next_idx]),
                ),
            )
            assigned_proxies_next_idx += 1
        gr.Info("抢票任务已启动，下面可以直接查看日志链接或停止任务。")
        return started

    @runtime_state_writer(GO_UPLOADED_FILES_STATE_KEY, kind="path_list")
    def sync_uploaded_files(files):
        _persist_selected_config_files(uploaded_files=files)
        return None

    @runtime_state_writer(
        GO_UPLOADED_FILES_STATE_KEY,
        kind="path_list",
        value_getter=lambda args, kwargs, result: [],
    )
    def clear_uploaded_files(_files, saved_files):
        _persist_selected_config_files(uploaded_files=[])
        saved_paths = _resolve_selected_config_files(saved_files, [])
        preview_target = saved_paths[-1] if saved_paths else None
        return gr.update(
            value=_render_ticket_preview_for_path(preview_target),
            visible=True,
        )

    saved_config_ui.change(
        fn=on_saved_configs_change,
        inputs=[saved_config_ui, upload_ui],
        outputs=ticket_ui,
    )
    interval_ui.input(
        fn=persist_request_interval,
        inputs=[interval_ui],
        outputs=None,
        show_progress="hidden",
        queue=False,
    )
    go_option_inputs = [
        start_delay_ms_ui,
        use_local_time_ui,
        squat_mode_ui,
        squat_tier_filter_ui,
        squat_interval_ms_ui,
        squat_source_ui,
    ]
    for option_component in go_option_inputs:
        option_component.input(
            fn=persist_go_options,
            inputs=go_option_inputs,
            outputs=None,
            show_progress="hidden",
            queue=False,
        )
    refresh_saved_configs_btn.click(
        fn=refresh_saved_configs,
        inputs=[saved_config_ui],
        outputs=[saved_config_ui],
        show_progress="hidden",
    )
    upload_ui.upload(fn=upload, inputs=upload_ui, outputs=ticket_ui)
    upload_ui.change(fn=sync_uploaded_files, inputs=upload_ui, outputs=None)

    upload_ui.clear(
        fn=clear_uploaded_files,
        inputs=[upload_ui, saved_config_ui],
        outputs=ticket_ui,
    )
    upload_ui.select(file_select_handler, upload_ui, ticket_ui)

    with gr.Row(elem_classes="btb-inline-actions !justify-end"):
        stop_all_btn = gr.Button(
            "一键终止",
            variant="stop",
            elem_classes="btb-soft-button btb-stop-all-button",
            scale=0,
            min_width=120,
        )
        go_btn = gr.Button(
            "开始抢票",
            elem_id="btb-go-start-btn",
            elem_classes="btb-strong-button",
            scale=0,
            min_width=140,
        )
    with gr.Column(
        visible=bool(visible_task_entries()),
        elem_classes="btb-card btb-card-sky btb-layout-card",
    ) as task_panel:
        task_refresh_token = render_task_manager_panel(task_panel)

    _time_tmp = gr.Textbox(
        value=initial_state["time_start"],
        visible=True,
        elem_id="btb-go-time-sync",
        elem_classes="btb-hidden-sync",
        container=False,
    )
    _time_tmp.input(
        fn=persist_time_start,
        inputs=[_time_tmp],
        outputs=None,
        show_progress="hidden",
        queue=False,
    )
    _auto_fill_time_tmp = gr.Textbox(visible=False)
    _go_restore_payload = gr.Textbox(
        value=_build_go_restore_payload(initial_state),
        visible=False,
    )
    auto_fill_time_btn.click(
        fn=_auto_fill_time,
        inputs=[saved_config_ui, upload_ui, start_delay_ms_ui, use_local_time_ui],
        outputs=_auto_fill_time_tmp,
    ).then(
        fn=None,
        inputs=_auto_fill_time_tmp,
        outputs=_time_tmp,
        js=_SYNC_DATETIME_JS,
    )
    saved_config_ui.input(
        fn=_maybe_auto_fill_time,
        inputs=[saved_config_ui, upload_ui, start_delay_ms_ui, use_local_time_ui],
        outputs=_auto_fill_time_tmp,
    ).then(
        fn=None,
        inputs=_auto_fill_time_tmp,
        outputs=_time_tmp,
        js=_SYNC_DATETIME_JS,
    )
    upload_ui.upload(
        fn=_maybe_auto_fill_time,
        inputs=[saved_config_ui, upload_ui, start_delay_ms_ui, use_local_time_ui],
        outputs=_auto_fill_time_tmp,
    ).then(
        fn=None,
        inputs=_auto_fill_time_tmp,
        outputs=_time_tmp,
        js=_SYNC_DATETIME_JS,
    )
    go_btn.click(
        fn=start_go,
        inputs=[
            saved_config_ui,
            upload_ui,
            _time_tmp,
            interval_ui,
            start_delay_ms_ui,
            use_local_time_ui,
            squat_mode_ui,
            squat_tier_filter_ui,
            squat_interval_ms_ui,
            squat_source_ui,
        ],
        outputs=[task_panel, start_delay_ms_ui, use_local_time_ui],
        js="""
        (savedFiles, uploadedFiles, timeStart, interval, startDelayMs, useLocalTime, squatMode, squatTierFilter, squatIntervalMs, squatSource) => [
            savedFiles,
            uploadedFiles,
            document.getElementById("datetime")?.value ?? timeStart,
            interval,
            startDelayMs,
            useLocalTime,
            squatMode,
            squatTierFilter,
            squatIntervalMs,
            squatSource,
        ]
        """,
    ).then(
        fn=refresh_task_panel,
        inputs=None,
        outputs=[task_refresh_token, task_panel],
    )
    stop_all_btn.click(
        fn=stop_all_running_tasks,
        inputs=None,
        outputs=[task_refresh_token, task_panel],
    )

    def load_go_start_configs():
        state = _load_persisted_go_state()
        choices = _list_generated_config_choices()
        preserved_saved = _filter_valid_saved_selection(
            _get_session_saved_config_files(),
            choices,
        )
        preserved_uploaded = _resolve_selected_config_files(
            [],
            _get_session_upload_files(),
        )
        preview_files = _resolve_selected_config_files(
            preserved_saved,
            preserved_uploaded,
        )
        preview_html = (
            _render_ticket_preview_for_path(
                preview_files[0], error_prefix="配置预览恢复失败"
            )
            if preview_files
            else _render_ticket_preview({})
        )
        return (
            gr.update(
                value=ConfigDB.get_as_int("requestInterval", DEFAULT_REQUEST_INTERVAL)
            ),
            gr.update(choices=choices, value=preserved_saved),
            gr.update(value=preserved_uploaded or None),
            gr.update(value=preview_html, visible=True),
            gr.update(value=state["start_delay_ms"]),
            gr.update(value=state["use_local_time"]),
            gr.update(value=state["squat_mode"]),
            gr.update(value=state["squat_tier_filter"]),
            gr.update(value=state["squat_interval_ms"]),
            gr.update(value=state["squat_source"]),
            _build_go_restore_payload(state),
        )

    return (
        task_refresh_token,
        task_panel,
        load_go_start_configs,
        [
            interval_ui,
            saved_config_ui,
            upload_ui,
            ticket_ui,
            start_delay_ms_ui,
            use_local_time_ui,
            squat_mode_ui,
            squat_tier_filter_ui,
            squat_interval_ms_ui,
            squat_source_ui,
            _go_restore_payload,
        ],
        refresh_saved_configs,
        saved_config_ui,
        _go_restore_payload,
        _time_tmp,
    )
