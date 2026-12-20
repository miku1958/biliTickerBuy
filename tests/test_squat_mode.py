from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import tyro

from app_cmd.config.BuyConfig import BuyConfig
from task import buy as buy_module
from task.squat import (
    SquatCandidate,
    SquatCheckError,
    SquatRateLimitError,
    SquatStockChecker,
    _resolve_squat_proxy_list,
    apply_candidate_to_tickets_info,
    discover_squat_candidates,
    find_available_in_getv2,
    wait_for_squat_candidate,
)


def _sample_project_payload(*, has_eticket: bool = True) -> dict:
    return {
        "id": 1008061,
        "name": "终末回响专场演出",
        "hotProject": True,
        "has_eticket": has_eticket,
        "screen_list": [
            {
                "id": 1040947,
                "name": "2027/1/1 12:00",
                "express_fee": 1500,
                "ticket_list": [
                    {"id": 977359, "desc": "S档", "price": 128000},
                    {"id": 977360, "desc": "A档", "price": 98000},
                ],
            },
            {
                "id": 1041093,
                "name": "2027/1/1 19:30",
                "express_fee": 1500,
                "ticket_list": [
                    {"id": 978081, "desc": "S档", "price": 128000},
                    {"id": 978082, "desc": "A档", "price": 98000},
                ],
            },
            {
                "id": 1041091,
                "name": "2027/1/2 12:00",
                "express_fee": 1500,
                "ticket_list": [
                    {"id": 978099, "desc": "S档", "price": 138000},
                ],
            },
        ],
    }


def _sample_base_tickets_info(*, count: int = 1) -> dict:
    return {
        "project_id": 1008061,
        "screen_id": 1040947,
        "sku_id": 977359,
        "count": count,
        "order_type": 1,
        "pay_money": 128000 * count,
        "detail": "终末回响专场演出 - 2027/1/1 12:00 - S档",
        "is_hot_project": True,
        "buyer_info": [{"id": 1, "name": "Alice"}],
        "deliver_info": {"name": "Alice", "tel": "13800000000"},
        "cookies": [{"name": "SESSDATA", "value": "fake"}],
    }


def test_discover_candidates_infers_base_tier_across_all_screens():
    candidates = discover_squat_candidates(
        payload=_sample_project_payload(has_eticket=True),
        base_tickets_info=_sample_base_tickets_info(count=2),
        tier_filter="",
    )

    assert [(c.screen_id, c.sku_id, c.pay_money) for c in candidates] == [
        (1040947, 977359, 256000),
        (1041093, 978081, 256000),
        (1041091, 978099, 276000),
    ]


def test_discover_candidates_includes_express_fee_and_preserves_zero_price_free_tickets():
    payload = _sample_project_payload(has_eticket=False)
    payload["screen_list"][0]["ticket_list"].append(
        {"id": 977361, "desc": "免费票", "price": 0}
    )

    paid = discover_squat_candidates(
        payload=payload,
        base_tickets_info=_sample_base_tickets_info(count=1),
        tier_filter="S档",
    )
    assert [c.pay_money for c in paid] == [129500, 129500, 139500]

    free_physical = discover_squat_candidates(
        payload=payload,
        base_tickets_info=_sample_base_tickets_info(count=2),
        tier_filter="免费票",
    )
    assert [(c.unit_price, c.pay_money) for c in free_physical] == [(1500, 3000)]

    eticket_payload = _sample_project_payload(has_eticket=True)
    eticket_payload["screen_list"][0]["ticket_list"].append(
        {"id": 977361, "desc": "免费票", "price": 0}
    )
    free_eticket = discover_squat_candidates(
        payload=eticket_payload,
        base_tickets_info=_sample_base_tickets_info(count=1),
        tier_filter="免费票",
    )
    assert [(c.unit_price, c.pay_money) for c in free_eticket] == [(0, 0)]


def test_discover_candidates_supports_multi_keyword_wildcard_and_rejects_unmatched():
    payload = _sample_project_payload()
    base = _sample_base_tickets_info()

    multi = discover_squat_candidates(
        payload=payload, base_tickets_info=base, tier_filter="S档，A档"
    )
    assert len(multi) == 5

    wildcard = discover_squat_candidates(
        payload=payload, base_tickets_info=base, tier_filter="*"
    )
    assert len(wildcard) == 5

    with pytest.raises(ValueError, match="未匹配到任何场次"):
        discover_squat_candidates(
            payload=payload, base_tickets_info=base, tier_filter="VIP档"
        )


