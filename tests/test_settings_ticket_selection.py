from __future__ import annotations

import pytest

from tab import settings


class _MemoryConfigDB:
    def __init__(self):
        self._store = {}

    def get(self, key):
        return self._store.get(key)

    def insert(self, key, value):
        self._store[key] = value


@pytest.fixture(autouse=True)
def _isolate_settings_config_db(monkeypatch):
    monkeypatch.setattr(settings, "ConfigDB", _MemoryConfigDB())


class _JsonResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeRequest:
    def get(self, url: str):
        if "linkgoods/list" in url:
            return _JsonResponse({"data": {"list": []}})
        if "buyer/list" in url:
            return _JsonResponse(
                {
                    "data": {
                        "list": [
                            {"name": "alice", "personal_id": "id-a"},
                        ]
                    }
                }
            )
        if "addr/list" in url:
            return _JsonResponse(
                {
                    "data": {
                        "addr_list": [
                            {
                                "addr": "road 1",
                                "area": "area",
                                "city": "city",
                                "id": 1,
                                "name": "receiver",
                                "phone": "13800138000",
                                "prov": "prov",
                            }
                        ]
                    }
                }
            )
        raise AssertionError(f"unexpected url: {url}")


class _FakeCookieManager:
    def __init__(self, uid: str):
        self.uid = uid

    def have_cookies(self):
        return True

    def get_cookies_value(self, name: str):
        if name == "DedeUserID":
            return self.uid
        return None


class _FakeAccountRequest:
    def __init__(self, uid: str):
        self.cookieManager = _FakeCookieManager(uid)


def _project_payload():
    return {
        "id": 123,
        "name": "demo project",
        "hotProject": False,
        "has_eticket": True,
        "sales_dates": [],
        "start_time": 1735689600,
        "end_time": 1735689600,
        "screen_list": [
            {
                "id": 10,
                "name": "day 1",
                "project_id": 123,
                "ticket_list": [
                    {
                        "desc": "vip",
                        "id": 20,
                        "price": 100,
                        "sale_start": "2026-01-01 12:00:00",
                    }
                ],
            }
        ],
    }


def test_submit_ticket_id_resets_stale_selection_values(monkeypatch):
    monkeypatch.setattr(settings.util, "main_request", _FakeRequest())
    monkeypatch.setattr(
        settings,
        "fetch_project_payload",
        lambda request, project_id: _project_payload(),
    )
    monkeypatch.setattr(
        settings,
        "_fetch_screens_by_date_with_fallback",
        lambda request, project_id, date_str: [],
    )

    updates = next(settings.on_submit_ticket_id("123"))

    assert updates[0]["value"] is None
    assert updates[1]["choices"] == ["alice-id-a"]
    assert updates[1]["value"] == []
    assert updates[2]["value"] is None


def test_submit_ticket_id_keeps_dates_when_account_data_is_unavailable(monkeypatch):
    class _AccountDataUnavailableRequest(_FakeRequest):
        def get(self, url: str):
            if "buyer/list" in url:
                raise RuntimeError("当前未登录")
            return super().get(url)

    project = _project_payload()
    project["sales_dates"] = [{"date": "2026-07-16"}]

    warnings = []
    monkeypatch.setattr(settings.util, "main_request", _AccountDataUnavailableRequest())
    monkeypatch.setattr(
        settings,
        "fetch_project_payload",
        lambda request, project_id: project,
    )
    monkeypatch.setattr(
        settings,
        "_fetch_screens_by_date_with_fallback",
        lambda request, project_id, date_str: [],
    )
    monkeypatch.setattr(
        settings.gr, "Warning", lambda message: warnings.append(message)
    )

    updates = next(settings.on_submit_ticket_id("123"))

    assert updates[0]["choices"]
    assert updates[1]["choices"] == []
    assert updates[2]["choices"] == []
    assert updates[5]["choices"] == ["全部日期", "2026-07-16"]
    assert updates[5]["value"] == "全部日期"
    assert warnings == [
        "票档和日期已获取；请先在“账号登录”页重新登录，以加载实名购票人和收货地址。"
    ]


def test_has_invalid_index_detects_stale_buyer_selection():
    assert not settings._has_invalid_index([0], [{"name": "alice"}])
    assert settings._has_invalid_index([0, 1], [{"name": "alice"}])


