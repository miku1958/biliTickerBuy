import json
import os
import subprocess
import sys
from types import SimpleNamespace

import gradio as gr

import tab.go as go_tab
import tab.log as log_tab_module
import tab.update as update_tab_module
import util
from tab.go import (
    _KEEP_DATETIME_VALUE,
    _build_go_restore_payload,
    _filter_valid_saved_selection,
    _list_generated_config_choices,
    _load_persisted_go_state,
    _maybe_auto_fill_time,
    _render_ticket_preview,
    _resolve_selected_config_files,
    _save_persisted_go_state,
    has_unfinished_go_state,
    prune_persisted_go_tasks,
    restore_persisted_go_tasks,
)
from tab.log import (
    TASK_COMPLETED_MARKER,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_EXITED,
    TASK_STATUS_STOPPED,
    TASK_STOPPED_MARKER,
)
from util import GlobalStatus
from util.Constant import GO_LAST_STATE_KEY


class _FakeConfigDB:
    def __init__(self, initial=None):
        self.data = dict(initial or {})

    def get(self, key):
        return self.data.get(key)

    def insert(self, key, value):
        self.data[key] = value

    def get_as_int(self, key, default):
        value = self.data.get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def get_as_bool(self, key, default=False):
        value = self.data.get(key)
        if value is None:
            return default
        return bool(value)