def test_apply_candidate_switches_screen_sku_and_token_payload_in_memory():
    tickets_info = _sample_base_tickets_info(count=1)
    tickets_info["_prepare_buyer_info"] = [{"id": 1, "name": "Alice"}]
    tickets_info["buyer_info"] = json.dumps(tickets_info["buyer_info"])
    candidate = SquatCandidate(
        project_id=1008061,
        screen_id=1041091,
        sku_id=978099,
        screen_name="2027/1/2 12:00",
        desc="S档",
        unit_price=138000,
        pay_money=138000,
        detail="终末回响专场演出 - 2027/1/2 12:00 - S档 (¥1380)",
    )

    token_payload = apply_candidate_to_tickets_info(tickets_info, candidate)

    assert tickets_info["screen_id"] == 1041091
    assert tickets_info["sku_id"] == 978099
    assert tickets_info["pay_money"] == 138000
    assert tickets_info["detail"] == candidate.detail
    assert token_payload["screen_id"] == 1041091
    assert token_payload["sku_id"] == 978099
    assert token_payload["buyer_info"] == [{"id": 1, "name": "Alice"}]


class _FakeHttpResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler

    def post(self, url, json=None, headers=None, timeout=None):
        return self._handler("POST", url, json, headers, timeout)

    def get(self, url, params=None, headers=None, timeout=None):
        return self._handler("GET", url, params, headers, timeout)

    def close(self):
        pass


def test_stock_checker_detects_available_and_handles_partial_errors():
    candidates = discover_squat_candidates(
        payload=_sample_project_payload(),
        base_tickets_info=_sample_base_tickets_info(),
        tier_filter="S档",
    )

    def handler(method, _url, payload, headers, _timeout):
        assert method == "POST"
        assert "Cookie" not in headers
        sku_id = payload["skuId"]
        if sku_id == 977359:
            return _FakeHttpResponse(500, {})
        if sku_id == 978081:
            return _FakeHttpResponse(
                200,
                {"errno": 0, "data": {"hasStock": True, "stockStatus": 3}},
            )
        return _FakeHttpResponse(
            200,
            {"errno": 0, "data": {"hasStock": False, "stockStatus": 2}},
        )

    with SquatStockChecker(
        project_id=1008061,
        source="stock_check",
        session=_FakeSession(handler),  # type: ignore[arg-type]
    ) as checker:
        available = checker.check_available(candidates)

    assert [c.sku_id for c in available] == [978081]


def test_stock_checker_raises_rate_limit_and_all_failed_errors():
    candidates = discover_squat_candidates(
        payload=_sample_project_payload(),
        base_tickets_info=_sample_base_tickets_info(),
        tier_filter="S档",
    )

    with SquatStockChecker(
        project_id=1008061,
        source="stock_check",
        session=_FakeSession(lambda *_args: _FakeHttpResponse(412, {})),  # type: ignore[arg-type]
    ) as checker:
        with pytest.raises(SquatRateLimitError):
            checker.check_available(candidates)

    with SquatStockChecker(
        project_id=1008061,
        source="stock_check",
        session=_FakeSession(lambda *_args: _FakeHttpResponse(502, {})),  # type: ignore[arg-type]
    ) as checker:
        with pytest.raises(SquatCheckError):
            checker.check_available(candidates)


def test_stock_checker_session_trust_env_cookie_blocking_and_proxy_priority():
    assert _resolve_squat_proxy_list("http://p1:8080,none") == [
        "http://p1:8080",
        None,
    ]
    assert _resolve_squat_proxy_list("none,http://p1:8080") == [
        None,
        "http://p1:8080",
    ]

    with SquatStockChecker(
        project_id=1008061,
        proxy_string="http://p1:8080,http://alice:supersecret@p2:8080,none",
    ) as checker:
        session = checker._get_session()
        assert session.trust_env is False
        assert session.proxies == {
            "http": "http://p1:8080",
            "https": "http://p1:8080",
        }
        assert session.cookies.get_policy().allowed_domains() == ()
        rotated_auth = checker.rotate_proxy()
        assert rotated_auth is not None
        assert "supersecret" not in rotated_auth
        assert "p2:8080" in rotated_auth
        rotated_direct = checker.rotate_proxy()
        assert rotated_direct == "直连"
        assert session.proxies == {}