def test_submit_all_rejects_ticket_context_from_previous_account(monkeypatch):
    settings._reset_ticket_context()
    settings.ticket_context_account_uid = "old-uid"
    settings.buyer_value = [{"name": "alice", "personal_id": "id-a"}]
    settings.addr_value = [
        {
            "addr": "road 1",
            "area": "area",
            "city": "city",
            "id": 1,
            "name": "receiver",
            "phone": "13800138000",
            "prov": "prov",
        }
    ]
    settings.ticket_value = [
        {
            "project_id": 123,
            "ticket": {
                "screen_id": 10,
                "is_hot_project": False,
                "id": 20,
                "price": 100,
                "sale_start": "2026-01-01 12:00:00",
            },
        }
    ]
    settings.ticket_str_list = ["day 1 - vip"]

    warnings = []
    monkeypatch.setattr(settings.util, "main_request", _FakeAccountRequest("new-uid"))
    monkeypatch.setattr(
        settings.gr, "Warning", lambda message: warnings.append(message)
    )

    assert (
        list(
            settings.on_submit_all(
                "123",
                0,
                [0],
                "buyer",
                "13800138000",
                0,
            )
        )
        == []
    )
    assert warnings == ["当前账号已切换，请重新获取票务信息后再生成配置。"]


def test_account_switch_preserves_project_context_and_refreshes_new_account_data(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "TEMP_PATH", str(tmp_path))

    class _AccountScopedRequest:
        def __init__(self, uid: str, buyer_name: str, addr_text: str):
            self.uid = uid
            self.buyer_name = buyer_name
            self.addr_text = addr_text
            self.cookieManager = _FakeCookieManager(uid)
            self.cookieManager.get_cookies = lambda: [{"name": "DedeUserID", "value": uid}]
            self.cookieManager.get_config_value = lambda _k, default="": default

        def get_request_name(self):
            return f"user-{self.uid}"

        def get(self, url: str):
            if "linkgoods/list" in url:
                return _JsonResponse({"data": {"list": []}})
            if "buyer/list" in url:
                return _JsonResponse(
                    {
                        "data": {
                            "list": [
                                {"name": self.buyer_name, "personal_id": f"id-{self.uid}"}
                            ]
                        }
                    }
                )
            if "addr/list" in url:
                return _JsonResponse(
                    {
                        "data": {
                            "addr_list": [
                                {
                                    "addr": self.addr_text,
                                    "area": "area",
                                    "city": "city",
                                    "id": int(self.uid),
                                    "name": self.buyer_name,
                                    "phone": "13900001111",
                                    "prov": "prov",
                                }
                            ]
                        }
                    }
                )
            raise AssertionError(f"unexpected url: {url}")

    req_a = _AccountScopedRequest("1001", "Alice", "Road A")
    req_b = _AccountScopedRequest("2002", "Bob", "Road B")

    monkeypatch.setattr(settings.util, "main_request", req_a)
    monkeypatch.setattr(
        settings,
        "fetch_project_payload",
        lambda request, project_id: _project_payload(),
    )
    monkeypatch.setattr(
        settings,
        "_fetch_screens_by_date_with_fallback",
        lambda request, project_id, date_str: [],
    )

    # Load project under Account A
    next(settings.on_submit_ticket_id("https://show.bilibili.com/platform/detail.html?id=123"))
    assert settings.project_id == 123
    assert len(settings.ticket_value) == 1
    assert settings.buyer_value[0]["name"] == "Alice"

    # Switch to Account B: account context invalidates, then sync refreshes ONLY account data
    monkeypatch.setattr(settings.util, "main_request", req_b)
    settings._invalidate_account_ticket_context()
    assert settings.project_id == 123
    assert len(settings.ticket_value) == 1
    assert settings.buyer_value == []

    sync_updates = settings.sync_setting_tab_after_account_change()
    assert sync_updates[0]["choices"] == ["Bob-id-2002"]
    assert sync_updates[0]["value"] == []
    assert sync_updates[1]["choices"] == ["Road B-Bob-13900001111"]
    assert sync_updates[1]["value"] is None
    assert settings.ticket_context_account_uid == "2002"
    assert settings.ticket_context_invalidated is False

    # Generating config under Account B succeeds immediately without re-fetching project
    gen_updates = next(
        settings.on_submit_all(
            "https://show.bilibili.com/platform/detail.html?id=123",
            0,
            [0],
            "联系人甲",
            "13800138000",
            0,
        )
    )
    generated = gen_updates[0]["value"]
    assert generated["username"] == "user-2002"
    assert generated["buyer_info"][0]["name"] == "Bob"
    assert generated["deliver_info"]["addr"] == "provcityareaRoad B"


