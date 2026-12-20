from __future__ import annotations

import http.cookiejar
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import requests
from loguru import logger
from requests.adapters import HTTPAdapter

from app_cmd.config.ConfigBasic import (
    MIN_SQUAT_INTERVAL_MS,
    normalize_squat_source,
)
from task.buy_helpers import build_token_payload
from util.proxy.ProxyManager import ProxyManager

STOCK_CHECK_URL = "https://show.bilibili.com/api/ticket/stock/check"
PROJECT_GET_V2_URL = "https://show.bilibili.com/api/ticket/project/getV2"
SQUAT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/133.0.0.0 Safari/537.36"
)
WILDCARD_TIER_FILTERS = {"*", "all", "全部"}
SQUAT_SOLD_OUT_RETRY_BREAK_CODES = frozenset({100009, 100016, 100017, 100039})
SQUAT_REWARM_INTERVAL_SECONDS = 30.0
SQUAT_HEARTBEAT_INTERVAL_SECONDS = 30.0
SQUAT_MAX_BACKOFF_SECONDS = 30.0


class SquatCheckError(RuntimeError):
    """Raised when a squat stock check fails."""


class SquatRateLimitError(SquatCheckError):
    """Raised when Bilibili returns HTTP 412 or 429 during stock polling."""

    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code = status_code
        super().__init__(message or f"库存检测触发限流 HTTP {status_code}")


@dataclass(frozen=True)
class SquatCandidate:
    project_id: int
    screen_id: int
    sku_id: int
    screen_name: str
    desc: str
    unit_price: int
    pay_money: int
    detail: str


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_filter_keywords(tier_filter: str) -> list[str]:
    normalized = tier_filter.replace("，", ",")
    return [part.strip().lower() for part in normalized.split(",") if part.strip()]


def _format_candidate_detail(
    project_name: str,
    screen_name: str,
    desc: str,
    unit_price: int,
) -> str:
    price_text = f"¥{unit_price / 100:.2f}".rstrip("0").rstrip(".")
    parts = [part for part in (project_name, screen_name, desc) if part]
    base = " - ".join(parts) if parts else f"{screen_name}/{desc}"
    return f"{base} ({price_text})" if unit_price > 0 else base


def _fallback_base_candidate(base_tickets_info: dict[str, Any]) -> SquatCandidate:
    count = max(1, _safe_int(base_tickets_info.get("count"), 1))
    pay_money = max(0, _safe_int(base_tickets_info.get("pay_money"), 0))
    unit_price = pay_money // count if count > 0 else pay_money
    screen_id = _safe_int(base_tickets_info.get("screen_id"))
    sku_id = _safe_int(base_tickets_info.get("sku_id"))
    detail = str(base_tickets_info.get("detail") or f"{screen_id}/{sku_id}").strip()
    return SquatCandidate(
        project_id=_safe_int(base_tickets_info.get("project_id")),
        screen_id=screen_id,
        sku_id=sku_id,
        screen_name=str(screen_id),
        desc="",
        unit_price=unit_price,
        pay_money=pay_money,
        detail=detail,
    )