def test_find_available_in_getv2_recognizes_clickable_num_and_sale_flag():
    payload_spec = _sample_project_payload()
    payload_spec["screen_list"].append(
        {
            "id": 1041094,
            "name": "2027/1/2 19:30",
            "express_fee": 0,
            "ticket_list": [{"id": 978111, "desc": "S档", "price": 128000}],
        }
    )
    candidates = discover_squat_candidates(
        payload=payload_spec,
        base_tickets_info=_sample_base_tickets_info(),
        tier_filter="S档",
    )
    payload = {
        "errno": 0,
        "data": {
            "screen_list": [
                {
                    "id": 1040947,
                    "ticket_list": [
                        {
                            "id": 977359,
                            "clickable": False,
                            "num": 0,
                            "sale_flag_number": 4,
                        }
                    ],
                },
                {
                    "id": 1041093,
                    "ticket_list": [
                        {
                            "id": 978081,
                            "clickable": True,
                            "num": 0,
                            "sale_flag_number": 4,
                        }
                    ],
                },
                {
                    "id": 1041091,
                    "ticket_list": [
                        {
                            "id": 978099,
                            "clickable": False,
                            "num": 1,
                            "sale_flag_number": 4,
                        }
                    ],
                },
                {
                    "id": 1041094,
                    "ticket_list": [
                        {
                            "id": 978111,
                            "clickable": False,
                            "num": 0,
                            "sale_flag_number": 2,
                        }
                    ],
                },
            ]
        },
    }

    available = find_available_in_getv2(payload, candidates)
    assert [c.sku_id for c in available] == [978081, 978099, 978111]


def test_wait_for_squat_candidate_backs_off_rotates_proxy_and_avoids_starvation():
    candidates = discover_squat_candidates(
        payload=_sample_project_payload(),
        base_tickets_info=_sample_base_tickets_info(),
        tier_filter="S档",
    )
    calls = {"count": 0}
    rewarms = {"count": 0}
    rotations = {"count": 0}
    sleeps: list[float] = []
    now = {"value": 0.0}

    def fake_monotonic() -> float:
        return now["value"]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now["value"] += seconds

    class _StubChecker:
        def rotate_proxy(self):
            rotations["count"] += 1
            return "http://backup:8080"

        def check_available(self, cands):
            calls["count"] += 1
            if calls["count"] == 1:
                raise SquatRateLimitError(412)
            if calls["count"] == 2:
                now["value"] += 31.0
                return []
            # Both cands[0] and cands[1] report stock; avoid_key targets cands[0].
            return [cands[0], cands[1]]

    events = list(
        wait_for_squat_candidate(
            checker=_StubChecker(),  # type: ignore[arg-type]
            candidates=candidates,
            interval_ms=1000,
            avoid_key=(candidates[0].screen_id, candidates[0].sku_id),
            prewarm_connection=lambda: rewarms.__setitem__("count", rewarms["count"] + 1),
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
        )
    )

    assert any("HTTP 412" in (msg or "") for kind, msg, _ in events if kind == "status")
    assert any("蹲回流票监控中" in (msg or "") for kind, msg, _ in events if kind == "status")
    assert events[-1][0] == "found"
    # After an empty poll cleared avoid_key, cands[0] is valid again on poll 3.
    assert events[-1][2] == candidates[0]
    assert rewarms["count"] == 1
    assert rotations["count"] == 1
    assert sleeps[0] == 2.0

    # Immediate re-entry after failure on cands[0] with [cands[0], cands[1]] picks cands[1] directly.
    class _BothAvailableChecker:
        def rotate_proxy(self):
            return None

        def check_available(self, cands):
            return [cands[0], cands[1]]

    immediate_sleeps: list[float] = []
    immediate = list(
        wait_for_squat_candidate(
            checker=_BothAvailableChecker(),  # type: ignore[arg-type]
            candidates=candidates,
            interval_ms=1000,
            avoid_key=(candidates[0].screen_id, candidates[0].sku_id),
            sleep_fn=immediate_sleeps.append,
            monotonic_fn=lambda: 0.0,
        )
    )
    assert immediate[-1] == ("found", None, candidates[1])
    assert immediate_sleeps == []

    # Immediate re-entry when ONLY the just-failed SKU reports stock paces by interval_ms.
    class _OnlyFailedAvailableChecker:
        def __init__(self):
            self.calls = 0

        def rotate_proxy(self):
            return None

        def check_available(self, cands):
            self.calls += 1
            return [cands[0]]

    paced_sleeps: list[float] = []
    paced_checker = _OnlyFailedAvailableChecker()
    paced = list(
        wait_for_squat_candidate(
            checker=paced_checker,  # type: ignore[arg-type]
            candidates=candidates,
            interval_ms=750,
            avoid_key=(candidates[0].screen_id, candidates[0].sku_id),
            sleep_fn=paced_sleeps.append,
            monotonic_fn=lambda: 0.0,
        )
    )
    assert paced_checker.calls == 2
    assert paced_sleeps == [0.75]
    assert paced[-1] == ("found", None, candidates[0])


