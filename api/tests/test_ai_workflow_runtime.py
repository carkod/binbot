import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from ai_workflow import advisor, market_context, worker, service
from dataclasses import replace
import plistlib
from ai_workflow.advisor import AdvisorDecision, assess
from ai_workflow.market_context import (
    candle_context,
    cvd_context,
    liquidity_context,
    regime_measures,
)
from ai_workflow.production import ProductionApi, ProductionApiError
from ai_workflow.main import WorkflowRuntime
from ai_workflow.proposals import ExitParameters
from ai_workflow.telegram import expire_due_proposals
from ai_workflow.worker import assessment_cycle, decision_proposal
from api.charts.models import FuturesMarketSnapshot, MarketObservation
from api.charts.routes import charts_blueprint
from api.exchange_apis.kucoin.futures import market_context as production_market
from api.tests.test_ai_workflow import bot as bot, config as config, store as store


def candle_rows(now, minutes=15, count=120):
    interval = minutes * 60_000
    end = int(now * 1000) // interval * interval
    return [
        [
            end - (count - i) * interval,
            100 + i / 100,
            101 + i / 100,
            99 + i / 100,
            100.5 + i / 100,
            10 + i,
        ]
        for i in range(count)
    ]


def cvd_payload(now, *, symbol=True):
    step = 60 if symbol else 900
    end = int(now) // step * step
    rows = []
    for index in range(720 if symbol else 48):
        stamp = end - (index + 1) * step
        rows.append(
            {
                "timestamp": datetime.fromtimestamp(stamp, UTC).isoformat(),
                "buy": 200.0,
                "sell": 100.0,
                "cvd": 100.0,
                "expected_symbols": 1,
                "covered_symbols": 1,
                "observed_minutes": 1 if symbol else 15,
                "complete": True,
                "gap": False,
                "current": False,
                "universe_changed": False,
            }
        )
    return {
        "symbol": "XBTUSDTM",
        "source": "production",
        "data": list(reversed(rows)),
        "reset_at": rows[-1]["timestamp"],
        "updated_at": datetime.fromtimestamp(now, UTC).isoformat(),
        "stale": False,
        "partial": False,
    }


def market_snapshot(now):
    sources = {
        "contract": MarketObservation(
            observed_at=now,
            data={"symbol": "XBTUSDTM", "multiplier": 0.01, "lastTradePrice": 110},
        ),
        "book": MarketObservation(
            observed_at=now,
            data={"bids": [[109.9, 100]], "asks": [[110.1, 100]], "ts": int(now * 1e9)},
        ),
        "trades": MarketObservation(
            observed_at=now,
            data=[{"price": 110, "size": 10, "side": "buy", "ts": int(now * 1e9)}],
        ),
    }
    for minutes in (5, 15, 60, 1440):
        sources[f"candles_{minutes}"] = MarketObservation(
            observed_at=now, data=candle_rows(now, minutes)
        )
    return FuturesMarketSnapshot(symbol="XBTUSDTM", captured_at=now, sources=sources)


def mock_production(api, now, bot):
    def request(method, path, **kwargs):
        if path == "/charts/cvd-symbol":
            return cvd_payload(now)
        if path == "/charts/cvd-aggregate":
            return cvd_payload(now, symbol=False)
        if "/position/" in path:
            return {"data": {"current_qty": 2, "symbol": bot.pair}}
        return {"data": {"source": "production"}}

    api.request = Mock(side_effect=request)


