from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import tyro

from util.request.exceptions import BiliConnectionError
from app_cmd.config.BuyConfig import BuyConfig
from task import buy as buy_module
from task.squat import (
    SQUAT_PREPARE_REFRESH_INTERVAL_SECONDS,
    SQUAT_PREPARE_TOKEN_TTL_SECONDS,
    SquatCandidate,
    SquatCheckError,
    SquatPrepareCache,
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


def test_squat_prepare_cache_refreshes_at_ttl_minus_1s_with_stagger_and_cooldown():
    assert SQUAT_PREPARE_TOKEN_TTL_SECONDS == 600.0
    assert SQUAT_PREPARE_REFRESH_INTERVAL_SECONDS == 599.0

    candidates = discover_squat_candidates(
        payload=_sample_project_payload(has_eticket=True),
        base_tickets_info=_sample_base_tickets_info(),
        tier_filter="S档",
    )[:2]
    now = {"t": 100.0}
    prepare_calls: list[tuple[int, float]] = []
    fail_mode = {"mode": None}

    def fake_prepare(candidate: SquatCandidate):
        prepare_calls.append((candidate.sku_id, now["t"]))
        if fail_mode["mode"] == "412":
            raise SquatRateLimitError(412, "rate limited")
        if fail_mode["mode"] == "conn":
            raise BiliConnectionError("h2 timeout")
        # Simulate 0.5s prepare RTT to prove expires_at is anchored BEFORE send.
        started = int(now["t"])
        now["t"] += 0.5
        token = f"tok-{candidate.sku_id}-{started}"
        return (token, {"errno": 0, "data": {"token": token, "ptoken": "pt"}}, object())

    cache = SquatPrepareCache(
        candidates=candidates,
        prepare_fn=fake_prepare,
        monotonic_fn=lambda: now["t"],
    )

    # First refresh warms candidate[0]; immediate second call is blocked by 1s stagger.
    assert cache.refresh_one_due() == candidates[0]
    assert now["t"] == 100.5
    entry0 = cache.get_valid(candidates[0])
    assert entry0 is not None
    assert entry0.prepared_at == 100.0
    assert entry0.expires_at == 699.0  # pre-send 100.0 + 599.0, NOT 699.5
    assert cache.refresh_one_due() is None
    assert cache.get_valid(candidates[1]) is None

    # After 1s gap from start (101.0), candidate[1] warms.
    now["t"] = 101.0
    assert cache.refresh_one_due() == candidates[1]
    assert cache.get_valid(candidates[1]) is not None

    # Just before 599s (100.0 + 598.9 = 698.9), candidate[0] is still valid & not refreshed.
    now["t"] = 698.9
    entry0 = cache.get_valid(candidates[0])
    assert entry0 is not None
    assert entry0.order_token == f"tok-{candidates[0].sku_id}-100"
    assert cache.refresh_one_due() is None

    # At exactly 599s (100.0 + 599.0 = 699.0), candidate[0] expires and refreshes.
    now["t"] = 699.0
    assert cache.get_valid(candidates[0]) is None
    assert cache.refresh_one_due() == candidates[0]
    refreshed0 = cache.get_valid(candidates[0])
    assert refreshed0 is not None
    assert refreshed0.order_token == f"tok-{candidates[0].sku_id}-699"

    # BiliConnectionError uses per-candidate 5s retry cooldown (NOT 30s auth/rate-limit).
    cache.invalidate_all()
    now["t"] = 800.0
    fail_mode["mode"] = "conn"
    assert cache.refresh_one_due() is None  # candidate[0] fails -> 5s cooldown
    now["t"] = 804.0
    assert cache.refresh_one_due() is None  # candidate[1] tried (not globally blocked)
    assert prepare_calls[-1][0] == candidates[1].sku_id
    fail_mode["mode"] = None
    now["t"] = 805.0
    assert cache.refresh_one_due() == candidates[0]  # 5s elapsed -> candidate[0] recovers

    # HTTP 412 rate limit applies a global 30s cooldown blocking ALL candidates.
    cache.invalidate_all()
    now["t"] = 900.0
    fail_mode["mode"] = "412"
    assert cache.refresh_one_due() is None  # candidate[0] hits 412 -> global 30s cooldown
    fail_mode["mode"] = None
    calls_before_cooldown = len(prepare_calls)
    now["t"] = 929.9
    assert cache.refresh_one_due() is None  # ALL candidates blocked until 930.0
    assert len(prepare_calls) == calls_before_cooldown
    now["t"] = 930.0
    assert cache.refresh_one_due() == candidates[0]
    assert cache.get_valid(candidates[0]) is not None


def test_wait_for_squat_candidate_refreshes_prepare_cache_only_on_empty_polls():
    candidates = discover_squat_candidates(
        payload=_sample_project_payload(has_eticket=True),
        base_tickets_info=_sample_base_tickets_info(),
        tier_filter="S档",
    )
    poll_count = {"n": 0}
    refresh_calls = {"n": 0}

    class _Checker:
        def check_available(self, cands):
            poll_count["n"] += 1
            if poll_count["n"] < 3:
                return []
            return [cands[0]]

    events = list(
        wait_for_squat_candidate(
            checker=_Checker(),  # type: ignore[arg-type]
            candidates=candidates,
            interval_ms=100,
            refresh_prepare_cache=lambda: refresh_calls.__setitem__(
                "n", refresh_calls["n"] + 1
            ),
            sleep_fn=lambda _s: None,
            monotonic_fn=lambda: 100.0,
        )
    )
    assert refresh_calls["n"] == 2
    assert events[-1][0] == "found"
    assert events[-1][2] == candidates[0]


def test_buy_stream_squat_mode_uses_prewarmed_prepare_cache_and_falls_back_on_100050(
    monkeypatch,
):
    base_tickets = _sample_base_tickets_info()
    prepare_calls: list[dict] = []
    create_calls: list[dict] = []
    poll_round = {"value": 0}
    fake_now = {"t": 1000.0}

    class _FakeBiliRequest:
        def __init__(self, **_kwargs):
            self._handler = None

        def set_100001_handler(self, handler):
            self._handler = handler

        def handle_100001(self, _err):
            return False

        def prewarm_h2_connection(self, _url):
            pass

        def current_proxy_status(self):
            return "直连"

        def proxy_pool_status(self):
            return "直连"

        def get_user_agent(self):
            return "Mozilla/5.0 test"

        def post(self, url, data=None, isJson=False):
            if "/api/ticket/order/prepare" in url:
                prepare_calls.append(dict(data or {}))
                idx = len(prepare_calls)
                sku = (data or {}).get("sku_id")
                return SimpleNamespace(
                    status_code=200,
                    json=lambda idx=idx, sku=sku: {
                        "errno": 0,
                        "data": {"token": f"tok-{sku}-{idx}", "ptoken": f"pt-{idx}"},
                    },
                )
            if "/api/ticket/order/createV2" in url:
                create_calls.append(dict(data or {}))
                call_num = len(create_calls)
                if call_num == 1:
                    # First refund hit uses cached token and hits 100009 (sold out).
                    # Cache entry must stay valid for remaining TTL.
                    return SimpleNamespace(
                        status_code=200,
                        json=lambda: {"errno": 100009, "msg": "库存不足", "data": {}},
                    )
                if call_num == 2:
                    # Second refund hit reuses the same cached token and gets 100050.
                    # Must invalidate cache and immediately run ONE live prepare + createV2.
                    return SimpleNamespace(
                        status_code=200,
                        json=lambda: {
                            "errno": 100050,
                            "msg": "当前页面已失效",
                            "data": {},
                        },
                    )
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"errno": 0, "data": {"orderId": 777666}},
                )
            raise AssertionError(f"unexpected url: {url}")

    class _FakeSquatChecker:
        def __init__(self, **_kwargs):
            pass

        def rotate_proxy(self):
            return None

        def close(self):
            pass

        def check_available(self, candidates):
            poll_round["value"] += 1
            if poll_round["value"] == 1:
                # Empty poll #1: triggers background prepare warm-up for candidates[0].
                fake_now["t"] += 2.0
                return []
            # Polls #2 and #3: candidates[0] has refund stock!
            fake_now["t"] += 2.0
            return [candidates[0]]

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
    monkeypatch.setattr(buy_module.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(buy_module.time, "sleep", lambda _s: None)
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

    config = BuyConfig(
        tickets_info=json.dumps(base_tickets),
        use_local_time=True,
        interval=100,
        auto_open_payment_url=False,
        show_qrcode=False,
        squat_mode=True,
        squat_tier_filter="S档",
        squat_interval_ms=100,
    )

    events = list(buy_module.buy_stream(config))

    # Only 2 prepare calls total:
    #   #1 = background pre-warm during empty poll #1
    #   #2 = immediate live fallback after createV2 returned 100050
    # Both refund detections skipped prepare on entry!
    assert len(prepare_calls) == 2
    assert [c["sku_id"] for c in prepare_calls] == [977359, 977359]

    # 3 createV2 calls:
    #   #1 used cached tok-977359-1 -> 100009 (cache preserved)
    #   #2 reused cached tok-977359-1 -> 100050 (invalidated + live fallback)
    #   #3 used fresh live tok-977359-2 -> 0 (succeeded!)
    assert [c["token"] for c in create_calls] == [
        "tok-977359-1",
        "tok-977359-1",
        "tok-977359-2",
    ]
    assert any(event.state.status == "succeeded" for event in events)


def test_buy_stream_squat_mode_caps_100050_fallback_to_one_and_invalidates_all_on_100001(
    monkeypatch,
):
    base_tickets = _sample_base_tickets_info()
    prepare_calls: list[dict] = []
    create_calls: list[dict] = []
    poll_round = {"value": 0}
    fake_now = {"t": 2000.0}

    class _FakeBiliRequest:
        def __init__(self, **_kwargs):
            self._handler = None

        def set_100001_handler(self, handler):
            self._handler = handler

        def handle_100001(self, err):
            if err == 100001 and self._handler is not None:
                self._handler()
                return True
            return False

        def prewarm_h2_connection(self, _url):
            pass

        def current_proxy_status(self):
            return "直连"

        def proxy_pool_status(self):
            return "直连"

        def get_user_agent(self):
            return "Mozilla/5.0 test"

        def post(self, url, data=None, isJson=False):
            if "/api/ticket/order/prepare" in url:
                prepare_calls.append(dict(data or {}))
                idx = len(prepare_calls)
                sku = (data or {}).get("sku_id")
                return SimpleNamespace(
                    status_code=200,
                    json=lambda idx=idx, sku=sku: {
                        "errno": 0,
                        "data": {"token": f"tok-{sku}-{idx}", "ptoken": f"pt-{idx}"},
                    },
                )
            if "/api/ticket/order/createV2" in url:
                create_calls.append(dict(data or {}))
                call_num = len(create_calls)
                if call_num in (1, 2):
                    # Call #1 (cached) AND Call #2 (single live fallback) BOTH get 100050.
                    # Must exit back to polling after ONE live fallback (no loop).
                    return SimpleNamespace(
                        status_code=200,
                        json=lambda: {"errno": 100050, "msg": "页面已失效", "data": {}},
                    )
                if call_num == 3:
                    # Trigger 100001 on candidate[1] -> invalidates ALL cached entries.
                    return SimpleNamespace(
                        status_code=200,
                        json=lambda: {"errno": 100001, "msg": "暂无可售票", "data": {}},
                    )
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"errno": 0, "data": {"orderId": 888999}},
                )
            raise AssertionError(f"unexpected url: {url}")

    class _FakeSquatChecker:
        def __init__(self, **_kwargs):
            pass

        def rotate_proxy(self):
            return None

        def close(self):
            pass

        def check_available(self, candidates):
            poll_round["value"] += 1
            fake_now["t"] += 2.0
            if poll_round["value"] in (1, 2, 3):
                # Warm all 3 S-tier candidates (977359, 978081, 978099) on empty polls #1-#3.
                return []
            if poll_round["value"] == 4:
                # Hit candidates[0]: cached 100050 -> single live fallback 100050 -> returns to poll #5!
                return [candidates[0]]
            if poll_round["value"] == 5:
                # Hit candidates[1]: uses cached entry #2 -> returns 100001 (invalidates all) -> poll #6!
                return [candidates[1]]
            # Poll #6: hit previously untouched cached candidates[2] (978099);
            # because 100001 invalidated all, must run live prepare instead of serving tok-978099-3!
            return [candidates[2]]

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
    monkeypatch.setattr(buy_module.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(buy_module.time, "sleep", lambda _s: None)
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

    config = BuyConfig(
        tickets_info=json.dumps(base_tickets),
        use_local_time=True,
        interval=100,
        auto_open_payment_url=False,
        show_qrcode=False,
        squat_mode=True,
        squat_tier_filter="S档",
        squat_interval_ms=100,
        create_retry_limit=1,
    )

    events = list(buy_module.buy_stream(config))

    # Prepare calls:
    #   #1 = background warm candidates[0] (977359)
    #   #2 = background warm candidates[1] (978081)
    #   #3 = background warm candidates[2] (978099)
    #   #4 = single live fallback for candidates[0] after cached 100050 (capped at 1!)
    #   #5 = live prepare for untouched candidates[2] on poll #6 after 100001 cleared cache
    assert [c["sku_id"] for c in prepare_calls] == [977359, 978081, 978099, 977359, 978099]
    assert [c["token"] for c in create_calls] == [
        "tok-977359-1",  # cached hit -> 100050
        "tok-977359-4",  # single live fallback -> 100050 (exits to poll #5)
        "tok-978081-2",  # cached hit on cand[1] -> 100001 (invalidates all, incl. cand[2])
        "tok-978099-5",  # live prepare for cand[2] (proves tok-978099-3 was evicted) -> 0
    ]
    assert any(event.state.status == "succeeded" for event in events)


