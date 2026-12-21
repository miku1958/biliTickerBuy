import html
import json
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any
from typing import Dict
from typing import List
from urllib.parse import parse_qs
from urllib.parse import urlparse

import gradio as gr
import qrcode
import requests
import util
from loguru import logger

from interface.common import _format_sale_status
from interface.project import fetch_project_payload, _merge_link_goods
from util import ConfigDB
from util import GLOBAL_COOKIE_PATH
from util import TEMP_PATH
from util import set_main_request
from util.request.BiliRequest import BiliRequest
from util.request.CookieManager import parse_cookie_list

buyer_value: List[Dict[str, Any]] = []
addr_value: List[Dict[str, Any]] = []
ticket_value: List[Dict[str, Any]] = []
project_name: str = ""
ticket_str_list: List[str] = []
sales_dates: list[str] = []
current_selected_date: str | None = None
project_id = 0
is_hot_project = False
project_has_eticket = False
ticket_context_account_uid: str | None = None
ticket_context_invalidated = False

SETTINGS_PROJECT_HISTORY_KEY = "settings.project_history"
MAX_SETTINGS_PROJECT_HISTORY = 30


def _format_account_choice(uid: str, name: str, level: int) -> str:
    return f"{uid} - {name} (Lv{level})"


def _find_uid_from_choice(choice: str) -> str:
    if not choice:
        return ""
    return choice.split(" - ")[0] if " - " in choice else choice


def _resolve_default_account_choice(
    choices: list[str], active_uid: str | None = None
) -> str | None:
    if not choices:
        return None

    if active_uid is not None:
        active_uid = str(active_uid)
        for choice in choices:
            if _find_uid_from_choice(choice) == active_uid:
                return choice

    return choices[0]


def _read_positive_int(value) -> int | None:
    if value is None:
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _iter_project_dates(start_ts: int, end_ts: int):
    start_day = datetime.fromtimestamp(start_ts).date()
    end_day = datetime.fromtimestamp(end_ts).date()
    cursor = start_day
    while cursor <= end_day:
        yield cursor.strftime("%Y-%m-%d")
        cursor += timedelta(days=1)


def _fetch_screens_by_date(
    request: BiliRequest, project_id: int, date_str: str
) -> list[dict]:
    response = request.get(
        url=f"https://show.bilibili.com/api/ticket/project/infoByDate?id={project_id}&date={date_str}",
    )
    payload = response.json()
    errno = payload.get("errno", payload.get("code"))
    if errno != 0:
        raise RuntimeError(payload.get("msg", payload.get("message", "unknown error")))

    data = payload.get("data") if isinstance(payload, dict) else None
    screens = data.get("screen_list") if isinstance(data, dict) else None
    return screens if isinstance(screens, list) else []


def _normalize_date_string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        timestamp = int(value)
        if timestamp > 10**12:
            timestamp //= 1000
        try:
            return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None

    text = str(value).strip()
    if not text:
        return None

    match = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", text)
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _screen_matches_date(screen: dict[str, Any], date_str: str) -> bool:
    candidates = [
        screen.get("start_time"),
        screen.get("start_time_str"),
        screen.get("name"),
    ]
    for ticket in screen.get("ticket_list", []):
        if isinstance(ticket, dict):
            candidates.append(ticket.get("screen_name"))

    return any(
        _normalize_date_string(candidate) == date_str for candidate in candidates
    )


def _fetch_screens_by_date_with_fallback(
    request: BiliRequest, project_id: int, date_str: str
) -> list[dict]:
    screens = _fetch_screens_by_date(request, project_id, date_str)
    if screens:
        return screens

    project_payload = fetch_project_payload(request=request, project_id=project_id)
    fallback_screens: list[dict] = []
    for screen in project_payload.get("screen_list", []):
        if not isinstance(screen, dict):
            continue
        if not _screen_matches_date(screen, date_str):
            continue
        screen["project_id"] = screen.get("project_id", project_id)
        fallback_screens.append(screen)
    return fallback_screens


def _merge_screens(base_screens: list[dict], extra_screens: list[dict]) -> list[dict]:
    merged: list[dict] = []
    seen_screen_ids: set[int] = set()

    for screen in [*base_screens, *extra_screens]:
        if not isinstance(screen, dict):
            continue
        sid = _read_positive_int(screen.get("id"))
        if sid is None or sid in seen_screen_ids:
            continue
        seen_screen_ids.add(sid)
        merged.append(screen)

    return merged


def _fetch_date_screens_with_link_goods(request, project_id, date_str):
    if date_str == "全部日期":
        payload = fetch_project_payload(request=request, project_id=project_id)
        screens = payload.get("screen_list", [])
        for day in _iter_project_dates(payload["start_time"], payload["end_time"]):
            try:
                screens = _merge_screens(
                    screens,
                    _fetch_screens_by_date_with_fallback(request, project_id, day),
                )
            except Exception as exc:
                logger.warning(f"获取 {day} 普通票失败，保留其余票档: {exc}")
    else:
        screens = _fetch_screens_by_date_with_fallback(request, project_id, date_str)
    screens = _merge_link_goods(
        request=request,
        screen_list=screens,
        project_id=project_id,
    )
    return [
        screen
        for screen in screens
        if date_str == "全部日期"
        or not screen.get("link_id")
        or _screen_matches_date(screen, date_str)
    ]


def filename_filter(filename):
    return re.sub(r'[/:*?"<>|]', "", filename)


def _format_price(price: int | float) -> str:
    return f"￥{price / 100:.2f}".rstrip("0").rstrip(".")


def _render_ticket_info_html(
    title: str,
    lines: list[tuple[str, str]],
    badge: str | None = None,
    hint: str | None = None,
) -> str:
    items_html = "".join(
        (
            '<div class="btb-mini-card">'
            f"<strong>{html.escape(label)}</strong>"
            f"<span>{html.escape(value)}</span>"
            "</div>"
        )
        for label, value in lines
    )
    return f"""
    <div class="btb-ticket-panel">
        <div class="btb-mini-grid">{items_html}</div>
    </div>
    """


def _empty_ticket_info_updates():
    return [
        gr.update(choices=[], value=None),
        gr.update(choices=[], value=[]),
        gr.update(choices=[], value=None),
        gr.update(visible=False),
        gr.update(value="", visible=False),
        gr.update(visible=False, value=None),
    ]


def _has_invalid_index(indices: list[int], values: list[Any]) -> bool:
    return any(
        not isinstance(item, int) or item < 0 or item >= len(values) for item in indices
    )


def _get_active_account_uid() -> str | None:
    try:
        cookie_manager = util.main_request.cookieManager
        if not cookie_manager.have_cookies():
            return None
        uid = cookie_manager.get_cookies_value("DedeUserID")
    except Exception:
        return None
    return str(uid) if uid else None


