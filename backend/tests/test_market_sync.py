import asyncio

from app.market.tq_client import MarketBarDemand, MarketBars, TqCredentialsInvalid
from app.services.market_sync import (
    build_active_market_sync_jobs,
    build_market_sync_jobs,
    run_market_sync_loop,
    sync_all_market_data,
)
from app.services.repository import ContractConfig, PeriodConfig


class EmptyFollowups:
    @staticmethod
    def list_followup_alerts() -> list[dict[str, object]]:
        return []

    @staticmethod
    def list_contracts(_user_id: str) -> list[ContractConfig]:
        return []

    @staticmethod
    def get_contract(_user_id: str, _contract_id: int) -> None:
        return None


def _period(duration_seconds: int, m4: int) -> PeriodConfig:
    return PeriodConfig(
        id=None,
        label=f"{duration_seconds}秒",
        duration_seconds=duration_seconds,
        m4=m4,
        m3=60,
        m2=20,
        m1=5,
    )


def test_build_jobs_includes_all_contracts_and_merges_duplicate_periods() -> None:
    contracts = [
        ContractConfig(1, "DCE.PP2701", "PP2701", [_period(7200, 120), _period(86400, 180)]),
        ContractConfig(2, "DCE.V2609", "PVC2609", [_period(7200, 100)]),
        ContractConfig(3, "DCE.PP2701", "PP2701", [_period(7200, 240)]),
    ]

    jobs = build_market_sync_jobs(contracts)

    assert [(job.symbol, job.duration_seconds, job.count) for job in jobs] == [
        ("DCE.PP2701", 300, 12984),
        ("DCE.PP2701", 86400, 481),
        ("DCE.V2609", 300, 9624),
    ]


def test_build_jobs_deduplicates_periods_that_share_a_base_series() -> None:
    contracts = [
        ContractConfig(
            1,
            "CZCE.UR701",
            "UR701",
            [_period(180, 200), _period(900, 240), _period(1800, 240)],
        )
    ]

    jobs = build_market_sync_jobs(contracts)

    assert [(job.duration_seconds, job.count) for job in jobs] == [
        (60, 1503),
        (300, 3246),
    ]


def test_active_jobs_ignore_saved_contracts_until_a_user_requests_them() -> None:
    class Repository(EmptyFollowups):
        def list_contracts(self, _user_id: str) -> list[ContractConfig]:
            raise AssertionError("没有活跃需求时不应读取用户的全部合约")

    jobs = build_active_market_sync_jobs(
        Repository(), [], [], [], [],  # type: ignore[arg-type]
    )

    assert jobs == []


def test_active_jobs_include_requested_periods_and_current_group_only() -> None:
    first = ContractConfig(
        1, "DCE.PP2701", "PP2701", [_period(60, 200), _period(300, 240)], group_id=4,
    )
    second = ContractConfig(
        2, "DCE.V2609", "PVC2609", [_period(60, 200)], group_id=5,
    )

    class Repository(EmptyFollowups):
        def list_contracts(self, user_id: str) -> list[ContractConfig]:
            assert user_id == "user-1"
            return [first, second]

    jobs = build_active_market_sync_jobs(
        Repository(),
        [MarketBarDemand("DCE.PP2701", 300, 900)],
        [],
        [("user-1", frozenset({60}), 4)],
        [],
    )  # type: ignore[arg-type]

    assert {(job.symbol, job.duration_seconds) for job in jobs} == {
        ("DCE.PP2701", 60), ("DCE.PP2701", 300),
    }
    assert next(job.count for job in jobs if job.duration_seconds == 300) == 900


def test_active_jobs_keep_periods_needed_by_saved_followup_alerts() -> None:
    daily = _period(86_400, 180)
    contract = ContractConfig(8, "DCE.PP2701", "PP2701", [daily])
    rule = {
        "id": 12,
        "user_id": "user-1",
        "contract_id": 8,
        "symbol": "DCE.PP2701",
        "duration_seconds": 86_400,
    }

    class Repository(EmptyFollowups):
        def get_contract(self, user_id: str, contract_id: int) -> ContractConfig | None:
            assert (user_id, contract_id) == ("user-1", 8)
            return contract

    jobs = build_active_market_sync_jobs(
        Repository(), [], [], [], [rule],  # type: ignore[arg-type]
    )

    assert {(job.symbol, job.duration_seconds) for job in jobs} == {
        ("DCE.PP2701", 86_400), ("DCE.PP2701", 300),
    }
    assert next(job.count for job in jobs if job.duration_seconds == 300) >= 3000


def test_sync_failure_does_not_block_later_jobs() -> None:
    class Repository(EmptyFollowups):
        @staticmethod
        def list_all_contracts() -> list[ContractConfig]:
            return [
                ContractConfig(1, "DCE.PP2701", "PP2701", [_period(7200, 120)]),
                ContractConfig(2, "DCE.V2609", "PVC2609", [_period(7200, 120)]),
            ]

    class Client:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch_bars(self, symbol: str, *args: object) -> MarketBars:
            self.calls.append(symbol)
            if symbol == "DCE.PP2701":
                raise RuntimeError("模拟行情失败")
            return MarketBars([], "live", None)

    client = Client()
    result = asyncio.run(sync_all_market_data(client, Repository()))  # type: ignore[arg-type]

    assert client.calls == ["DCE.PP2701", "DCE.V2609"]
    assert (result.jobs, result.live, result.cache, result.failed) == (2, 1, 0, 1)