def _assemble_buy_config(argv: list[str]) -> BuyConfig:
    import main as main_module

    normalized = main_module._normalize_argv(argv)
    command = tyro.cli(main_module.CliCommand, args=normalized)
    assert isinstance(command, BuyConfig)
    return command.merge_env(main_module._explicit_cli_flags(normalized))


def test_squat_cli_env_precedence_and_roundtrip(monkeypatch):
    monkeypatch.setenv("BTB_SQUAT_MODE", "true")
    monkeypatch.setenv("BTB_SQUAT_TIER_FILTER", "S档")
    monkeypatch.setenv("BTB_SQUAT_INTERVAL_MS", "500")
    monkeypatch.setenv("BTB_SQUAT_SOURCE", "getv2")

    env_only = _assemble_buy_config(["buy"])
    assert env_only.squat_mode is True
    assert env_only.squat_tier_filter == "S档"
    assert env_only.squat_interval_ms == 500
    assert env_only.squat_source == "getv2"

    # Explicit CLI overrides env (including --no-squat-mode and empty --squat-tier-filter "").
    cli_override = _assemble_buy_config(
        [
            "buy",
            "--no-squat-mode",
            "--squat-tier-filter",
            "",
            "--squat-interval-ms",
            "50",
            "--squat-source",
            "invalid-source",
        ]
    )
    assert cli_override.squat_mode is False
    assert cli_override.squat_tier_filter == ""
    assert cli_override.squat_interval_ms == 100  # clamped to MIN_SQUAT_INTERVAL_MS
    assert cli_override.squat_source == "stock_check"  # normalized fallback

    # Round-trip to_cli_args -> tyro.cli preserves explicit empty filter even when env is set.
    roundtripped = _assemble_buy_config(["buy", *cli_override.to_cli_args()])
    assert roundtripped.squat_mode is False
    assert roundtripped.squat_tier_filter == ""
    assert roundtripped.squat_interval_ms == 100
    assert roundtripped.squat_source == "stock_check"