def test_production_candle_paging_keeps_latest_history_and_excludes_open_bars(
    monkeypatch,
):
    interval = 900_000
    now = 1000 * interval + 300_000
    requests = []

    def get(path, params):
        requests.append(params)
        return [
            [stamp, 100, 101, 99, 100, 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
        ]

    monkeypatch.setattr(production_market, "public_market_data", get)
    result = production_market.completed_candles("XBTUSDTM", 15, 672, now)
    assert len(requests) == 4
    assert all(row["to"] - row["from"] <= 190 * interval for row in requests)
    assert len(result) == 672
    assert result[-1][0] == 999 * interval
    assert result[0][0] == (1000 - 672) * interval


def test_production_endpoint_requires_authentication():
    app = FastAPI()
    app.include_router(charts_blueprint, prefix="/charts")
    assert (
        TestClient(app).get("/charts/futures-market?symbol=XBTUSDTM").status_code == 401
    )


def test_authenticated_market_proxy_preserves_failures_and_disables_caching(
    client, monkeypatch
):
    snapshot = market_snapshot(time())
    snapshot.sources["trades"] = MarketObservation(observed_at=time(), error="Timeout")
    fetch = Mock(return_value=snapshot)
    monkeypatch.setattr("api.charts.routes.futures_market_snapshot", fetch)
    response = client.get("/charts/futures-market?symbol=xbtusdtm")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    fetch.assert_called_once_with("XBTUSDTM")
    assert response.json()["sources"]["trades"]["error"] == "Timeout"
    assert client.get("/charts/futures-market?symbol=../other").status_code == 422


def test_candle_context_calculates_multiple_indicators_from_completed_bars():
    now = time()
    rows = candle_rows(now)
    rows.append([int(now * 1000), 999, 1000, 998, 999, 1])
    evidence = candle_context(rows, 15, now, "long")
    assert evidence["bars"] == 120
    assert evidence["indicators"]["14_ATR"] == pytest.approx(2)
    assert evidence["indicators"]["bb_lower"] < evidence["indicators"]["bb_upper"]
    assert evidence["recent_candles"][-1] == rows[-2]
    assert evidence["recent_coverage"] == 1


def test_direction_and_oscillation_match_trending_and_flat_business_cases():
    assert regime_measures([100] * 96) == {
        "directional": "NONE",
        "oscillation_intensity": 0,
    }
    assert regime_measures([100 + index for index in range(96)])["directional"] == "UP"
    oscillating = regime_measures([100, 101] * 48)
    assert oscillating["directional"] == "NONE"
    assert oscillating["oscillation_intensity"] > 0.9


def test_cvd_uses_wall_clock_windows_and_preserves_missing_coverage():
    now = time()
    payload = cvd_payload(now)
    payload["data"] = payload["data"][:-60]
    result = cvd_context(payload, now, symbol=True)
    assert result["windows"]["60"]["coverage"] == 0
    assert result["windows"]["60"]["buy_usdt"] is None
    assert result["windows"]["180"]["coverage"] == pytest.approx(2 / 3)


def test_liquidity_uses_contract_multiplier_and_the_correct_exit_side():
    now = time()
    book = {"bids": [[99.9, 10]], "asks": [[100.1, 20]], "ts": now * 1e9}
    trades = [
        {"price": 100, "size": 1, "side": "buy", "ts": now * 1e9},
        {"price": 100, "size": 2, "side": "sell", "ts": now * 1e9},
    ]
    short = liquidity_context(book, trades, 0.01, 10, "short")
    long = liquidity_context(book, trades, 0.01, 10, "long")
    assert short["book"]["depth"]["25"]["ask_usdt"] == pytest.approx(20.02)
    assert short["book"]["position_vs_exit_depth_25bps"] == pytest.approx(10 / 20.02)
    assert long["book"]["position_vs_exit_depth_25bps"] == pytest.approx(10 / 9.99)
    assert short["tape"]["buy_usdt"] == 1
    assert short["tape"]["sell_usdt"] == 2


def test_production_context_includes_live_position_risk_and_all_available_flow(
    config, bot
):
    now = time()
    api = Mock()
    mock_production(api, now, bot)
    snapshot = market_snapshot(now)
    evidence = market_context.build_market_context(api, bot, snapshot, snapshot)
    assert evidence["blockers"] == []
    assert evidence["symbol_cvd"]["windows"]["60"]["imbalance"] == pytest.approx(1 / 3)
    assert evidence["position_metrics"]["notional_usdt"] == pytest.approx(
        2 * 0.01 * 110
    )
    assert evidence["position_metrics"]["loss_at_stop_usdt"] == pytest.approx(
        2 * 0.01 * 100 * 0.03
    )
    assert set(evidence["candles"]) == {"5", "15", "60", "1440"}
    assert {
        "exchange_position",
        "market_cvd",
        "symbol_metadata",
        "btc",
        "liquidity",
        "breadth",
    } <= evidence.keys()


@pytest.mark.asyncio
async def test_stale_core_data_holds_without_requesting_an_ai_decision(
    config, bot, store, monkeypatch
):
    api = Mock()
    api.active_futures_bots.return_value = [bot]
    api.market_snapshot.return_value = market_snapshot(time())
    monkeypatch.setattr(
        worker, "build_market_context", lambda *args: {"blockers": ["stale CVD"]}
    )
    model = AsyncMock()
    monkeypatch.setattr(worker, "assess", model)
    summary = await assessment_cycle(config, api, store, Mock(), notify=True)
    assert summary["skipped"] == 1
    model.assert_not_awaited()
    assert store.previous_decision(bot.id)["action"] == "HOLD"


@pytest.mark.asyncio
async def test_full_assessment_proposes_exact_ai_values_and_suppresses_duplicates(
    config, bot, store, monkeypatch
):
    now = time()
    api = Mock()
    api.active_futures_bots.return_value = [bot]
    api.get_bot.return_value = bot
    api.market_snapshot.return_value = market_snapshot(now)
    mock_production(api, now, bot)
    decision = AdvisorDecision(
        action="UPDATE",
        parameters=ExitParameters(
            stop_loss=2.5, trailing_profit=4, trailing_deviation=1
        ),
        methods=["ATR", "symbol CVD"],
        timeframes=["15m"],
        reason="Volatility and adverse flow support tighter protection.",
    )
    model = AsyncMock(return_value=decision)
    monkeypatch.setattr(worker, "assess", model)
    transport = Mock(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=42))
    )
    first = await assessment_cycle(config, api, store, transport, notify=True)
    second = await assessment_cycle(config, api, store, transport, notify=True)
    assert first["proposals"] == 1
    assert second["proposals"] == 0
    transport.send_message.assert_awaited_once()
    assert (
        store.previous_decision(bot.id)["parameters"]
        == decision.parameters.model_dump()
    )
    api.apply.assert_not_called()