def test_account_switch_to_logged_out_account_keeps_project_and_blocks_submit(monkeypatch):
    class _LoggedOutRequest:
        def get(self, url: str):
            raise RuntimeError("当前未登录")

    monkeypatch.setattr(settings.util, "main_request", _FakeRequest())
    monkeypatch.setattr(
        settings,
        "fetch_project_payload",
        lambda request, project_id: _project_payload(),
    )
    monkeypatch.setattr(
        settings,
        "_fetch_screens_by_date_with_fallback",
        lambda request, project_id, date_str: [],
    )
    next(settings.on_submit_ticket_id("123"))

    warnings = []
    monkeypatch.setattr(settings.util, "main_request", _LoggedOutRequest())
    monkeypatch.setattr(settings.gr, "Warning", lambda msg: warnings.append(msg))
    settings._invalidate_account_ticket_context()

    sync_updates = settings.sync_setting_tab_after_account_change()
    assert settings.project_id == 123
    assert len(settings.ticket_value) == 1
    assert sync_updates[0]["choices"] == []
    assert sync_updates[1]["choices"] == []
    assert settings.ticket_context_invalidated is True
    assert warnings

    # Submission must be blocked while account context is invalidated.
    assert (
        list(
            settings.on_submit_all(
                "https://show.bilibili.com/platform/detail.html?id=123",
                0,
                [0],
                "联系人甲",
                "13800138000",
                0,
            )
        )
        == []
    )

    # Even when ticket_value is empty for a loaded project, switching accounts must
    # still clear/refresh people_ui and address_ui rather than returning no-op updates.
    settings.ticket_value = []
    empty_ticket_sync = settings.sync_setting_tab_after_account_change()
    assert empty_ticket_sync[0]["choices"] == []
    assert empty_ticket_sync[0]["value"] == []
    assert empty_ticket_sync[1]["choices"] == []
    assert empty_ticket_sync[1]["value"] is None