def discover_squat_candidates(
    *,
    payload: dict[str, Any],
    base_tickets_info: dict[str, Any],
    tier_filter: str = "",
) -> list[SquatCandidate]:
    """Expand one project's screens into candidate SKUs matching the requested tier."""
    project_id = _safe_int(base_tickets_info.get("project_id"))
    base_sku_id = _safe_int(base_tickets_info.get("sku_id"))
    count = max(1, _safe_int(base_tickets_info.get("count"), 1))
    base_pay_money = max(0, _safe_int(base_tickets_info.get("pay_money"), 0))

    raw_screens = payload.get("screen_list")
    if not isinstance(raw_screens, list) or not raw_screens:
        logger.warning("蹲回流票候选发现：项目详情缺少 screen_list，回退为仅监控原配置单一场次")
        return [_fallback_base_candidate(base_tickets_info)]

    project_name = str(payload.get("name") or "").strip()
    has_eticket = bool(payload.get("has_eticket", True))
    stripped_filter = str(tier_filter or "").strip()
    filter_lower = stripped_filter.lower()
    match_all = filter_lower in WILDCARD_TIER_FILTERS
    explicit_keywords = (
        [] if (not stripped_filter or match_all) else _parse_filter_keywords(stripped_filter)
    )

    inferred_desc_lower: str | None = None
    if not stripped_filter:
        for screen in raw_screens:
            if not isinstance(screen, dict):
                continue
            for ticket in screen.get("ticket_list") or []:
                if not isinstance(ticket, dict):
                    continue
                if _safe_int(ticket.get("id")) == base_sku_id:
                    desc_value = str(ticket.get("desc") or "").strip()
                    if desc_value:
                        inferred_desc_lower = desc_value.lower()
                    break
            if inferred_desc_lower is not None:
                break

    candidates: list[SquatCandidate] = []
    available_descs: list[str] = []
    seen_keys: set[tuple[int, int]] = set()

    for screen in raw_screens:
        if not isinstance(screen, dict):
            continue
        screen_id = _safe_int(screen.get("id"))
        if screen_id <= 0:
            continue
        screen_name = str(screen.get("name") or screen_id).strip()
        express_fee = 0 if has_eticket else max(_safe_int(screen.get("express_fee"), 0), 0)
        for ticket in screen.get("ticket_list") or []:
            if not isinstance(ticket, dict):
                continue
            sku_id = _safe_int(ticket.get("id"))
            if sku_id <= 0:
                continue
            desc = str(ticket.get("desc") or "").strip()
            if desc and desc not in available_descs:
                available_descs.append(desc)
            desc_lower = desc.lower()

            if match_all:
                matched = True
            elif explicit_keywords:
                matched = any(keyword in desc_lower for keyword in explicit_keywords)
            elif inferred_desc_lower is not None:
                matched = desc_lower == inferred_desc_lower
            else:
                matched = sku_id == base_sku_id

            if not matched:
                continue

            key = (screen_id, sku_id)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            raw_price = _safe_int(ticket.get("price"), -1)
            if raw_price >= 0:
                unit_price = raw_price + express_fee
                pay_money = unit_price * count
            else:
                unit_price = 0
                pay_money = base_pay_money
            detail = _format_candidate_detail(
                project_name=project_name,
                screen_name=str(ticket.get("screen_name") or screen_name).strip(),
                desc=desc,
                unit_price=unit_price,
            )
            candidates.append(
                SquatCandidate(
                    project_id=project_id,
                    screen_id=screen_id,
                    sku_id=sku_id,
                    screen_name=str(ticket.get("screen_name") or screen_name).strip(),
                    desc=desc,
                    unit_price=unit_price,
                    pay_money=pay_money,
                    detail=detail,
                )
            )

    if candidates:
        return candidates

    if explicit_keywords:
        tiers_text = "、".join(available_descs) if available_descs else "无可用票档"
        raise ValueError(
            f"蹲回流票档位过滤 '{stripped_filter}' 未匹配到任何场次；当前项目可选档位：{tiers_text}"
        )

    logger.warning(
        "蹲回流票候选发现：未能在项目详情中反推原 SKU({}) 对应档位，回退为仅监控原配置单一场次",
        base_sku_id,
    )
    return [_fallback_base_candidate(base_tickets_info)]


def apply_candidate_to_tickets_info(
    tickets_info: dict[str, Any],
    candidate: SquatCandidate,
) -> dict[str, Any]:
    """Switch target screen/SKU in-memory and rebuild order/prepare token payload."""
    tickets_info["screen_id"] = candidate.screen_id
    tickets_info["sku_id"] = candidate.sku_id
    tickets_info["pay_money"] = candidate.pay_money
    tickets_info["detail"] = candidate.detail
    return build_token_payload(tickets_info)