def test_armed_protection_cannot_be_loosened_by_ai(bot):
    decision = AdvisorDecision(
        action="UPDATE",
        parameters=ExitParameters(stop_loss=4, trailing_profit=4, trailing_deviation=2),
        methods=["ATR"],
        timeframes=["15m"],
        reason="Test",
    )
    with pytest.raises(ValueError, match="widens protection"):
        decision_proposal(bot, decision, time(), time())


@pytest.mark.asyncio
async def test_scheduler_waits_for_next_quarter_hour_after_a_long_cycle(
    config, store, monkeypatch
):
    cycle = AsyncMock()
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(worker, "assessment_cycle", cycle)
    monkeypatch.setattr(worker, "time", lambda: 2800)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await worker.run_assessments(config, Mock(), store, Mock())
    cycle.assert_awaited_once()
    sleep.assert_awaited_once_with(800)


@pytest.mark.asyncio
async def test_codex_receives_snapshot_and_schema_without_production_credentials(
    config, tmp_path, monkeypatch
):
    real_dir = advisor.WORKFLOW_DIR
    (tmp_path / "prompt.md").write_text((real_dir / "prompt.md").read_text())
    (tmp_path / "response.schema.json").write_text(
        (real_dir / "response.schema.json").read_text()
    )
    monkeypatch.setattr(advisor, "WORKFLOW_DIR", tmp_path)
    monkeypatch.setenv("BINBOT_TERMINAL_API_TOKEN", "secret-production-token")
    monkeypatch.setenv("TELEGRAM_BOT_KEY", "secret-telegram-token")
    monkeypatch.setattr(advisor.shutil, "which", lambda name: "/fake/codex")
    decision = {
        "action": "HOLD",
        "parameters": {"stop_loss": 3, "trailing_profit": 4, "trailing_deviation": 2},
        "methods": ["ATR"],
        "timeframes": ["15m"],
        "reason": "Keep current protection.",
    }
    received = {}

    async def launch(*args, **kwargs):
        received.update(kwargs)

        async def communicate(prompt):
            received["prompt"] = prompt.decode()
            Path(args[args.index("--output-last-message") + 1]).write_text(
                json.dumps(decision)
            )
            return b"", b""

        return SimpleNamespace(returncode=0, communicate=communicate)

    monkeypatch.setattr(advisor.asyncio, "create_subprocess_exec", launch)
    result = await assess(config, {"symbol": "XBTUSDTM"}, None)
    assert result.action == "HOLD"
    assert "XBTUSDTM" in received["prompt"]
    assert "BINBOT_TERMINAL_API_TOKEN" not in received["env"]
    assert "TELEGRAM_BOT_KEY" not in received["env"]


def test_missing_production_endpoint_gives_deployment_instructions(config, monkeypatch):
    api = ProductionApi(config)
    monkeypatch.setattr(api, "request", Mock(return_value={"paths": {}}))
    with pytest.raises(ProductionApiError, match="Deploy"):
        api.check_market_endpoint()


def test_background_job_stays_local_and_does_not_persist_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        service,
        "sys",
        SimpleNamespace(platform="darwin", executable="/usr/local/bin/python"),
    )
    monkeypatch.setattr(service, "PLIST", tmp_path / "worker.plist")
    monkeypatch.setattr(service, "WORKFLOW_DIR", tmp_path)
    monkeypatch.setattr(service, "LOG", tmp_path / "worker.log")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/local/bin/codex")
    monkeypatch.setenv("BINBOT_TERMINAL_API_TOKEN", "private-production-token")
    monkeypatch.setenv("TELEGRAM_BOT_KEY", "private-telegram-token")
    monkeypatch.setattr(
        service,
        "service_status",
        Mock(
            side_effect=[
                {"running": False, "installed": False},
                {"running": True, "installed": True},
            ]
        ),
    )
    launch = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(service.subprocess, "run", launch)
    assert service.start_service()["running"] is True
    with service.PLIST.open("rb") as stream:
        job = plistlib.load(stream)
    assert job["ProgramArguments"][-2:] == ["ai_workflow.main", "run"]
    assert job["WorkingDirectory"] == str(tmp_path.parent)
    assert job["StandardOutPath"] == str(tmp_path / "worker.log")
    assert "BINBOT_TERMINAL_API_TOKEN" not in job["EnvironmentVariables"]
    assert "TELEGRAM_BOT_KEY" not in job["EnvironmentVariables"]
    launch.assert_called_once()