def test_sync_loop_can_stop_after_one_cycle() -> None:
    stop_event = asyncio.Event()

    class Repository(EmptyFollowups):
        pass

    class Client:
        close_calls = 0

        @staticmethod
        def active_market_demands():
            return [], []

        @staticmethod
        def seconds_until_market_demand_expiry():
            return None

        @staticmethod
        def contract_directory_refresh_requested():
            return False

        @staticmethod
        def contract_directory_needs_refresh():
            return False

        def close(self):
            self.close_calls += 1

    client = Client()

    async def run() -> None:
        asyncio.get_running_loop().call_later(0.02, stop_event.set)
        await run_market_sync_loop(  # type: ignore[arg-type]
            client, Repository(), stop_event, interval_seconds=0.01,
        )

    asyncio.run(run())
    assert client.close_calls >= 1


def test_market_scope_shrink_rebuilds_the_tq_connection() -> None:
    stop_event = asyncio.Event()
    wake_event = asyncio.Event()

    class Repository(EmptyFollowups):
        pass

    class Client:
        def __init__(self) -> None:
            self.demands = [
                MarketBarDemand("DCE.PP2701", 60, 500),
                MarketBarDemand("DCE.V2609", 60, 500),
            ]
            self.close_calls = 0
            self.wait_calls = 0

        def active_market_demands(self):
            return list(self.demands), []

        @staticmethod
        def seconds_until_market_demand_expiry():
            return None

        @staticmethod
        def contract_directory_refresh_requested():
            return False

        @staticmethod
        def contract_directory_needs_refresh():
            return False

        def close(self):
            self.close_calls += 1

        def wait_for_bar_rollovers(self, *_args: object) -> object:
            self.wait_calls += 1
            if self.wait_calls == 1:
                self.demands = [MarketBarDemand("DCE.PP2701", 60, 500)]
                wake_event.set()
            else:
                stop_event.set()
            return type("Rollover", (), {"changed_sources": {}, "received_at_ns": 0})()

    client = Client()

    async def run() -> None:
        await run_market_sync_loop(
            client,  # type: ignore[arg-type]
            Repository(),  # type: ignore[arg-type]
            stop_event,
            interval_seconds=10,
            wake_event=wake_event,
        )

    asyncio.run(run())

    # One close releases the expired serial; the final close handles application shutdown.
    assert client.close_calls == 2


def test_sync_loop_publishes_rollover_without_fixed_sleep() -> None:
    stop_event = asyncio.Event()
    received = []

    class Repository(EmptyFollowups):
        @staticmethod
        def list_all_contracts() -> list[ContractConfig]:
            return [ContractConfig(1, "CZCE.UR701", "UR701", [_period(180, 200)])]

    class Client:
        @staticmethod
        def active_market_demands():
            return [MarketBarDemand("CZCE.UR701", 180, 600)], []

        @staticmethod
        def seconds_until_market_demand_expiry():
            return None

        @staticmethod
        def contract_directory_refresh_requested():
            return False

        @staticmethod
        def contract_directory_needs_refresh():
            return False

        @staticmethod
        def close():
            pass

        @staticmethod
        def wait_for_bar_rollovers(*_args: object) -> object:
            return type(
                "Rollover",
                (),
                {
                    "changed_sources": {("CZCE.UR701", 60): 123},
                    "received_at_ns": 456,
                },
            )()

    async def run() -> None:
        async def on_rollover(event: object) -> None:
            received.append(event)
            stop_event.set()

        await run_market_sync_loop(
            Client(),  # type: ignore[arg-type]
            Repository(),  # type: ignore[arg-type]
            stop_event,
            on_rollover=on_rollover,  # type: ignore[arg-type]
        )

    asyncio.run(run())

    assert received[0].changed_sources == {("CZCE.UR701", 60): 123}
    assert received[0].received_at_ns == 456


def test_sync_loop_waits_for_credentials_change_without_retry_storm(caplog) -> None:
    stop_event = asyncio.Event()

    class Repository(EmptyFollowups):
        @staticmethod
        def list_all_contracts() -> list[ContractConfig]:
            return [ContractConfig(1, "CZCE.UR701", "UR701", [_period(180, 200)])]

    class Client:
        credential_revision = 0
        calls = 0

        @staticmethod
        def active_market_demands():
            return [MarketBarDemand("CZCE.UR701", 180, 600)], []

        @staticmethod
        def seconds_until_market_demand_expiry():
            return None

        @staticmethod
        def contract_directory_refresh_requested():
            return False

        @staticmethod
        def contract_directory_needs_refresh():
            return False

        @staticmethod
        def close():
            pass

        def wait_for_bar_rollovers(self, *_args: object) -> object:
            self.calls += 1
            if self.calls == 1:
                raise TqCredentialsInvalid("天勤账号或密码错误，请重新输入")
            stop_event.set()
            return type("Rollover", (), {"changed_sources": {}, "received_at_ns": 0})()

    client = Client()

    async def run() -> None:
        async def unlock() -> None:
            # 等待服务实际进入认证暂停，避免线程调度较慢时先保存、后暂停而永久等待。
            async with asyncio.timeout(5):
                while not any("后台行情认证已暂停" in record.getMessage() for record in caplog.records):
                    await asyncio.sleep(0.001)
            client.credential_revision += 1

        unlock_task = asyncio.create_task(unlock())
        await run_market_sync_loop(
            client,  # type: ignore[arg-type]
            Repository(),  # type: ignore[arg-type]
            stop_event,
            interval_seconds=0.01,
        )
        await unlock_task

    asyncio.run(run())

    assert client.calls == 2