def _write_ticket_config(path, *, detail="测试票档", project_id=1008061, screen_id=1, sku_id=2):
    payload = {
        "username": "tester",
        "detail": detail,
        "count": 1,
        "project_id": project_id,
        "screen_id": screen_id,
        "sku_id": sku_id,
        "pay_money": 128000,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_ticket_preview_appends_buyer_document_type():
    html = _render_ticket_preview(
        {
            "detail": "测试票档",
            "buyer_info": [
                {"name": "张三", "id_type": 0},
                {"name": "李四", "id_type": 1},
            ],
        }
    )

    assert "实名：张三（身份证）、李四（护照）" in html


def test_list_generated_config_choices_filters_sorts_and_disambiguates(tmp_path):
    older = _write_ticket_config(tmp_path / "older.json", detail="活动A-S档")
    newer = _write_ticket_config(tmp_path / "newer.json", detail="活动B-S档")
    dup1 = _write_ticket_config(tmp_path / "dup1.json", detail="同名配置")
    dup2 = _write_ticket_config(tmp_path / "dup2.json", detail="同名配置")
    (tmp_path / "invalid.json").write_text("{broken", encoding="utf-8")
    (tmp_path / "not_ticket.json").write_text(json.dumps({"hello": "world"}), encoding="utf-8")
    (tmp_path / "note.txt").write_text("ignore", encoding="utf-8")
    nested_dir = tmp_path / "gradio_cache_subdir"
    nested_dir.mkdir()
    _write_ticket_config(nested_dir / "nested.json", detail="子目录应忽略")

    os.utime(older, (1700000100, 1700000100))
    os.utime(dup1, (1700000200, 1700000200))
    os.utime(dup2, (1700000200, 1700000200))
    os.utime(newer, (1700000300, 1700000300))

    choices = _list_generated_config_choices(str(tmp_path))
    paths = [path for _, path in choices]
    labels = [label for label, _ in choices]

    assert paths == [
        os.path.abspath(newer),
        os.path.abspath(dup1),
        os.path.abspath(dup2),
        os.path.abspath(older),
    ]
    assert labels[0].startswith("活动B-S档 (")
    assert labels[1].endswith("[dup1.json]")
    assert labels[2].endswith("[dup2.json]")
    assert labels[3].startswith("活动A-S档 (")


def test_resolve_selected_config_files_merges_and_deduplicates(tmp_path):
    first = _write_ticket_config(tmp_path / "first.json", detail="配置1")
    second = _write_ticket_config(tmp_path / "second.json", detail="配置2")
    missing = tmp_path / "missing.json"

    resolved = _resolve_selected_config_files(
        [str(first), str(missing), str(tmp_path)],
        [SimpleNamespace(name=str(first)), str(second)],
    )

    assert resolved == [os.path.abspath(first), os.path.abspath(second)]


def test_filter_valid_saved_selection_drops_deleted_entries(tmp_path):
    kept = _write_ticket_config(tmp_path / "kept.json", detail="保留")
    choices = _list_generated_config_choices(str(tmp_path))

    assert _filter_valid_saved_selection(
        [str(kept), str(tmp_path / "deleted.json"), str(kept)],
        choices,
    ) == [os.path.abspath(kept)]


def test_go_start_tab_initializes_and_refreshes_saved_configs(tmp_path, monkeypatch):
    first = _write_ticket_config(tmp_path / "first.json", detail="首场S档")
    os.utime(first, (1700000100, 1700000100))
    fake_db = _FakeConfigDB({"requestInterval": 750})
    fake_status = GlobalStatus()
    monkeypatch.setattr(go_tab, "TEMP_PATH", str(tmp_path))
    monkeypatch.setattr(go_tab, "ConfigDB", fake_db)
    monkeypatch.setattr(go_tab, "GlobalStatusInstance", fake_status)
    monkeypatch.setattr(util, "GlobalStatusInstance", fake_status)
    monkeypatch.setattr(log_tab_module, "GlobalStatusInstance", fake_status)

    with gr.Blocks():
        (
            _token,
            _panel,
            load_go_start_configs,
            load_outputs,
            refresh_saved_configs,
            saved_config_ui,
            _restore_payload_ui,
            _time_tmp,
        ) = go_tab.go_start_tab()

    assert len(load_outputs) == 11
    assert [path for _, path in saved_config_ui.choices] == [os.path.abspath(first)]
    assert saved_config_ui.choices[0][0].startswith("首场S档 (")

    second = _write_ticket_config(tmp_path / "second.json", detail="新增S档")
    os.utime(second, (1700000500, 1700000500))

    refreshed = refresh_saved_configs([str(first), str(tmp_path / "gone.json")])
    assert [path for _, path in refreshed["choices"]] == [
        os.path.abspath(second),
        os.path.abspath(first),
    ]
    assert refreshed["value"] == [os.path.abspath(first)]

    updates = load_go_start_configs()
    assert len(updates) == len(load_outputs)
    interval_update, saved_update = updates[0], updates[1]
    assert interval_update["value"] == 750
    assert [path for _, path in saved_update["choices"]] == [
        os.path.abspath(second),
        os.path.abspath(first),
    ]


def test_maybe_auto_fill_time_preserves_datetime_when_disabled_or_empty(
    tmp_path, monkeypatch
):
    cfg = _write_ticket_config(tmp_path / "future.json", detail="未来场次")
    monkeypatch.setattr(go_tab.ConfigDB, "get", lambda key: False if key == "autoFillTime" else None)

    assert _maybe_auto_fill_time([str(cfg)], [], 30, True) == _KEEP_DATETIME_VALUE

    monkeypatch.setattr(go_tab.ConfigDB, "get", lambda key: True if key == "autoFillTime" else None)
    assert _maybe_auto_fill_time([], [], 30, True) == _KEEP_DATETIME_VALUE


def test_persisted_go_state_restores_across_restart_and_detects_unfinished(
    tmp_path, monkeypatch
):
    cfg = _write_ticket_config(tmp_path / "event_s.json", detail="1008061-S档")
    log_unfinished = tmp_path / "task_running.log"
    log_unfinished.write_text("正在蹲守回流票...\n", encoding="utf-8")
    log_completed = tmp_path / "task_done.log"
    log_completed.write_text(f"下单成功\n{TASK_COMPLETED_MARKER}\n", encoding="utf-8")
    log_stopped = tmp_path / "task_stopped.log"
    log_stopped.write_text(f"用户手动终止\n{TASK_STOPPED_MARKER}\n", encoding="utf-8")

    fake_db = _FakeConfigDB({"requestInterval": 600})
    fake_status = GlobalStatus()
    monkeypatch.setattr(go_tab, "TEMP_PATH", str(tmp_path))
    monkeypatch.setattr(go_tab, "ConfigDB", fake_db)
    monkeypatch.setattr(go_tab, "GlobalStatusInstance", fake_status)
    monkeypatch.setattr(util, "GlobalStatusInstance", fake_status)
    monkeypatch.setattr(log_tab_module, "GlobalStatusInstance", fake_status)

    assert has_unfinished_go_state() is False

    _save_persisted_go_state(
        saved_config_files=[str(cfg)],
        time_start="2027-01-01T12:00:00",
        start_delay_ms=15,
        use_local_time=True,
        squat_mode=True,
        squat_tier_filter="S档",
        squat_interval_ms=800,
        squat_source="getv2",
        tasks=[],
    )
    assert GO_LAST_STATE_KEY in fake_db.data
    assert has_unfinished_go_state() is True

    _save_persisted_go_state(
        tasks=[
            {
                "title": "event_s.json",
                "mode": "终端",
                "log_file": str(log_unfinished),
                "pid": 999999,
                "created_at": 1700000100.0,
            }
        ]
    )
    assert has_unfinished_go_state() is True

    _save_persisted_go_state(
        tasks=[
            {
                "title": "event_s.json",
                "mode": "终端",
                "log_file": str(log_stopped),
                "pid": 999998,
                "created_at": 1700000101.0,
            }
        ]
    )
    assert has_unfinished_go_state() is True

    _save_persisted_go_state(
        tasks=[
            {
                "title": "done.json",
                "mode": "终端",
                "log_file": str(log_completed),
                "pid": 999997,
                "created_at": 1700000102.0,
            },
            {
                "title": "unfinished.json",
                "mode": "终端",
                "log_file": str(log_unfinished),
                "pid": 999996,
                "created_at": 1700000103.0,
            },
        ]
    )
    assert has_unfinished_go_state() is True
    payload = json.loads(_build_go_restore_payload())
    assert payload == {
        "time_start": "2027-01-01T12:00:00",
        "scroll_to_go_btn": True,
    }

    assert restore_persisted_go_tasks() == 2
    assert restore_persisted_go_tasks() == 0
    assert len(fake_status.get_task_logs()) == 2

    with gr.Blocks():
        (
            _token,
            _panel,
            load_go_start_configs,
            _load_outputs,
            _refresh_saved_configs,
            saved_config_ui,
            restore_payload_ui,
            time_tmp,
        ) = go_tab.go_start_tab()

    assert saved_config_ui.value == [os.path.abspath(cfg)]
    assert time_tmp.value == "2027-01-01T12:00:00"
    assert json.loads(restore_payload_ui.value)["scroll_to_go_btn"] is True

    updates = load_go_start_configs()
    assert updates[0]["value"] == 600
    assert updates[1]["value"] == [os.path.abspath(cfg)]
    assert updates[4]["value"] == 15
    assert updates[5]["value"] is True
    assert updates[6]["value"] is True
    assert updates[7]["value"] == "S档"
    assert updates[8]["value"] == 800
    assert updates[9]["value"] == "getv2"

    _save_persisted_go_state(
        expected_task_count=1,
        run_completed=False,
        tasks=[
            {
                "title": "done.json",
                "mode": "终端",
                "log_file": str(log_completed),
                "pid": 999997,
                "owner_pid": 1,
                "created_at": 1700000102.0,
            }
        ],
    )
    assert has_unfinished_go_state() is False
    assert json.loads(_build_go_restore_payload())["scroll_to_go_btn"] is False

    # Deleting completed task logs later must not flip a finished run back to unfinished.
    os.remove(log_completed)
    prune_persisted_go_tasks([str(log_completed)])
    assert has_unfinished_go_state() is False


def test_cross_restart_task_restore_drops_stale_pid_and_removes_single_card(
    tmp_path, monkeypatch
):
    cfg = _write_ticket_config(tmp_path / "event_s.json", detail="1008061-S档")
    log_exited = tmp_path / "exited.log"
    log_exited.write_text("异常中断\n", encoding="utf-8")
    log_stopped = tmp_path / "stopped.log"
    log_stopped.write_text(f"已停止\n{TASK_STOPPED_MARKER}\n", encoding="utf-8")
    log_done = tmp_path / "done.log"
    log_done.write_text(f"成功\n{TASK_COMPLETED_MARKER}\n", encoding="utf-8")

    fake_db = _FakeConfigDB()
    fake_status = GlobalStatus()
    monkeypatch.setattr(go_tab, "ConfigDB", fake_db)
    monkeypatch.setattr(go_tab, "GlobalStatusInstance", fake_status)
    monkeypatch.setattr(util, "GlobalStatusInstance", fake_status)
    monkeypatch.setattr(log_tab_module, "GlobalStatusInstance", fake_status)

    # Simulate PID recycling: saved child pid matches the currently alive pytest PID,
    # but owner_pid belongs to a previous UI process.
    stale_owner_pid = os.getpid() + 100000
    _save_persisted_go_state(
        saved_config_files=[str(cfg)],
        expected_task_count=3,
        tasks=[
            {
                "title": "done.json",
                "mode": "终端",
                "log_file": str(log_done),
                "pid": os.getpid(),
                "owner_pid": stale_owner_pid,
                "created_at": 1700000103.0,
            },
            {
                "title": "stopped.json",
                "mode": "终端",
                "log_file": str(log_stopped),
                "pid": os.getpid(),
                "owner_pid": stale_owner_pid,
                "created_at": 1700000102.0,
            },
            {
                "title": "exited.json",
                "mode": "终端",
                "log_file": str(log_exited),
                "pid": os.getpid(),
                "owner_pid": stale_owner_pid,
                "created_at": 1700000101.0,
            },
        ],
    )

    assert restore_persisted_go_tasks() == 3
    entries = {entry.title: entry for entry in fake_status.get_task_logs()}
    assert entries["done.json"].pid is None
    assert entries["done.json"].status == TASK_STATUS_COMPLETED
    assert entries["stopped.json"].pid is None
    assert entries["stopped.json"].status == TASK_STATUS_STOPPED
    assert entries["exited.json"].pid is None
    assert entries["exited.json"].status == TASK_STATUS_EXITED

    # Removing one pid=None task card must only delete that card and persist removal.
    log_tab_module.remove_task(None, log_file=str(log_stopped))
    assert {entry.title for entry in fake_status.get_task_logs()} == {
        "done.json",
        "exited.json",
    }
    assert restore_persisted_go_tasks() == 0
    assert {entry.title for entry in fake_status.get_task_logs()} == {
        "done.json",
        "exited.json",
    }


def test_queue_mode_partial_completion_remains_unfinished(tmp_path, monkeypatch):
    cfg1 = _write_ticket_config(tmp_path / "c1.json", detail="账号1")
    cfg2 = _write_ticket_config(tmp_path / "c2.json", detail="账号2")
    log_done = tmp_path / "c1.log"
    log_done.write_text(f"成功\n{TASK_COMPLETED_MARKER}\n", encoding="utf-8")

    fake_db = _FakeConfigDB()
    monkeypatch.setattr(go_tab, "ConfigDB", fake_db)
    _save_persisted_go_state(
        saved_config_files=[str(cfg1), str(cfg2)],
        expected_task_count=2,
        run_completed=False,
        tasks=[
            {
                "title": "c1.json",
                "mode": "终端",
                "log_file": str(log_done),
                "pid": 12345,
                "owner_pid": 1,
                "created_at": 1700000100.0,
            }
        ],
    )
    assert has_unfinished_go_state() is True


def test_persisted_go_state_ignores_missing_configs_for_unfinished(tmp_path, monkeypatch):
    fake_db = _FakeConfigDB()
    monkeypatch.setattr(go_tab, "ConfigDB", fake_db)
    _save_persisted_go_state(
        saved_config_files=[str(tmp_path / "deleted.json")],
        squat_mode=True,
    )
    assert _load_persisted_go_state()["squat_mode"] is True
    assert has_unfinished_go_state() is False


def test_update_tab_defers_check_until_tab_select():
    with gr.Blocks() as demo:
        before_count = len(demo.fns)
        load_fn, outputs = update_tab_module.update_tab(demo)
        after_count = len(demo.fns)

    assert load_fn is update_tab_module.load_update_check
    assert len(outputs) == 3
    # Only the manual button click (+ .then) handlers should be registered, not demo.load.
    assert after_count - before_count == 2


def test_main_module_lazy_imports_gradio():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    clean_env = dict(os.environ)
    clean_env.pop("GRADIO_ANALYTICS_ENABLED", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, main; print('gradio' in sys.modules, main.os.environ.get('GRADIO_ANALYTICS_ENABLED'))",
        ],
        cwd=repo_root,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "False False"