def test_starting_a_running_job_is_idempotent(monkeypatch):
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(
        service,
        "service_status",
        Mock(return_value={"running": True, "installed": True}),
    )
    launch = Mock()
    monkeypatch.setattr(service.subprocess, "run", launch)
    assert service.start_service()["running"] is True
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_timed_out_codex_assessment_terminates_its_process_group(
    config, tmp_path, monkeypatch
):
    (tmp_path / "prompt.md").write_text("Assess supplied data only.")
    monkeypatch.setattr(advisor, "WORKFLOW_DIR", tmp_path)
    monkeypatch.setattr(advisor.shutil, "which", lambda name: "/fake/codex")
    process = SimpleNamespace(returncode=None, pid=12345)

    async def communicate(data=None):
        if process.returncode is None:
            await asyncio.Event().wait()
        return b"", b""

    process.communicate = communicate
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(advisor.asyncio, "create_subprocess_exec", launch)

    def kill(pid, sig):
        process.returncode = 0

    terminate = Mock(side_effect=kill)
    monkeypatch.setattr(advisor.os, "killpg", terminate)
    with pytest.raises(TimeoutError):
        await assess(replace(config, codex_timeout=0.01), {}, None)
    assert terminate.call_args.args[0] == 12345


def test_uncovered_cvd_minutes_are_not_treated_as_usable_flow():
    now = time()
    payload = cvd_payload(now)
    for row in payload["data"]:
        row["covered_symbols"] = 0
        row["gap"] = True
        row["complete"] = False
    assert cvd_context(payload, now, symbol=True)["windows"]["60"]["coverage"] == 0


@pytest.mark.asyncio
async def test_worker_shutdown_cancels_assessment_before_waiting_for_approvals(
    config, store, monkeypatch
):
    runtime = WorkflowRuntime(config, Mock(), store)
    app = Mock()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def run(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr("ai_workflow.main.run_assessments", run)
    await runtime.start(app)
    await started.wait()
    runtime.request_stop(app)
    await runtime.stop(app)
    assert stopped.is_set()
    app.stop_running.assert_called_once()


@pytest.mark.asyncio
async def test_unanswered_proposal_is_reassessed_and_resent_after_its_response_window(
    config, bot, store, monkeypatch
):
    clock = [time()]
    for module in (worker, market_context):
        monkeypatch.setattr(module, "time", lambda: clock[0])
    monkeypatch.setattr("ai_workflow.telegram.time", lambda: clock[0])
    api = Mock()
    api.active_futures_bots.return_value = [bot]
    api.get_bot.return_value = bot
    api.market_snapshot.return_value = market_snapshot(clock[0])
    mock_production(api, clock[0], bot)
    decision = AdvisorDecision(
        action="UPDATE",
        parameters=ExitParameters(
            stop_loss=2.5, trailing_profit=4, trailing_deviation=1
        ),
        methods=["ATR"],
        timeframes=["15m"],
        reason="Fresh evidence supports tightening.",
    )
    model = AsyncMock(return_value=decision)
    monkeypatch.setattr(worker, "assess", model)
    transport = Mock(
        send_message=AsyncMock(
            side_effect=[SimpleNamespace(message_id=42), SimpleNamespace(message_id=43)]
        ),
        edit_message_reply_markup=AsyncMock(),
    )
    await assessment_cycle(config, api, store, transport, notify=True)
    original = store.recent_status()[0]
    clock[0] += 899
    await assessment_cycle(config, api, store, transport, notify=True)
    model.assert_awaited_once()
    clock[0] += 1
    await expire_due_proposals(transport, store, clock[0])
    assert store.recent_status()[0]["status"] == "expired"
    clock[0] += 1
    api.market_snapshot.return_value = market_snapshot(clock[0])
    mock_production(api, clock[0], bot)
    result = await assessment_cycle(config, api, store, transport, notify=True)
    assert result["proposals"] == 1
    assert model.await_count == 2
    assert transport.send_message.await_count == 2
    fresh = store.recent_status()[0]
    assert fresh["id"] != original["id"]
    assert fresh["expires_at"] == clock[0] + 900
    api.apply.assert_not_called()