def _reset_ticket_context(*, invalidated: bool = False) -> None:
    global buyer_value
    global addr_value
    global ticket_value
    global project_name
    global ticket_str_list
    global sales_dates
    global current_selected_date
    global project_id
    global is_hot_project
    global project_has_eticket
    global ticket_context_account_uid
    global ticket_context_invalidated

    buyer_value = []
    addr_value = []
    ticket_value = []
    project_name = ""
    ticket_str_list = []
    sales_dates = []
    current_selected_date = None
    project_id = 0
    is_hot_project = False
    project_has_eticket = False
    ticket_context_account_uid = None
    ticket_context_invalidated = invalidated


def _invalidate_account_ticket_context() -> None:
    """Clear only account-specific context while preserving loaded project/ticket state."""
    global buyer_value
    global addr_value
    global ticket_context_account_uid
    global ticket_context_invalidated

    buyer_value = []
    addr_value = []
    ticket_context_account_uid = None
    ticket_context_invalidated = True


def _canonical_project_url(raw_input: Any, resolved_project_id: int) -> str:
    text = str(raw_input or "").strip()
    if text and ("http://" in text or "https://" in text):
        return text
    return f"https://show.bilibili.com/platform/detail.html?id={resolved_project_id}"


def _normalize_project_history_entries(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid = _read_positive_int(item.get("project_id"))
        if pid is None or pid in seen_ids:
            continue
        seen_ids.add(pid)
        url = _canonical_project_url(item.get("url"), pid)
        name = str(item.get("project_name") or "").strip()
        selected_date = item.get("selected_date")
        selected_date_str = (
            str(selected_date).strip()
            if isinstance(selected_date, str) and selected_date.strip()
            else None
        )
        screen_id = _read_positive_int(item.get("selected_screen_id"))
        sku_id = _read_positive_int(item.get("selected_sku_id"))
        ticket_label = item.get("selected_ticket_label")
        ticket_label_str = (
            str(ticket_label).strip()
            if isinstance(ticket_label, str) and ticket_label.strip()
            else None
        )
        buyer_name = item.get("people_buyer_name")
        buyer_name_str = str(buyer_name) if isinstance(buyer_name, str) else ""
        buyer_phone = item.get("people_buyer_phone")
        buyer_phone_str = str(buyer_phone) if isinstance(buyer_phone, str) else ""
        try:
            updated_at = float(item.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            updated_at = 0.0
        normalized.append(
            {
                "project_id": pid,
                "url": url,
                "project_name": name,
                "selected_date": selected_date_str,
                "selected_screen_id": screen_id,
                "selected_sku_id": sku_id,
                "selected_ticket_label": ticket_label_str,
                "people_buyer_name": buyer_name_str,
                "people_buyer_phone": buyer_phone_str,
                "updated_at": updated_at,
            }
        )
        if len(normalized) >= MAX_SETTINGS_PROJECT_HISTORY:
            break
    return normalized


def _load_project_history() -> list[dict[str, Any]]:
    try:
        raw = ConfigDB.get(SETTINGS_PROJECT_HISTORY_KEY)
    except Exception as exc:
        logger.warning(f"读取历史活动列表失败: {exc}")
        return []
    return _normalize_project_history_entries(raw)


def _save_project_history(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = _normalize_project_history_entries(entries)
    try:
        ConfigDB.insert(SETTINGS_PROJECT_HISTORY_KEY, normalized)
    except Exception as exc:
        logger.warning(f"保存历史活动列表失败: {exc}")
    return normalized


def _upsert_project_history(
    target_project_id: int,
    *,
    url: str | None = None,
    target_project_name: str | None = None,
    selected_date: str | None = None,
    selected_screen_id: int | None = None,
    selected_sku_id: int | None = None,
    selected_ticket_label: str | None = None,
    people_buyer_name: str | None = None,
    people_buyer_phone: str | None = None,
    clear_ticket_selection: bool = False,
    move_to_top: bool = True,
) -> dict[str, Any] | None:
    pid = _read_positive_int(target_project_id)
    if pid is None:
        return None
    entries = _load_project_history()
    existing_idx = next(
        (idx for idx, item in enumerate(entries) if item["project_id"] == pid),
        None,
    )
    if existing_idx is not None:
        entry = dict(entries.pop(existing_idx))
    else:
        entry = {
            "project_id": pid,
            "url": _canonical_project_url(url, pid),
            "project_name": "",
            "selected_date": None,
            "selected_screen_id": None,
            "selected_sku_id": None,
            "selected_ticket_label": None,
            "people_buyer_name": "",
            "people_buyer_phone": "",
            "updated_at": 0.0,
        }

    if url is not None and str(url).strip():
        entry["url"] = _canonical_project_url(url, pid)
    if target_project_name is not None and str(target_project_name).strip():
        entry["project_name"] = str(target_project_name).strip()
    if selected_date is not None:
        entry["selected_date"] = str(selected_date).strip() or None
    if clear_ticket_selection:
        entry["selected_screen_id"] = None
        entry["selected_sku_id"] = None
        entry["selected_ticket_label"] = None
    else:
        if selected_screen_id is not None:
            entry["selected_screen_id"] = _read_positive_int(selected_screen_id)
        if selected_sku_id is not None:
            entry["selected_sku_id"] = _read_positive_int(selected_sku_id)
        if selected_ticket_label is not None:
            entry["selected_ticket_label"] = str(selected_ticket_label).strip() or None
    if people_buyer_name is not None:
        entry["people_buyer_name"] = str(people_buyer_name)
    if people_buyer_phone is not None:
        entry["people_buyer_phone"] = str(people_buyer_phone)
    entry["updated_at"] = time.time()

    if move_to_top or existing_idx is None:
        entries.insert(0, entry)
    else:
        entries.insert(min(existing_idx, len(entries)), entry)

    _save_project_history(entries)
    return entry


def _get_project_history_entry(selected_project_id: Any) -> dict[str, Any] | None:
    pid = _read_positive_int(selected_project_id)
    if pid is None:
        return None
    for entry in _load_project_history():
        if entry["project_id"] == pid:
            return entry
    return None


def _format_project_history_label(entry: dict[str, Any]) -> str:
    name = str(entry.get("project_name") or "").strip()
    pid = entry["project_id"]
    if name:
        return f"{name}（ID: {pid}）"
    return f"活动 {pid}"


def _get_project_history_choices() -> list[tuple[str, str]]:
    return [
        (_format_project_history_label(entry), str(entry["project_id"]))
        for entry in _load_project_history()
    ]


def _get_last_project_url() -> str:
    entries = _load_project_history()
    if not entries:
        return ""
    return str(entries[0].get("url") or "")


def _find_matching_ticket_index(
    saved_screen_id: int | None,
    saved_sku_id: int | None,
    saved_ticket_label: str | None = None,
) -> int | None:
    if saved_screen_id is not None and saved_sku_id is not None:
        for idx, item in enumerate(ticket_value):
            ticket = item.get("ticket") if isinstance(item, dict) else None
            if not isinstance(ticket, dict):
                continue
            if (
                _read_positive_int(ticket.get("screen_id")) == saved_screen_id
                and _read_positive_int(ticket.get("id")) == saved_sku_id
            ):
                return idx
    if saved_ticket_label:
        for idx, label in enumerate(ticket_str_list):
            if label == saved_ticket_label:
                return idx
    return None


def _fetch_account_buyer_and_addr(
    target_project_id: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str], str]:
    try:
        buyer_json = util.main_request.get(
            url=f"https://show.bilibili.com/api/ticket/buyer/list?is_default&projectId={target_project_id}"
        ).json()
        addr_json = util.main_request.get(
            url="https://show.bilibili.com/api/ticket/addr/list"
        ).json()
        buyers = buyer_json["data"]["list"]
        addrs = addr_json["data"]["addr_list"]
        buyer_labels = [f"{item['name']}-{item['personal_id']}" for item in buyers]
        addr_labels = [
            f"{item['addr']}-{item['name']}-{item['phone']}" for item in addrs
        ]
        return buyers, addrs, buyer_labels, addr_labels, ""
    except Exception as exc:
        logger.warning(f"获取购票人或收货地址失败: {exc}")
        return (
            [],
            [],
            [],
            [],
            "票档和日期已获取；请先在“账号登录”页重新登录，以加载实名购票人和收货地址。",
        )


def _populate_ticket_lists_from_screens(
    screens: list[dict[str, Any]],
    *,
    default_project_id: int,
    has_eticket: bool = False,
) -> None:
    global ticket_str_list
    global ticket_value

    ticket_str_list = []
    ticket_value = []

    for screen in screens:
        if "name" not in screen:
            continue
        screen_name = screen["name"]
        screen_id = screen["id"]
        current_project_id = screen.get("project_id", default_project_id)
        express_fee = (
            0
            if has_eticket
            else max(int(screen.get("express_fee", 0) or 0), 0)
        )
        for ticket in screen["ticket_list"]:
            ticket_price = int(ticket.get("price", 0)) + express_fee
            ticket["price"] = ticket_price
            ticket["screen"] = screen_name
            ticket["screen_id"] = screen_id
            ticket["is_hot_project"] = is_hot_project
            if "link_id" in screen:
                ticket["link_id"] = screen["link_id"]
            ticket_str_list.append(
                _format_ticket_option(screen_name, ticket, ticket_price)
            )
            ticket_value.append({"project_id": current_project_id, "ticket": ticket})


def _format_ticket_option(screen_name: str, ticket: dict, ticket_price: int) -> str:
    ticket_desc = ticket.get("desc", "")
    sale_start = str(ticket.get("sale_start", "未知"))
    return (
        f"{screen_name} - {ticket_desc} - {_format_price(ticket_price)} - "
        f"{_format_sale_status(ticket)} - 【起售时间：{sale_start}】"
    )


def _resolve_project_input(project_input: Any) -> tuple[int, int | str, str]:
    if isinstance(project_input, int):
        return project_input, project_input, ""

    text = str(project_input)
    stripped = text.strip()
    if not stripped:
        raise gr.Error("请输入活动详情页链接")

    if stripped.lower().isdigit():
        return (
            int(stripped),
            text,
            f"当前票务id为 {text}",
        )

    if "http" in stripped or "https" in stripped:
        extracted_id = extract_id_from_url(stripped)
        if extracted_id is None:
            raise gr.Error("无法从链接中识别票务 ID，请确认链接是会员购活动详情页。")
        return (
            int(extracted_id),
            int(extracted_id),
            f"已从链接中提取项目 ID：{extracted_id}",
        )

    if stripped.isdigit():
        parsed_id = int(stripped)
        return parsed_id, parsed_id, ""

    raise gr.Error("请输入活动详情页链接，或直接输入纯数字票务 ID。")


def _load_project_context(
    raw_input: Any,
    *,
    preferred_date: str | None = None,
) -> tuple[
    int | str,
    str,
    list[str],
    list[str],
    str,
    bool,
    str | None,
]:
    global buyer_value
    global addr_value
    global ticket_value
    global project_name
    global ticket_str_list
    global sales_dates
    global current_selected_date
    global project_id
    global is_hot_project
    global project_has_eticket
    global ticket_context_account_uid

    _reset_ticket_context()
    resolved_project_id, num, extracted_id_message = _resolve_project_input(raw_input)

    try:
        data = fetch_project_payload(request=util.main_request, project_id=num)
    except Exception as exc:
        raise gr.Error(
            str(exc) or "票务信息返回异常，当前活动页暂时不可用。"
        ) from exc

    project_id = data["id"]
    project_name = data["name"]
    is_hot_project = data["hotProject"]
    project_has_eticket = bool(data.get("has_eticket"))
    sales_dates = [t["date"] for t in data["sales_dates"]]
    sales_dates_show = len(sales_dates) != 0

    effective_date: str | None = None
    if sales_dates_show:
        if preferred_date and (
            preferred_date == "全部日期" or preferred_date in sales_dates
        ):
            effective_date = preferred_date
        else:
            effective_date = "全部日期"

    if effective_date and effective_date != "全部日期":
        try:
            screens = _fetch_date_screens_with_link_goods(
                util.main_request, project_id, effective_date
            )
        except Exception as exc:
            logger.warning(
                f"按历史日期加载票务信息失败 ({project_id}, {effective_date})，回退至全部日期: {exc}"
            )
            screens = []
        if not screens:
            effective_date = "全部日期"
    else:
        screens = []

    current_selected_date = effective_date

    if not screens:
        for item in data["screen_list"]:
            item["project_id"] = data["id"]

        daily_screens: list[dict] = []
        for date_str in _iter_project_dates(data["start_time"], data["end_time"]):
            try:
                items = _fetch_screens_by_date_with_fallback(
                    util.main_request, project_id, date_str
                )
            except Exception:
                continue
            for item in items:
                if isinstance(item, dict):
                    item["project_id"] = data["id"]
                    daily_screens.append(item)

        data["screen_list"] = _merge_screens(data["screen_list"], daily_screens)
        screens = _merge_link_goods(
            request=util.main_request,
            screen_list=data["screen_list"],
            project_id=project_id,
        )

    _populate_ticket_lists_from_screens(
        screens,
        default_project_id=project_id,
        has_eticket=project_has_eticket,
    )

    ticket_context_account_uid = _get_active_account_uid()
    (
        buyer_value,
        addr_value,
        buyer_str_list,
        addr_str_list,
        account_data_hint,
    ) = _fetch_account_buyer_and_addr(project_id)
    if account_data_hint:
        gr.Warning(account_data_hint)

    canonical_url = _canonical_project_url(raw_input, int(project_id or resolved_project_id))
    _upsert_project_history(
        int(project_id),
        url=canonical_url,
        target_project_name=project_name,
        move_to_top=True,
    )

    return (
        num,
        extracted_id_message,
        buyer_str_list,
        addr_str_list,
        account_data_hint,
        sales_dates_show,
        effective_date,
    )


def on_submit_ticket_id(num):
    try:
        (
            resolved_num,
            extracted_id_message,
            buyer_str_list,
            addr_str_list,
            account_data_hint,
            sales_dates_show,
            effective_date,
        ) = _load_project_context(num)

        yield [
            gr.update(choices=ticket_str_list, value=None),
            gr.update(choices=buyer_str_list, value=[]),
            gr.update(choices=addr_str_list, value=None),
            gr.update(visible=True),
            gr.update(
                value=_render_ticket_info_html(
                    title="票务信息",
                    badge="已获取",
                    lines=[
                        ("票务 ID", str(resolved_num)),
                        ("展会名称", project_name),
                    ],
                    hint=account_data_hint
                    or extracted_id_message
                    or "请继续选择票档、购票人和地址。",
                ),
                visible=True,
            ),
            gr.update(
                choices=["全部日期", *sales_dates],
                visible=True,
                value=effective_date or "全部日期",
            )
            if sales_dates_show
            else gr.update(choices=[], visible=False, value=None),
        ]
    except gr.Error as exc:
        gr.Warning(exc.message)
        yield _empty_ticket_info_updates()
    except Exception as exc:
        if (
            "当前未登录" in str(exc)
            or "请先登录" in str(exc)
            or "请重新登陆" in str(exc)
        ):
            gr.Warning("当前未登录或登录状态已失效，请先在“账号登录”页重新登录。")
            yield _empty_ticket_info_updates()
            return
        logger.exception(exc)
        gr.Warning("获取票务信息失败，请确认活动链接是否正确，或稍后重试。")
        yield _empty_ticket_info_updates()


def sync_setting_tab_after_account_change():
    """Refresh only account-scoped buyer/address lists when switching accounts."""
    global buyer_value
    global addr_value
    global ticket_context_account_uid
    global ticket_context_invalidated

    if project_id <= 0:
        return [
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(value=None, visible=False),
            gr.update(value=None, visible=False),
        ]

    (
        buyers,
        addrs,
        buyer_str_list,
        addr_str_list,
        account_data_hint,
    ) = _fetch_account_buyer_and_addr(project_id)
    buyer_value = buyers
    addr_value = addrs
    if account_data_hint:
        ticket_context_account_uid = None
        ticket_context_invalidated = True
        hint_text = (
            "账号已切换，但未能加载新账号的实名购票人和收货地址；"
            "原票档与页面设置已保留，请先重新登录。"
        )
        gr.Warning(hint_text)
    else:
        ticket_context_account_uid = _get_active_account_uid()
        ticket_context_invalidated = False
        hint_text = "账号已切换，已刷新新账号的实名购票人与收货地址，原票档与页面设置已保留。"

    return [
        gr.update(choices=buyer_str_list, value=[]),
        gr.update(choices=addr_str_list, value=None),
        gr.update(
            value=_render_ticket_info_html(
                title="票务信息",
                badge="账号已切换",
                lines=[
                    ("票务 ID", str(project_id)),
                    ("展会名称", project_name),
                ],
                hint=hint_text,
            ),
            visible=True,
        ),
        gr.update(value=None, visible=False),
        gr.update(value=None, visible=False),
    ]


def on_select_project_history(selected_project_id: Any):
    """Select a cached activity from dropdown and restore all non-account settings."""
    entry = _get_project_history_entry(selected_project_id)
    if entry is None:
        return [
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(choices=_get_project_history_choices(), value=None),
            gr.update(),
            gr.update(),
        ]

    saved_url = entry["url"]
    saved_date = entry.get("selected_date")
    saved_screen_id = entry.get("selected_screen_id")
    saved_sku_id = entry.get("selected_sku_id")
    saved_ticket_label = entry.get("selected_ticket_label")
    saved_buyer_name = entry.get("people_buyer_name") or (
        ConfigDB.get("people_buyer_name") or ""
    )
    saved_buyer_phone = entry.get("people_buyer_phone") or (
        ConfigDB.get("people_buyer_phone") or ""
    )

    try:
        (
            resolved_num,
            _extracted_id_message,
            buyer_str_list,
            addr_str_list,
            account_data_hint,
            sales_dates_show,
            effective_date,
        ) = _load_project_context(saved_url, preferred_date=saved_date)

        restored_ticket_idx = _find_matching_ticket_index(
            saved_screen_id,
            saved_sku_id,
            saved_ticket_label,
        )
        restored_ticket_value = (
            ticket_str_list[restored_ticket_idx]
            if restored_ticket_idx is not None
            and 0 <= restored_ticket_idx < len(ticket_str_list)
            else None
        )
        history_choices = _get_project_history_choices()
        restore_hint = (
            account_data_hint
            or (
                "已加载历史活动并恢复除账号外的页面设置，请确认实名购票人和收货地址。"
                if restored_ticket_value is not None
                else "已加载历史活动并恢复页面设置；原选中票档可能已变动，请确认票档、购票人和地址。"
            )
        )
        return [
            gr.update(value=saved_url),
            gr.update(choices=ticket_str_list, value=restored_ticket_value),
            gr.update(choices=buyer_str_list, value=[]),
            gr.update(choices=addr_str_list, value=None),
            gr.update(visible=True),
            gr.update(
                value=_render_ticket_info_html(
                    title="票务信息",
                    badge="已恢复历史设置",
                    lines=[
                        ("票务 ID", str(resolved_num)),
                        ("展会名称", project_name),
                    ],
                    hint=restore_hint,
                ),
                visible=True,
            ),
            gr.update(
                choices=["全部日期", *sales_dates],
                visible=True,
                value=effective_date or "全部日期",
            )
            if sales_dates_show
            else gr.update(choices=[], visible=False, value=None),
            gr.update(value=saved_buyer_name),
            gr.update(value=saved_buyer_phone),
            gr.update(choices=history_choices, value=str(project_id)),
            gr.update(value=None, visible=False),
            gr.update(value=None, visible=False),
        ]
    except gr.Error as exc:
        gr.Warning(exc.message)
    except Exception as exc:
        logger.exception(exc)
        gr.Warning("加载历史活动失败，请确认网络或活动链接是否仍然有效。")

    return [
        gr.update(value=saved_url),
        *_empty_ticket_info_updates(),
        gr.update(value=saved_buyer_name),
        gr.update(value=saved_buyer_phone),
        gr.update(choices=_get_project_history_choices(), value=str(entry["project_id"])),
        gr.update(value=None, visible=False),
        gr.update(value=None, visible=False),
    ]


def extract_id_from_url(url):
    parsed_url = urlparse(url)
    query_params = parse_qs(parsed_url.query)
    ticket_id = query_params.get("id", [None])[0]
    if isinstance(ticket_id, str) and ticket_id.isdigit():
        return ticket_id
    return None


def on_submit_all(
    ticket_id,
    ticket_info: int,
    people_indices,
    people_buyer_name,
    people_buyer_phone,
    address_index,
):
    try:
        if ticket_context_invalidated:
            raise gr.Error("当前账号已切换，请重新获取票务信息后再生成配置。")
        if (
            ticket_context_account_uid is not None
            and ticket_context_account_uid != _get_active_account_uid()
        ):
            raise gr.Error("当前账号已切换，请重新获取票务信息后再生成配置。")
        if ticket_id is None:
            raise gr.Error("请输入正确的活动链接。")
        if not isinstance(people_indices, list) or len(people_indices) == 0:
            raise gr.Error("请至少选择一位实名购票人。")
        if addr_value is None:
            raise gr.Error("没有可用的收货地址。")
        if ticket_info is None:
            raise gr.Error("请先选择票档。")
        if not people_buyer_name:
            raise gr.Error("请填写联系人姓名。")
        if not people_buyer_phone:
            raise gr.Error("请填写联系人电话。")
        if address_index is None:
            raise gr.Error("请先选择收货地址。")
        if _has_invalid_index(people_indices, buyer_value):
            raise gr.Error("实名购票人选择已失效，请重新获取票务信息后选择。")
        if (
            not isinstance(ticket_info, int)
            or ticket_info < 0
            or ticket_info >= len(ticket_value)
        ):
            raise gr.Error("票档选择已失效，请重新获取票务信息后选择。")
        if (
            not isinstance(address_index, int)
            or address_index < 0
            or address_index >= len(addr_value)
        ):
            raise gr.Error("收货地址选择已失效，请重新获取票务信息后选择。")

        ticket_cur: dict[str, Any] = ticket_value[ticket_info]
        people_cur = [buyer_value[item] for item in people_indices]
        resolved_project_id, config_project_id, _message = _resolve_project_input(
            ticket_id
        )

        ConfigDB.insert("people_buyer_name", people_buyer_name)
        ConfigDB.insert("people_buyer_phone", people_buyer_phone)
        if project_id > 0:
            _upsert_project_history(
                int(project_id),
                url=(
                    _canonical_project_url(ticket_id, int(project_id))
                    if resolved_project_id == int(project_id)
                    else None
                ),
                target_project_name=project_name or None,
                selected_date=current_selected_date or "全部日期",
                selected_screen_id=_read_positive_int(
                    ticket_cur["ticket"].get("screen_id")
                ),
                selected_sku_id=_read_positive_int(ticket_cur["ticket"].get("id")),
                selected_ticket_label=ticket_str_list[ticket_info],
                people_buyer_name=people_buyer_name,
                people_buyer_phone=people_buyer_phone,
                move_to_top=True,
            )

        address_cur = addr_value[address_index]
        username = util.main_request.get_request_name()
        detail = f"{username}-{project_name}-{ticket_str_list[ticket_info]}"
        for person in people_cur:
            detail += f"-{person['name']}"

        selected_project_id = ticket_cur["project_id"]
        if selected_project_id == resolved_project_id:
            selected_project_id = config_project_id

        config_dir = {
            "username": username,
            "detail": detail,
            "count": len(people_indices),
            "screen_id": ticket_cur["ticket"]["screen_id"],
            "project_id": selected_project_id,
            "is_hot_project": ticket_cur["ticket"]["is_hot_project"],
            "sku_id": ticket_cur["ticket"]["id"],
            "sale_start": ticket_cur["ticket"].get("sale_start", ""),
            "order_type": 1,
            "pay_money": ticket_cur["ticket"]["price"] * len(people_indices),
            "buyer_info": people_cur,
            "buyer": people_buyer_name,
            "tel": people_buyer_phone,
            "deliver_info": {
                "name": address_cur["name"],
                "tel": address_cur["phone"],
                "addr_id": address_cur["id"],
                "addr": address_cur["prov"]
                + address_cur["city"]
                + address_cur["area"]
                + address_cur["addr"],
            },
            "cookies": util.main_request.cookieManager.get_cookies(),
            "phone": util.main_request.cookieManager.get_config_value("phone", ""),
        }
        if "link_id" in ticket_cur["ticket"]:
            config_dir["link_id"] = ticket_cur["ticket"]["link_id"]

        filename = os.path.join(TEMP_PATH, filename_filter(detail) + ".json")
        with open(filename, "w", encoding="utf-8") as handle:
            json.dump(config_dir, handle, ensure_ascii=False, indent=4)

        yield [
            gr.update(value=config_dir, visible=True),
            gr.update(value=filename, visible=True),
        ]
    except gr.Error as exc:
        gr.Warning(exc.message)
    except Exception:
        raise gr.Error("生成配置失败，请检查是否有遗漏的必填项。")


def upload_file(filepath):
    """导入 cookie 文件并添加到账号池"""
    try:
        temp_request = BiliRequest(cookies_config_path=filepath)
        cookies = temp_request.cookieManager.get_cookies()
        account = util.main_request.cookieManager.add_account(cookies)
        set_main_request(BiliRequest(cookies_config_path=GLOBAL_COOKIE_PATH))
        util.main_request.cookieManager.db.insert("cookie", account.cookies)
        _invalidate_account_ticket_context()
        gr.Info(f"已导入账号 {account.name}", duration=5)

        new_choices = [
            _format_account_choice(a.uid, a.name, a.level)
            for a in util.main_request.cookieManager.get_accounts()
        ]
        yield [
            gr.update(value=GLOBAL_COOKIE_PATH),
            gr.update(
                choices=new_choices,
                value=new_choices[-1] if new_choices else None,
            ),
        ]
    except Exception as exc:
        logger.exception(exc)
        raise gr.Error("登录信息导入失败，请检查文件格式。")


def login_tab(account_change_state=None):
    with gr.Column(elem_classes="btb-page-section"):
        with gr.Accordion(
            label="填写当前账号绑定的手机号（可选）",
            open=False,
            elem_classes="btb-card btb-soft-accordion",
        ):
            phone_gate_ui = gr.Textbox(
                label="手机号",
                info="手机验证出现概率较低，可以留空",
                value=util.main_request.cookieManager.get_config_value("phone", ""),
            )

            def input_phone(_phone):
                util.main_request.cookieManager.set_config_value("phone", _phone)

            phone_gate_ui.change(fn=input_phone, inputs=phone_gate_ui, outputs=None)

        def generate_qrcode():
            headers = {
                "user-agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/138.0.0.0 Safari/537.36 Edg/138.0.0.0"
                ),
            }
            for _ in range(10):
                res = requests.get(
                    "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                    headers=headers,
                    timeout=10,
                )
                res_json = res.json()
                if res_json["code"] == 0:
                    url = res_json["data"]["url"]
                    qrcode_key = res_json["data"]["qrcode_key"]
                    qr = qrcode.QRCode(
                        version=1,
                        error_correction=qrcode.constants.ERROR_CORRECT_H,  # type: ignore
                        box_size=10,
                        border=4,
                    )
                    qr.add_data(url)
                    qr.make(fit=True)
                    path = os.path.join(TEMP_PATH, f"login_qrcode_{qrcode_key}.png")
                    qr.make_image(
                        fill_color="black", back_color="white"
                    ).get_image().save(path)
                    return path, qrcode_key
                time.sleep(1)
            return None, "二维码生成失败"

        def poll_login(qrcode_key):
            headers = {"User-Agent": "Mozilla/5.0"}
            for _ in range(120):
                res = requests.get(
                    "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                    params={"qrcode_key": qrcode_key},
                    headers=headers,
                    timeout=5,
                )
                poll_res = res.json()
                if poll_res.get("code") != 0:
                    time.sleep(0.5)
                    continue

                code = poll_res["data"]["code"]
                if code == 0:
                    cookies = parse_cookie_list(res.headers["set-cookie"])
                    return "登录成功", cookies
                if code in (86101, 86090):
                    time.sleep(0.5)
                    continue
                return f"扫码失败：{poll_res['data']['message']}", None

            return "登录超时，请重试。", None

        def start_login():
            img_path, qrcode_key = generate_qrcode()
            if not img_path:
                return None, "二维码生成失败"
            return img_path, qrcode_key

        qrcode_key_state = gr.State("")

        def _get_account_choices():
            accounts = util.main_request.cookieManager.get_accounts()
            return [_format_account_choice(a.uid, a.name, a.level) for a in accounts]

        def _get_default_account_choice_from(choices: list[str]) -> str | None:
            active_uid = None
            if util.main_request.cookieManager.have_cookies():
                active_uid = util.main_request.cookieManager.get_cookies_value(
                    "DedeUserID"
                )
            return _resolve_default_account_choice(choices, active_uid=active_uid)

        def load_login_accounts():
            choices = _get_account_choices()
            return gr.update(
                choices=choices,
                value=_get_default_account_choice_from(choices),
            )

        def _activate_account(account) -> None:
            set_main_request(BiliRequest(cookies_config_path=GLOBAL_COOKIE_PATH))
            util.main_request.cookieManager.db.insert("cookie", account.cookies)
            _invalidate_account_ticket_context()
            name = util.main_request.get_request_name()
            if name == "未登录":
                gr.Warning(
                    f"账号 {account.name} 的 cookies 可能已过期，请重新扫码登录",
                    duration=5,
                )

        def _account_change_signal():
            return str(time.time())

        def _with_account_change(values, changed: bool):
            if account_change_state is None:
                return values
            return [
                *values,
                _account_change_signal() if changed else gr.update(),
            ]

        with gr.Row(elem_classes="btb-split-grid !items-stretch"):
            with gr.Column(elem_classes="btb-subcard", scale=4):
                qr_img = gr.Image(
                    label="扫我",
                    visible=False,
                    elem_classes="btb-qr-preview",
                )
                login_btn = gr.Button(
                    "点击生成登录二维码",
                    elem_classes="btb-strong-button",
                )
                check_btn = gr.Button(
                    "扫码后点击确认登录",
                    visible=False,
                    elem_classes="btb-soft-button",
                )

            with gr.Column(elem_classes="btb-subcard", scale=6):
                gr.HTML(
                    """
                    <div class="btb-inline-panel">
                        <h4>账号管理</h4>
                    </div>
                    """
                )
                account_choices = _get_account_choices()
                account_dropdown = gr.Dropdown(
                    label="当前账号",
                    choices=account_choices,
                    value=_get_default_account_choice_from(account_choices),
                    interactive=True,
                    allow_custom_value=False,
                    filterable=False,
                )
                with gr.Row(elem_classes="!gap-2"):
                    delete_btn = gr.Button(
                        "删除当前账号",
                        elem_classes="btb-soft-button",
                        variant="stop",
                    )
                    upload_ui = gr.UploadButton(
                        label="导入现有登录文件",
                        elem_classes="btb-soft-button",
                    )
                gr_file_ui = gr.File(
                    label="当前登录信息文件",
                    value=lambda: GLOBAL_COOKIE_PATH,
                )

        def on_login_click():
            img_path, msg_or_key = start_login()
            if img_path:
                gr.Info("已生成二维码，请用 B 站客户端扫码", duration=5)
                return [
                    gr.update(value=img_path, visible=True),
                    msg_or_key,
                ]
            gr.Warning("生成二维码失败", duration=5)
            return [
                gr.update(value="", visible=False),
                "",
            ]

        def on_check_login(key):
            if not key:
                return _with_account_change(
                    [
                        gr.update(),
                        gr.update(),
                        gr.update(),
                        gr.update(),
                        gr.update(),
                    ],
                    changed=False,
                )
            msg, cookies = poll_login(key)
            if cookies:
                try:
                    account = util.main_request.cookieManager.add_account(cookies)
                    _activate_account(account)
                    gr.Info(f"已添加并切换至账号 {account.name}", duration=5)
                    new_choices = _get_account_choices()
                    return _with_account_change(
                        [
                            gr.update(value=GLOBAL_COOKIE_PATH),
                            gr.update(visible=False),
                            gr.update(visible=False),
                            gr.update(
                                choices=new_choices,
                                value=_get_default_account_choice_from(new_choices),
                            ),
                            gr.update(value=""),
                        ],
                        changed=True,
                    )
                except Exception as exc:
                    logger.exception(exc)
                    gr.Warning(f"添加账号失败: {exc}", duration=5)

            gr.Warning(msg, duration=5)
            return _with_account_change(
                [
                    gr.update(),
                    gr.update(),
                    gr.update(),
                    gr.update(),
                    gr.update(),
                ],
                changed=False,
            )

        def on_dropdown_change(choice):
            uid = _find_uid_from_choice(choice)
            if not uid:
                return _with_account_change([gr.update(), gr.update()], changed=False)
            account = util.main_request.cookieManager.find_by_uid(uid)
            if account is None:
                gr.Warning(f"未找到账号 {uid}", duration=5)
                return _with_account_change([gr.update(), gr.update()], changed=False)
            _activate_account(account)
            gr.Info(f"已切换到账号 {account.name}", duration=5)
            return _with_account_change(
                [
                    gr.update(value=GLOBAL_COOKIE_PATH),
                    gr.update(),
                ],
                changed=True,
            )

        def on_delete_account(choice):
            uid = _find_uid_from_choice(choice)
            if not uid:
                gr.Warning("请先选择一个账号", duration=5)
                return _with_account_change(
                    [gr.update(), gr.update(), gr.update()],
                    changed=False,
                )
            account = util.main_request.cookieManager.find_by_uid(uid)
            util.main_request.cookieManager.remove_account(uid)
            new_choices = _get_account_choices()

            current_name = util.main_request.get_request_name()
            was_active = account and (
                account.name == current_name or current_name == "未登录"
            )

            if was_active and new_choices:
                first_account = util.main_request.cookieManager.get_accounts()[0]
                _activate_account(first_account)
                gr.Info(
                    f"已删除账号 {account.name if account else uid}，自动切换到 {first_account.name}",
                    duration=5,
                )
                return _with_account_change(
                    [
                        gr.update(value=GLOBAL_COOKIE_PATH),
                        gr.update(choices=new_choices, value=new_choices[0]),
                        gr.update(),
                    ],
                    changed=True,
                )
            if was_active:
                set_main_request(BiliRequest(cookies_config_path=GLOBAL_COOKIE_PATH))
                util.main_request.cookieManager.db.delete("cookie")
                _invalidate_account_ticket_context()
                gr.Info(
                    f"已删除最后一个账号 {account.name if account else uid}，当前无活跃账号",
                    duration=5,
                )
                return _with_account_change(
                    [
                        gr.update(value=GLOBAL_COOKIE_PATH),
                        gr.update(choices=new_choices, value=None),
                        gr.update(),
                    ],
                    changed=True,
                )

            gr.Info(f"已删除账号 {account.name if account else uid}", duration=5)
            return _with_account_change(
                [
                    gr.update(),
                    gr.update(
                        choices=new_choices,
                        value=_get_default_account_choice_from(new_choices),
                    ),
                    gr.update(),
                ],
                changed=False,
            )

        def on_upload_file(filepath):
            for updates in upload_file(filepath):
                yield _with_account_change(updates, changed=True)

        login_btn.click(on_login_click, outputs=[qr_img, qrcode_key_state])

        @gr.on(qrcode_key_state.change, inputs=qrcode_key_state, outputs=check_btn)
        def qrcode_key_state_change(key):
            return gr.update(visible=bool(key))

        check_btn.click(
            on_check_login,
            inputs=[qrcode_key_state],
            outputs=[
                gr_file_ui,
                qr_img,
                check_btn,
                account_dropdown,
                qrcode_key_state,
                *([account_change_state] if account_change_state is not None else []),
            ],
        )
        account_dropdown.change(
            on_dropdown_change,
            inputs=[account_dropdown],
            outputs=[
                gr_file_ui,
                account_dropdown,
                *([account_change_state] if account_change_state is not None else []),
            ],
        )
        delete_btn.click(
            on_delete_account,
            inputs=[account_dropdown],
            outputs=[
                gr_file_ui,
                account_dropdown,
                qr_img,
                *([account_change_state] if account_change_state is not None else []),
            ],
        )
        upload_ui.upload(
            on_upload_file,
            [upload_ui],
            [
                gr_file_ui,
                account_dropdown,
                *([account_change_state] if account_change_state is not None else []),
            ],
        )
    return load_login_accounts, [account_dropdown]


def setting_tab(account_change_state=None):
    with gr.Column(elem_classes="btb-page-section"):
        with gr.Column(elem_classes="btb-card btb-card-sky btb-layout-card"):
            gr.HTML(
                """
                <div class="btb-card-head">
                    <div>
                        <h3>票务配置</h3>
                        <p>输入活动链接获取票档，然后依次完成联系人、地址和实名购票人配置。</p>
                    </div>
                </div>
                """
            )
            project_history_ui = gr.Dropdown(
                label="历史活动列表（选择后自动填入链接并恢复除账号外的页面设置）",
                choices=_get_project_history_choices(),
                value=None,
                interactive=True,
                allow_custom_value=False,
                filterable=False,
            )
            with gr.Row(elem_classes="btb-action-band !items-end"):
                ticket_id_ui = gr.Textbox(
                    label="想抢票的活动链接",
                    value=_get_last_project_url,
                    interactive=True,
                    placeholder="https://show.bilibili.com/platform/detail.html?id=xxxx",
                    scale=5,
                )
                ticket_id_btn = gr.Button(
                    "获取票务信息",
                    elem_classes="btb-strong-button",
                    scale=1,
                )

            info_ui = gr.HTML(visible=False, elem_classes="btb-ticket-summary")

            with gr.Column(
                visible=False, elem_id="ticket-detail", elem_classes="btb-detail-shell"
            ) as inner:
                with gr.Row():
                    ticket_info_ui = gr.Dropdown(
                        label="选择票档",
                        interactive=True,
                        type="index",
                        allow_custom_value=False,
                        filterable=False,
                    )
                    date_ui = gr.Dropdown(
                        label="选择日期",
                        choices=[],
                        interactive=True,
                        allow_custom_value=False,
                        filterable=False,
                    )

                with gr.Row(elem_classes="btb-split-grid !items-end"):
                    people_buyer_name = gr.Textbox(
                        value=lambda: ConfigDB.get("people_buyer_name") or "",
                        label="联系人姓名",
                        placeholder="请输入姓名",
                        interactive=True,
                    )
                    people_buyer_phone = gr.Textbox(
                        value=lambda: ConfigDB.get("people_buyer_phone") or "",
                        label="联系人电话",
                        placeholder="请输入电话",
                        interactive=True,
                    )
                    address_ui = gr.Dropdown(
                        label="收货地址",
                        interactive=True,
                        type="index",
                        info="请提前在b站手机端填写地址",
                        allow_custom_value=False,
                        filterable=False,
                    )

                people_ui = gr.CheckboxGroup(
                    label="实名购票人",
                    interactive=True,
                    type="index",
                    info="选中几位购票人，就相当于购买几张票。",
                    elem_classes="btb-people-grid",
                )

                with gr.Row(elem_classes="btb-output-band !items-start"):
                    config_btn = gr.Button(
                        "生成配置",
                        elem_classes="btb-strong-button",
                        scale=0,
                    )
                    config_file_ui = gr.File(visible=False, scale=1)

                config_output_ui = gr.JSON(label="生成结果", visible=False)

                config_btn.click(
                    fn=on_submit_all,
                    inputs=[
                        ticket_id_ui,
                        ticket_info_ui,
                        people_ui,
                        people_buyer_name,
                        people_buyer_phone,
                        address_ui,
                    ],
                    outputs=[config_output_ui, config_file_ui],
                )

            def _persist_selected_ticket(ticket_idx):
                if (
                    project_id <= 0
                    or not isinstance(ticket_idx, int)
                    or ticket_idx < 0
                    or ticket_idx >= len(ticket_value)
                ):
                    return
                selected_ticket = ticket_value[ticket_idx]["ticket"]
                _upsert_project_history(
                    int(project_id),
                    selected_date=current_selected_date or "全部日期",
                    selected_screen_id=_read_positive_int(
                        selected_ticket.get("screen_id")
                    ),
                    selected_sku_id=_read_positive_int(selected_ticket.get("id")),
                    selected_ticket_label=(
                        ticket_str_list[ticket_idx]
                        if ticket_idx < len(ticket_str_list)
                        else None
                    ),
                    move_to_top=False,
                )

            def _persist_contact_fields(buyer_name, buyer_phone):
                name_str = str(buyer_name or "")
                phone_str = str(buyer_phone or "")
                ConfigDB.insert("people_buyer_name", name_str)
                ConfigDB.insert("people_buyer_phone", phone_str)
                if project_id > 0:
                    _upsert_project_history(
                        int(project_id),
                        people_buyer_name=name_str,
                        people_buyer_phone=phone_str,
                        move_to_top=False,
                    )

            ticket_info_ui.change(
                fn=_persist_selected_ticket,
                inputs=[ticket_info_ui],
                outputs=None,
                show_progress="hidden",
            )
            people_buyer_name.input(
                fn=_persist_contact_fields,
                inputs=[people_buyer_name, people_buyer_phone],
                outputs=None,
                show_progress="hidden",
            )
            people_buyer_phone.input(
                fn=_persist_contact_fields,
                inputs=[people_buyer_name, people_buyer_phone],
                outputs=None,
                show_progress="hidden",
            )

            if account_change_state is not None:
                account_change_state.change(
                    fn=sync_setting_tab_after_account_change,
                    inputs=None,
                    outputs=[
                        people_ui,
                        address_ui,
                        info_ui,
                        config_output_ui,
                        config_file_ui,
                    ],
                    show_progress="hidden",
                )

            def on_submit_ticket_id_ui(num, buyer_name, buyer_phone):
                for updates in on_submit_ticket_id(num):
                    if project_id > 0:
                        existing = _get_project_history_entry(project_id)
                        update_kwargs: dict[str, Any] = {"move_to_top": True}
                        if (
                            buyer_name
                            and not (existing and existing.get("people_buyer_name"))
                        ):
                            update_kwargs["people_buyer_name"] = str(buyer_name)
                        if (
                            buyer_phone
                            and not (existing and existing.get("people_buyer_phone"))
                        ):
                            update_kwargs["people_buyer_phone"] = str(buyer_phone)
                        if len(update_kwargs) > 1:
                            _upsert_project_history(int(project_id), **update_kwargs)
                    yield [
                        *updates,
                        gr.update(
                            choices=_get_project_history_choices(),
                            value=str(project_id) if project_id > 0 else None,
                        ),
                    ]

            ticket_id_btn.click(
                fn=on_submit_ticket_id_ui,
                inputs=[ticket_id_ui, people_buyer_name, people_buyer_phone],
                outputs=[
                    ticket_info_ui,
                    people_ui,
                    address_ui,
                    inner,
                    info_ui,
                    date_ui,
                    project_history_ui,
                ],
                show_progress="hidden",
            )

            project_history_ui.select(
                fn=on_select_project_history,
                inputs=[project_history_ui],
                outputs=[
                    ticket_id_ui,
                    ticket_info_ui,
                    people_ui,
                    address_ui,
                    inner,
                    info_ui,
                    date_ui,
                    people_buyer_name,
                    people_buyer_phone,
                    project_history_ui,
                    config_output_ui,
                    config_file_ui,
                ],
                show_progress="hidden",
            )

            def on_submit_data(_date):
                global current_selected_date
                if _date == current_selected_date:
                    return [gr.update(), gr.update()]

                if project_id <= 0 or (
                    _date != "全部日期" and not _normalize_date_string(_date)
                ):
                    return [
                        gr.update(choices=[], value=None),
                        gr.update(value="", visible=False),
                    ]

                try:
                    screens = _fetch_date_screens_with_link_goods(
                        util.main_request, project_id, _date
                    )

                    if not screens:
                        current_selected_date = str(_date)
                        gr.Warning("该日期暂无票务信息。")
                        return [
                            gr.update(choices=[], value=None),
                            gr.update(value="", visible=False),
                        ]

                    _populate_ticket_lists_from_screens(
                        screens,
                        default_project_id=project_id,
                        has_eticket=project_has_eticket,
                    )
                    current_selected_date = str(_date)
                    _upsert_project_history(
                        int(project_id),
                        selected_date=current_selected_date,
                        clear_ticket_selection=True,
                        move_to_top=False,
                    )

                    return [
                        gr.update(choices=ticket_str_list, value=None),
                        gr.update(
                            value=_render_ticket_info_html(
                                title="票务信息",
                                badge="日期已更新",
                                lines=[
                                    ("票务 ID", str(project_id)),
                                    ("展会名称", project_name),
                                ],
                                hint="票档列表已按当前日期刷新，请重新确认起售时间。",
                            ),
                            visible=True,
                        ),
                    ]
                except Exception as exc:
                    logger.exception(exc)
                    return [
                        gr.update(),
                        gr.update(value="", visible=False),
                    ]

            date_ui.change(
                fn=on_submit_data,
                inputs=date_ui,
                outputs=[ticket_info_ui, info_ui],
            )

            def load_setting_tab():
                return [
                    gr.update(choices=_get_project_history_choices(), value=None),
                    gr.update(value=_get_last_project_url()),
                ]

    return load_setting_tab, [project_history_ui, ticket_id_ui]