def test_project_history_caches_url_and_restores_non_account_settings_on_select(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "TEMP_PATH", str(tmp_path))
    def _multi_ticket_payload():
        return {
            "id": 1008061,
            "name": "终末回响专场演出",
            "hotProject": True,
            "has_eticket": True,
            "sales_dates": [{"date": "2027-01-01"}, {"date": "2027-01-02"}],
            "start_time": 1798761600,
            "end_time": 1798848000,
            "screen_list": [
                {
                    "id": 1040947,
                    "name": "2027/1/1 12:00",
                    "project_id": 1008061,
                    "ticket_list": [
                        {
                            "desc": "A档",
                            "id": 977360,
                            "price": 98000,
                            "sale_start": "2026-12-20 12:00:00",
                        },
                        {
                            "desc": "S档",
                            "id": 977359,
                            "price": 128000,
                            "sale_start": "2026-12-20 12:00:00",
                        },
                    ],
                },
            ],
        }

    def _date_screens(_req, _pid, date_str):
        if date_str == "2027-01-02":
            return [
                {
                    "id": 1041093,
                    "name": "2027/1/2 12:00",
                    "project_id": 1008061,
                    "ticket_list": [
                        {
                            "desc": "A档",
                            "id": 978082,
                            "price": 98000,
                            "sale_start": "2026-12-20 12:00:00",
                        },
                        {
                            "desc": "S档",
                            "id": 978081,
                            "price": 128000,
                            "sale_start": "2026-12-20 12:00:00",
                        },
                    ],
                }
            ]
        return []

    class _AccountBRequest(_FakeRequest):
        def __init__(self):
            class _CM:
                def have_cookies(self):
                    return True

                def get_cookies_value(self, key):
                    return "2002" if key == "DedeUserID" else ""

                def get_cookies(self):
                    return [{"name": "DedeUserID", "value": "2002"}]

                def get_config_value(self, key, default=""):
                    return default

            self.cookieManager = _CM()

        def get_request_name(self):
            return "user-2002"

        def get(self, url: str):
            if "buyer/list" in url:
                return _JsonResponse(
                    {"data": {"list": [{"name": "AccountB-Buyer", "personal_id": "id-b"}]}}
                )
            if "addr/list" in url:
                return _JsonResponse(
                    {
                        "data": {
                            "addr_list": [
                                {
                                    "addr": "B Road",
                                    "area": "area",
                                    "city": "city",
                                    "id": 9,
                                    "name": "B Receiver",
                                    "phone": "13700002222",
                                    "prov": "prov",
                                }
                            ]
                        }
                    }
                )
            return super().get(url)

    monkeypatch.setattr(settings.util, "main_request", _FakeRequest())
    monkeypatch.setattr(
        settings,
        "fetch_project_payload",
        lambda request, project_id: _multi_ticket_payload(),
    )
    monkeypatch.setattr(
        settings,
        "_fetch_screens_by_date_with_fallback",
        lambda request, project_id, date_str: [],
    )
    monkeypatch.setattr(
        settings,
        "_fetch_date_screens_with_link_goods",
        _date_screens,
    )

    url = "https://show.bilibili.com/platform/detail.html?id=1008061"
    next(settings.on_submit_ticket_id(url))

    # History caches URL + activity name
    assert settings._get_last_project_url() == url
    choices = settings._get_project_history_choices()
    assert choices == [("终末回响专场演出（ID: 1008061）", "1008061")]

    # Simulate user saving non-account settings for this activity
    settings._upsert_project_history(
        1008061,
        selected_date="2027-01-02",
        selected_screen_id=1041093,
        selected_sku_id=978081,
        people_buyer_name="张三",
        people_buyer_phone="13811112222",
    )

    # Later under a different active account (Account B), selecting the activity from
    # dropdown restores URL, date, ticket tier, contact name & phone, while loading
    # Account B's buyers & addresses (NOT Account A's).
    monkeypatch.setattr(settings.util, "main_request", _AccountBRequest())
    restored = settings.on_select_project_history("1008061")

    assert restored[0]["value"] == url
    # Gradio Dropdown(type="index", allow_custom_value=False) expects the choice string as value
    # and preprocesses it to integer index 1 (S档, sku 978081) on 2027-01-02.
    assert restored[1]["value"] == settings.ticket_str_list[1]
    assert (
        settings.gr.Dropdown(
            choices=restored[1]["choices"],
            type="index",
            allow_custom_value=False,
        ).preprocess(restored[1]["value"])
        == 1
    )
    assert restored[2]["choices"] == ["AccountB-Buyer-id-b"]
    assert restored[2]["value"] == []
    assert restored[3]["choices"] == ["B Road-B Receiver-13700002222"]
    assert restored[3]["value"] is None
    assert restored[4]["visible"] is True
    assert restored[6]["value"] == "2027-01-02"
    assert restored[7]["value"] == "张三"
    assert restored[8]["value"] == "13811112222"
    assert restored[9]["value"] == "1008061"

    # Submitting with a different project's URL edited into ticket_id_ui must NOT overwrite
    # the loaded project's cached URL, and must keep selected_date synced with current_selected_date.
    settings.current_selected_date = "2027-01-02"
    next(
        settings.on_submit_all(
            "https://show.bilibili.com/platform/detail.html?id=999999",
            1,
            [0],
            "张三",
            "13811112222",
            0,
        )
    )
    saved_entry = settings._get_project_history_entry(1008061)
    assert saved_entry is not None
    assert saved_entry["url"] == url
    assert saved_entry["selected_date"] == "2027-01-02"
    assert saved_entry["selected_sku_id"] == 978081

    # Transient infoByDate failure during history restore must fall back to "全部日期"
    # instead of wiping the settings panel.
    def _failing_date_screens(_req, _pid, _date_str):
        raise RuntimeError("infoByDate temporary failure")

    monkeypatch.setattr(
        settings,
        "_fetch_date_screens_with_link_goods",
        _failing_date_screens,
    )
    fallback_restored = settings.on_select_project_history("1008061")
    assert fallback_restored[4]["visible"] is True
    assert fallback_restored[6]["value"] == "全部日期"
    assert len(fallback_restored[1]["choices"]) == 2