def is_stock_check_available(payload: dict[str, Any]) -> bool:
    errno = payload.get("errno", payload.get("code"))
    if errno != 0:
        raise SquatCheckError(
            f"stock/check 返回异常: errno={errno}, msg={payload.get('msg') or payload.get('message') or ''}"
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SquatCheckError("stock/check 响应缺少 data 字段")
    return bool(data.get("hasStock") is True or _safe_int(data.get("stockStatus")) == 3)


def find_available_in_getv2(
    payload: dict[str, Any],
    candidates: Sequence[SquatCandidate],
) -> list[SquatCandidate]:
    errno = payload.get("errno", payload.get("code"))
    if errno != 0:
        raise SquatCheckError(
            f"getV2 返回异常: errno={errno}, msg={payload.get('msg') or payload.get('message') or ''}"
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SquatCheckError("getV2 响应缺少 data 字段")

    by_key: dict[tuple[int, int], dict[str, Any]] = {}
    for screen in data.get("screen_list") or []:
        if not isinstance(screen, dict):
            continue
        screen_id = _safe_int(screen.get("id"))
        for ticket in screen.get("ticket_list") or []:
            if not isinstance(ticket, dict):
                continue
            sku_id = _safe_int(ticket.get("id"))
            by_key[(screen_id, sku_id)] = ticket

    available: list[SquatCandidate] = []
    for candidate in candidates:
        ticket = by_key.get((candidate.screen_id, candidate.sku_id))
        if ticket is None:
            continue
        if (
            ticket.get("clickable") is True
            or _safe_int(ticket.get("num"), 0) > 0
            or _safe_int(ticket.get("sale_flag_number"), 0) in {2, 6}
        ):
            available.append(candidate)
    return available


def _resolve_squat_proxy_list(proxy_string: str | None) -> list[str | None]:
    proxies = ProxyManager.parse_proxy_list(proxy_string)
    if not proxies:
        return [None]
    resolved: list[str | None] = []
    for proxy in proxies:
        entry = None if proxy.lower() == "none" else proxy
        if entry not in resolved:
            resolved.append(entry)
    return resolved or [None]


def _proxy_dict(proxy_url: str | None) -> dict[str, str]:
    if not proxy_url:
        return {}
    return {"http": proxy_url, "https": proxy_url}


class SquatStockChecker:
    """Thread-safe anonymous keep-alive checker for refund/restock polling."""

    def __init__(
        self,
        *,
        project_id: int,
        source: str = "stock_check",
        proxy_string: str | None = None,
        timeout_seconds: float = 5.0,
        max_workers: int = 8,
        session: requests.Session | None = None,
    ) -> None:
        self.project_id = project_id
        self.source = normalize_squat_source(source)
        self.timeout_seconds = timeout_seconds
        self._owns_session = session is None
        self._injected_session = session
        self._proxy_list = _resolve_squat_proxy_list(proxy_string)
        self._proxy_index = 0
        self._proxy_lock = threading.Lock()
        self._thread_local = threading.local()
        self._sessions_lock = threading.Lock()
        self._owned_sessions: list[requests.Session] = []
        self._headers = {
            "User-Agent": SQUAT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://show.bilibili.com",
            "Referer": f"https://show.bilibili.com/platform/detail.html?id={project_id}",
        }
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, max_workers),
            thread_name_prefix="btb-squat-stock",
        )

    @property
    def current_proxy(self) -> str | None:
        with self._proxy_lock:
            return self._proxy_list[self._proxy_index]

    def rotate_proxy(self) -> str | None:
        with self._proxy_lock:
            if len(self._proxy_list) <= 1:
                return None
            self._proxy_index = (self._proxy_index + 1) % len(self._proxy_list)
            selected = self._proxy_list[self._proxy_index]
        proxy_map = _proxy_dict(selected)
        with self._sessions_lock:
            for owned in self._owned_sessions:
                owned.proxies.clear()
                owned.proxies.update(proxy_map)
        return ProxyManager.mask_proxy_value(selected) if selected else "直连"

    def _get_session(self) -> requests.Session:
        if not self._owns_session:
            assert self._injected_session is not None
            return self._injected_session
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.cookies.set_policy(
                http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
            )
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            session.proxies.update(_proxy_dict(self.current_proxy))
            self._thread_local.session = session
            with self._sessions_lock:
                self._owned_sessions.append(session)
        return session

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)
        if self._owns_session:
            with self._sessions_lock:
                for session in self._owned_sessions:
                    try:
                        session.close()
                    except Exception as exc:
                        logger.error("关闭蹲票检测 Session 失败: {}", exc)
                self._owned_sessions.clear()

    def __enter__(self) -> SquatStockChecker:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _check_single_stock(self, candidate: SquatCandidate) -> bool:
        response = self._get_session().post(
            STOCK_CHECK_URL,
            json={
                "projectId": candidate.project_id,
                "screenId": candidate.screen_id,
                "skuId": candidate.sku_id,
            },
            headers=self._headers,
            timeout=self.timeout_seconds,
        )
        if response.status_code in {412, 429}:
            raise SquatRateLimitError(response.status_code)
        if response.status_code != 200:
            raise SquatCheckError(
                f"stock/check HTTP {response.status_code} "
                f"(screen={candidate.screen_id}, sku={candidate.sku_id})"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise SquatCheckError(
                f"stock/check 返回非 JSON 响应 (screen={candidate.screen_id}, sku={candidate.sku_id})"
            ) from exc
        if not isinstance(payload, dict):
            raise SquatCheckError("stock/check 响应格式异常")
        return is_stock_check_available(payload)

    def _check_via_getv2(
        self, candidates: Sequence[SquatCandidate]
    ) -> list[SquatCandidate]:
        response = self._get_session().get(
            PROJECT_GET_V2_URL,
            params={
                "version": "134",
                "id": str(self.project_id),
                "project_id": str(self.project_id),
            },
            headers=self._headers,
            timeout=self.timeout_seconds,
        )
        if response.status_code in {412, 429}:
            raise SquatRateLimitError(response.status_code)
        if response.status_code != 200:
            raise SquatCheckError(f"getV2 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise SquatCheckError("getV2 返回非 JSON 响应") from exc
        if not isinstance(payload, dict):
            raise SquatCheckError("getV2 响应格式异常")
        return find_available_in_getv2(payload, candidates)

    def check_available(
        self, candidates: Sequence[SquatCandidate]
    ) -> list[SquatCandidate]:
        if not candidates:
            return []
        if self.source == "getv2":
            return self._check_via_getv2(candidates)

        if len(candidates) == 1:
            return [candidates[0]] if self._check_single_stock(candidates[0]) else []

        futures = [
            (candidate, self._executor.submit(self._check_single_stock, candidate))
            for candidate in candidates
        ]
        available: list[SquatCandidate] = []
        errors: list[Exception] = []
        rate_limit_error: SquatRateLimitError | None = None

        for candidate, future in futures:
            try:
                if future.result():
                    available.append(candidate)
            except SquatRateLimitError as exc:
                logger.error(
                    "蹲票库存检测触发限流 HTTP {} (screen={}, sku={})",
                    exc.status_code,
                    candidate.screen_id,
                    candidate.sku_id,
                )
                rate_limit_error = exc
                errors.append(exc)
            except Exception as exc:
                logger.error(
                    "蹲票库存检测失败 (screen={}, sku={}): {}",
                    candidate.screen_id,
                    candidate.sku_id,
                    exc,
                )
                errors.append(exc)

        if available:
            return available
        if rate_limit_error is not None:
            raise rate_limit_error
        if len(errors) == len(candidates):
            raise SquatCheckError(f"本轮全部 {len(candidates)} 个场次库存检测均失败: {errors[0]}")
        return []


def compute_squat_backoff_seconds(consecutive_errors: int) -> float:
    step = max(1, consecutive_errors)
    return min(SQUAT_MAX_BACKOFF_SECONDS, float(2 ** min(step, 5)))


def format_squat_candidate_summary(candidates: Sequence[SquatCandidate]) -> str:
    return "；".join(
        f"{candidate.screen_name}/{candidate.desc or candidate.sku_id}"
        for candidate in candidates
    )


def wait_for_squat_candidate(
    *,
    checker: SquatStockChecker,
    candidates: Sequence[SquatCandidate],
    interval_ms: int,
    avoid_key: tuple[int, int] | None = None,
    prewarm_connection: Callable[[], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
):
    """Generator polling candidates until one has stock, yielding status messages."""
    interval_seconds = max(MIN_SQUAT_INTERVAL_MS, int(interval_ms)) / 1000.0
    poll_count = 0
    consecutive_errors = 0
    last_rewarm_at = monotonic_fn()
    last_heartbeat_at = last_rewarm_at
    active_avoid_key = avoid_key

    while True:
        poll_started = monotonic_fn()
        poll_count += 1
        try:
            available = checker.check_available(candidates)
        except SquatRateLimitError as exc:
            consecutive_errors += 1
            rotated = checker.rotate_proxy()
            backoff = compute_squat_backoff_seconds(consecutive_errors)
            logger.error(
                "蹲票检测触发风控限流 HTTP {}，退避 {:.1f}s 后重试{}",
                exc.status_code,
                backoff,
                f"（已切换代理为 {rotated}）" if rotated else "",
            )
            rotate_note = f"，已切换代理至 {rotated}" if rotated else ""
            yield (
                "status",
                f"蹲票库存检测触发 HTTP {exc.status_code} 限流{rotate_note}，退避 {backoff:.0f} 秒后继续监控",
                None,
            )
            sleep_fn(backoff)
            continue
        except Exception as exc:
            consecutive_errors += 1
            rotated = checker.rotate_proxy()
            backoff = compute_squat_backoff_seconds(consecutive_errors)
            logger.error(
                "蹲票库存检测异常（第 {} 次连续失败）: {}{}",
                consecutive_errors,
                exc,
                f"（已切换代理为 {rotated}）" if rotated else "",
            )
            rotate_note = f"，已切换代理至 {rotated}" if rotated else ""
            yield (
                "status",
                f"蹲票库存检测异常（{exc}）{rotate_note}，{backoff:.0f} 秒后重试",
                None,
            )
            sleep_fn(backoff)
            continue

        consecutive_errors = 0
        if available:
            if active_avoid_key is not None:
                preferred = [
                    candidate
                    for candidate in available
                    if (candidate.screen_id, candidate.sku_id) != active_avoid_key
                ]
                if preferred:
                    yield ("found", None, preferred[0])
                    return
                # Only the just-failed SKU reported stock (often brief cache lag):
                # pace by one poll interval before retrying it to avoid a 0ms storm.
                active_avoid_key = None
                elapsed = monotonic_fn() - poll_started
                remaining = interval_seconds - elapsed
                if remaining > 0:
                    sleep_fn(remaining)
                continue
            yield ("found", None, available[0])
            return

        active_avoid_key = None
        now = monotonic_fn()
        if (
            prewarm_connection is not None
            and now - last_rewarm_at >= SQUAT_REWARM_INTERVAL_SECONDS
        ):
            last_rewarm_at = now
            try:
                prewarm_connection()
            except Exception as exc:
                logger.error("蹲票期间保活预热 H2 连接失败: {}", exc)

        if now - last_heartbeat_at >= SQUAT_HEARTBEAT_INTERVAL_SECONDS:
            last_heartbeat_at = now
            yield (
                "status",
                f"蹲回流票监控中：已轮询 {poll_count} 次，持续监控 {len(candidates)} 个场次，暂未检测到余票",
                None,
            )

        elapsed = monotonic_fn() - poll_started
        remaining = interval_seconds - elapsed
        if remaining > 0:
            sleep_fn(remaining)