def test_buy_stream_squat_mode_bails_out_immediately_on_100009_and_reuses_checker(
    monkeypatch,
):
    base_tickets = _sample_base_tickets_info(count=1)
    prepare_calls: list[dict] = []
    create_calls: list[dict] = []
    checker_instances: list[object] = []
    checker_closed = {"count": 0}
    poll_round = {"value": 0}

    class _FakeBiliRequest:
        def __init__(self, **_kwargs):
            pass

        def set_100001_handler(self, _handler):
            pass

        def handle_100001(self, _err):
            pass

        def prewarm_h2_connection(self, _url):
            pass

        def current_proxy_status(self):
            return "直连"

        def proxy_pool_status(self):
            return "直连"

        def get_user_agent(self):
            return "FakeUA/1.0"

        def post(self, url, data=None, isJson=False):
            if "/order/prepare" in url:
                prepare_calls.append(dict(data))
                return SimpleNamespace(
                    json=lambda: {
                        "errno": 0,
                        "data": {"token": "tok-123", "ptoken": "ptok-123"},
                    }
                )
            if "/order/createV2" in url:
                create_calls.append(dict(data))
                if data["sku_id"] == 978081:
                    return SimpleNamespace(
                        json=lambda: {"errno": 100009, "msg": "库存不足"}
                    )
                return SimpleNamespace(
                    json=lambda: {"errno": 0, "data": {"orderId": 999888}}
                )
            raise AssertionError(f"unexpected url: {url}")

    class _FakeSquatChecker:
        def __init__(self, **_kwargs):
            checker_instances.append(self)

        def rotate_proxy(self):
            return None

        def close(self):
            checker_closed["count"] += 1

        def check_available(self, candidates):
            poll_round["value"] += 1
            if poll_round["value"] == 1:
                # Both 978081 and 978099 have stock; 978081 is tried first and returns 100009.
                return [candidates[1], candidates[2]]
            # Next poll still sees both; avoid_key ensures 978099 is immediately chosen.
            return [candidates[1], candidates[2]]

    class _FakeNotifierManager:
        @classmethod
        def create_from_config(cls, **_kwargs):
            return cls()

        def start_all(self):
            pass

        def join_all(self, timeout=None):
            pass

        def send_all_sync(self, **_kwargs):
            return {"ok": True}

    monkeypatch.setattr(buy_module, "BiliRequest", _FakeBiliRequest)
    monkeypatch.setattr(
        buy_module,
        "fetch_project_payload",
        lambda **_kwargs: _sample_project_payload(has_eticket=True),
    )
    monkeypatch.setattr(buy_module, "SquatStockChecker", _FakeSquatChecker)
    monkeypatch.setattr(buy_module, "NotifierManager", _FakeNotifierManager)
    monkeypatch.setattr(buy_module, "_precheck_notifiers", lambda _cfg: None)
    monkeypatch.setattr(
        buy_module,
        "build_payment_result_with_fallback",
        lambda _req, oid: (
            {
                "order_id": oid,
                "order_detail_url": f"https://show.bilibili.com/platform/orderDetail.html?order_id={oid}",
                "payment_code_url": "",
                "payment_qr_url": "",
            },
            None,
        ),
    )

    # Use default create_retry_limit (10) to prove 100009 breaks after 1 attempt, not 10!
    config = BuyConfig(
        tickets_info=json.dumps(base_tickets),
        use_local_time=True,
        interval=1000,
        auto_open_payment_url=False,
        show_qrcode=False,
        squat_mode=True,
        squat_tier_filter="S档",
        squat_interval_ms=100,
    )

    events = list(buy_module.buy_stream(config))

    assert len(checker_instances) == 1
    assert checker_closed["count"] == 1
    assert [c["sku_id"] for c in prepare_calls] == [978081, 978099]
    assert [c["screen_id"] for c in prepare_calls] == [1041093, 1041091]
    assert [c["sku_id"] for c in create_calls] == [978081, 978099]
    assert [c["pay_money"] for c in create_calls] == [128000, 138000]
    assert any(event.state.status == "succeeded" for event in events)


def test_buy_stream_squat_mode_reports_invalid_tier_filter_and_exits(monkeypatch):
    class _FakeBiliRequest:
        def __init__(self, **_kwargs):
            pass

        def set_100001_handler(self, _handler):
            pass

        def prewarm_h2_connection(self, _url):
            pass

        def current_proxy_status(self):
            return "直连"

        def proxy_pool_status(self):
            return "直连"

    monkeypatch.setattr(buy_module, "BiliRequest", _FakeBiliRequest)
    monkeypatch.setattr(
        buy_module,
        "fetch_project_payload",
        lambda **_kwargs: _sample_project_payload(has_eticket=True),
    )
    monkeypatch.setattr(buy_module, "_precheck_notifiers", lambda _cfg: None)

    config = BuyConfig(
        tickets_info=json.dumps(_sample_base_tickets_info()),
        use_local_time=True,
        squat_mode=True,
        squat_tier_filter="不存在档位",
    )

    events = list(buy_module.buy_stream(config))
    assert events[-1].kind == "error"
    assert events[-1].state.status == "failed"
    assert events[-1].state.stage == "蹲票配置无效"

