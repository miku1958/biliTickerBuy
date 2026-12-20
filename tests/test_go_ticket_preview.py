import json
import os
from types import SimpleNamespace

import gradio as gr

import tab.go as go_tab
from tab.go import (
    _KEEP_DATETIME_VALUE,
    _filter_valid_saved_selection,
    _list_generated_config_choices,
    _maybe_auto_fill_time,
    _render_ticket_preview,
    _resolve_selected_config_files,
)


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
    monkeypatch.setattr(go_tab, "TEMP_PATH", str(tmp_path))
    monkeypatch.setattr(go_tab, "_get_session_saved_config_files", lambda: [])
    monkeypatch.setattr(go_tab, "_get_session_upload_files", lambda: [])

    with gr.Blocks():
        (
            _token,
            _panel,
            load_go_start_configs,
            load_outputs,
            refresh_saved_configs,
            saved_config_ui,
        ) = go_tab.go_start_tab()

    assert len(load_outputs) == 2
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

    interval_update, saved_update = load_go_start_configs()
    assert "value" in interval_update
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


