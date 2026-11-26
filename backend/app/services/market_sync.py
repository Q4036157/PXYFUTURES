"""所有已配置合约的后台行情缓存同步。"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from time import monotonic

from app.market.boyi_kline import base_count_for, base_duration_for, should_rebuild_for_boyi
from app.market.tq_client import (
    MarketBarDemand,
    MarketDataUnavailable,
    MarketGroupDemand,
    TqClient,
    TqCredentialsInvalid,
)
from app.services.repository import ConfigRepository, ContractConfig, PeriodConfig
from app.services.runtime_notices import RuntimeNoticeLimiter

logger = logging.getLogger(__name__)
_STATE_LOOKBACK_BARS = 300
_SYNC_INTERVAL_SECONDS = 10.0
_MAX_CACHED_BASE_BARS = 50_000
_MARKET_EVENT_WAIT_SECONDS = 0.75


@dataclass(frozen=True)
class MarketSyncJob:
    symbol: str
    duration_seconds: int
    count: int


@dataclass(frozen=True)
class MarketSyncResult:
    jobs: int
    live: int
    cache: int
    failed: int


@dataclass(frozen=True)
class MarketSyncEvent:
    """天勤确认出现新基础K线后产生的事件。"""

    changed_sources: dict[tuple[str, int], int]
    received_at_ns: int


def build_market_sync_jobs(
    contracts: list[ContractConfig], followup_rules: list[dict[str, object]] | None = None,
) -> list[MarketSyncJob]:
    """把派生周期合并为最少的天勤基础K线订阅。"""
    requested_counts: dict[tuple[str, int], int] = {}
    for contract in contracts:
        for period in contract.periods:
            target_count = (
                max(period.m1 * 4, period.m2, period.m3, period.m4)
                + 1
                + _STATE_LOOKBACK_BARS
            )
            source_duration = period.duration_seconds
            source_count = target_count
            if should_rebuild_for_boyi(period.duration_seconds):
                source_duration = base_duration_for(period.duration_seconds)
                source_count = min(
                    _MAX_CACHED_BASE_BARS,
                    base_count_for(
                        period.duration_seconds,
                        target_count,
                        source_duration,
                    ),
                )
            key = (contract.symbol, source_duration)
            requested_counts[key] = max(
                requested_counts.get(key, 0),
                source_count,
            )

    # 日线的时间戳为交易日零点，二级提醒需由该日日盘基础K线恢复真实收盘时刻。
    symbols = {contract.id: contract.symbol for contract in contracts}
    for rule in followup_rules or []:
        if rule["duration_seconds"] == 86_400 and symbols.get(rule["contract_id"]) == rule["symbol"]:
            key = (str(rule["symbol"]), 300)
            requested_counts[key] = max(requested_counts.get(key, 0), 3000)

    return [
        MarketSyncJob(symbol=symbol, duration_seconds=duration_seconds, count=count)
        for (symbol, duration_seconds), count in sorted(requested_counts.items())
    ]


def build_active_market_sync_jobs(
    repository: ConfigRepository,
    bar_demands: list[MarketBarDemand],
    group_demands: list[MarketGroupDemand],
    stream_interests: list[tuple[str, frozenset[int], int | None]],
    followup_rules: list[dict[str, object]],
) -> list[MarketSyncJob]:
    """只为近期行情请求、当前预警页面和已保存提醒建立实时订阅。"""
    selected_groups = {
        (demand.user_id, demand.durations, demand.group_id)
        for demand in group_demands
    }
    selected_groups.update(stream_interests)

    selected_periods: dict[
        tuple[str, int], tuple[ContractConfig, dict[int, PeriodConfig]]
    ] = {}

    def include_periods(contract: ContractConfig, durations: set[int]) -> None:
        key = (contract.symbol, contract.id)
        selected = selected_periods.get(key)
        if selected is None:
            selected = (contract, {})
            selected_periods[key] = selected
        periods = selected[1]
        for period in contract.periods:
            if period.duration_seconds in durations:
                periods[period.duration_seconds] = period

    for user_id, durations, group_id in selected_groups:
        for contract in repository.list_contracts(user_id):
            if group_id is None or contract.group_id == group_id:
                include_periods(contract, set(durations))

    selected_followups: list[dict[str, object]] = []
    seen_followups: set[int] = set()
    for rule in followup_rules:
        rule_id = int(rule["id"])
        if rule_id in seen_followups:
            continue
        contract = repository.get_contract(str(rule["user_id"]), int(rule["contract_id"]))
        if contract is None or contract.symbol != rule["symbol"]:
            continue
        duration = int(rule["duration_seconds"])
        if not any(period.duration_seconds == duration for period in contract.periods):
            continue
        include_periods(contract, {duration})
        selected_followups.append(rule)
        seen_followups.add(rule_id)

    contracts = [
        replace(contract, periods=list(periods.values()))
        for contract, periods in selected_periods.values()
        if periods
    ]
    requested_counts = {
        (job.symbol, job.duration_seconds): job.count
        for job in build_market_sync_jobs(contracts, selected_followups)
    }

    for demand in bar_demands:
        source_duration = demand.duration_seconds
        source_count = demand.count
        if should_rebuild_for_boyi(source_duration):
            source_duration = base_duration_for(source_duration)
            source_count = min(
                _MAX_CACHED_BASE_BARS,
                base_count_for(demand.duration_seconds, source_count, source_duration),
            )
        key = (demand.symbol, source_duration)
        requested_counts[key] = max(requested_counts.get(key, 0), source_count)

    return [
        MarketSyncJob(symbol=symbol, duration_seconds=duration, count=count)
        for (symbol, duration), count in sorted(requested_counts.items())
    ]


async def sync_all_market_data(
    client: TqClient,
    repository: ConfigRepository,
    stop_event: asyncio.Event | None = None,
) -> MarketSyncResult:
    """串行同步一轮；单个合约失败不影响后续合约。"""
    jobs = build_market_sync_jobs(await asyncio.to_thread(repository.list_all_contracts))
    live = 0
    cache = 0
    failed = 0
    failures: list[str] = []

    for job in jobs:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            result = await asyncio.to_thread(
                client.fetch_bars,
                job.symbol,
                job.duration_seconds,
                job.count,
                repository,
            )
            if result.source == "live":
                live += 1
            else:
                cache += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            if len(failures) < 3:
                failures.append(f"{job.symbol}/{job.duration_seconds}s: {exc}")

    if failures:
        logger.warning("后台行情同步失败示例: %s", "；".join(failures))
    return MarketSyncResult(jobs=len(jobs), live=live, cache=cache, failed=failed)


async def run_market_sync_loop(
    client: TqClient,
    repository: ConfigRepository,
    stop_event: asyncio.Event,
    interval_seconds: float = _SYNC_INTERVAL_SECONDS,
    on_rollover: Callable[[MarketSyncEvent], Awaitable[None]] | None = None,
    active_stream_interests: Callable[[], list[tuple[str, frozenset[int], int | None]]] | None = None,
    wake_event: asyncio.Event | None = None,
) -> None:
    """仅推进活跃页面、近期请求及提醒所需行情；空闲时关闭天勤连接。"""
    logger.info("按需行情同步已启动，需求刷新间隔 %.0f 秒", interval_seconds)
    jobs: list[MarketSyncJob] = []
    refresh_deadline = 0.0
    notices = RuntimeNoticeLimiter(logger)
    active_scope: dict[tuple[str, int], int] = {}
    blocked_revision: int | None = None

    async def wait_for_change(timeout: float) -> None:
        if wake_event is None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max(0.01, timeout))
            except TimeoutError:
                pass
            return
        if wake_event.is_set():
            wake_event.clear()
            return
        stop_task = asyncio.create_task(stop_event.wait())
        wake_task = asyncio.create_task(wake_event.wait())
        done, pending = await asyncio.wait(
            (stop_task, wake_task),
            timeout=max(0.01, timeout),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if wake_task in done:
            wake_event.clear()

    def wait_timeout() -> float:
        expiry = client.seconds_until_market_demand_expiry()
        return interval_seconds if expiry is None else min(interval_seconds, expiry)

    while not stop_event.is_set():
        if wake_event is not None and wake_event.is_set():
            wake_event.clear()
            refresh_deadline = 0.0
        now = monotonic()
        if now >= refresh_deadline:
            bar_demands, group_demands = client.active_market_demands()
            streams = active_stream_interests() if active_stream_interests else []
            followup_rules = await asyncio.to_thread(repository.list_followup_alerts)
            jobs = build_active_market_sync_jobs(
                repository,
                bar_demands,
                group_demands,
                streams,
                followup_rules,
            )
            refresh_deadline = now + interval_seconds
            logger.info(
                "按需行情订阅已刷新: 基础订阅=%d 活跃合约请求=%d 活跃分组=%d 持续提醒=%d",
                len(jobs), len(bar_demands), len(group_demands) + len(streams), len(followup_rules),
            )

        directory_pending = client.contract_directory_refresh_requested()
        directory_stale = bool(jobs) and client.contract_directory_needs_refresh()
        refresh_directory = getattr(client, "refresh_contract_directory", None)

        if not jobs:
            if directory_pending and refresh_directory is not None and blocked_revision is None:
                await asyncio.to_thread(refresh_directory)
            if active_scope or directory_pending:
                await asyncio.to_thread(client.close)
                active_scope = {}
            await wait_for_change(wait_timeout())
            refresh_deadline = 0.0
            continue

        if blocked_revision is not None and client.credential_revision == blocked_revision:
            await wait_for_change(wait_timeout())
            refresh_deadline = 0.0
            continue
        blocked_revision = None

        if (directory_pending or directory_stale) and refresh_directory is not None:
            await asyncio.to_thread(refresh_directory)

        new_scope = {
            (job.symbol, job.duration_seconds): job.count
            for job in jobs
        }
        scope_shrank = any(
            key not in new_scope or new_scope[key] < count
            for key, count in active_scope.items()
        )
        if active_scope and scope_shrank:
            # TqApi has no per-series unsubscribe; rebuild it when demand contracts.
            logger.info(
                "行情需求收缩，释放过期订阅: 原序列=%d 当前序列=%d",
                len(active_scope), len(new_scope),
            )
            await asyncio.to_thread(client.close)
            active_scope = {}
        active_scope = new_scope

        try:
            event = await asyncio.to_thread(
                client.wait_for_bar_rollovers,
                jobs,
                repository,
                _MARKET_EVENT_WAIT_SECONDS,
            )
        except TqCredentialsInvalid as exc:
            blocked_revision = client.credential_revision
            logger.warning("后台行情认证已暂停: %s；等待重新保存天勤账号", exc)
            await wait_for_change(wait_timeout())
            refresh_deadline = 0.0
            continue
        except Exception as exc:  # noqa: BLE001
            notices.warning(
                "market-sync", "天勤事件同步暂时失败，将按连接冷却时间恢复: 类型=%s",
                type(exc).__name__,
                exc_info=not isinstance(exc, MarketDataUnavailable),
            )
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.0)
            except TimeoutError:
                pass
            continue
        notices.recover("market-sync", "天勤事件同步已恢复")
        if event.changed_sources and on_rollover is not None:
            logger.info(
                "后台行情检测到收K: 基础序列=%d",
                len(event.changed_sources),
            )
            await on_rollover(
                MarketSyncEvent(
                    changed_sources=event.changed_sources,
                    received_at_ns=event.received_at_ns,
                )
            )
    await asyncio.to_thread(client.close)
    logger.info("按需行情同步已停止")
