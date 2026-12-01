"""Regression tests for the exit-params agent skill rules.

The skill lives in .agents/skills/exit-params and is shared by Claude, Codex
and other agents. These tests protect its sizing and hold/update rules.
"""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / ".agents"
    / "skills"
    / "exit-params"
    / "analyze.py"
)
spec = spec_from_file_location("exit_params_analyze", SCRIPT)
assert spec is not None and spec.loader is not None
analyze = module_from_spec(spec)
spec.loader.exec_module(analyze)


@pytest.fixture
def credential_files(tmp_path, monkeypatch):
    for key in (
        "BINBOT_ENV_FILE",
        "BINBOT_API_BASE",
        "BINBOT_API_TOKEN",
        "BINBOT_TERMINAL_API_BASE_URL",
        "BINBOT_TERMINAL_API_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    binquant_env = tmp_path / "binquant.env"
    binquant_local = tmp_path / "binquant.env.local"
    binbot_env = tmp_path / "binbot.env"
    monkeypatch.setattr(analyze, "BINQUANT_ENV_PATHS", (binquant_env, binquant_local))
    monkeypatch.setattr(analyze, "DEFAULT_ENV_PATH", binbot_env)
    return binquant_env, binquant_local, binbot_env


def test_live_analysis_credentials_load_from_binquant_env_local(credential_files):
    binquant_env, binquant_local, binbot_env = credential_files
    binquant_env.write_text(
        "BINBOT_TERMINAL_API_BASE_URL=https://old.example.com\n"
        "BINBOT_TERMINAL_API_TOKEN=old-token\n"
    )
    binquant_local.write_text(
        'BINBOT_TERMINAL_API_BASE_URL="https://live.example.com/"\n'
        "BINBOT_TERMINAL_API_TOKEN='live-token'\n"
    )
    binbot_env.write_text("BACKEND_DOMAIN=http://localhost:8008\n")

    assert analyze.load_credentials() == ("https://live.example.com", "live-token")


def test_binbot_credentials_override_binquant_defaults(credential_files):
    _, binquant_local, binbot_env = credential_files
    binquant_local.write_text(
        "BINBOT_TERMINAL_API_BASE_URL=https://live.example.com\n"
        "BINBOT_TERMINAL_API_TOKEN=live-token\n"
    )
    binbot_env.write_text(
        "BINBOT_API_BASE=https://binbot.example.com\nBINBOT_API_TOKEN=binbot-token\n"
    )

    assert analyze.load_credentials() == ("https://binbot.example.com", "binbot-token")


@pytest.mark.parametrize(
    "base_key,token_key",
    [
        ("BINBOT_API_BASE", "BINBOT_API_TOKEN"),
        ("BINBOT_TERMINAL_API_BASE_URL", "BINBOT_TERMINAL_API_TOKEN"),
    ],
)
def test_environment_credentials_override_file_aliases(
    credential_files, monkeypatch, base_key, token_key
):
    _, _, binbot_env = credential_files
    binbot_env.write_text(
        "BINBOT_API_BASE=https://file.example.com\nBINBOT_API_TOKEN=file-token\n"
    )
    monkeypatch.setenv(base_key, "https://override.example.com/")
    monkeypatch.setenv(token_key, "env-token")

    assert analyze.load_credentials() == ("https://override.example.com", "env-token")


def test_explicit_env_file_selects_only_that_file(credential_files, monkeypatch):
    _, binquant_local, binbot_env = credential_files
    binquant_local.write_text(
        "BINBOT_TERMINAL_API_BASE_URL=https://live.example.com\n"
        "BINBOT_TERMINAL_API_TOKEN=live-token\n"
    )
    binbot_env.write_text(
        "BINBOT_API_BASE=https://selected.example.com\nBINBOT_API_TOKEN=selected-token\n"
    )
    monkeypatch.setenv("HOME", str(binbot_env.parent))
    monkeypatch.setenv("BINBOT_ENV_FILE", "~/binbot.env")

    assert analyze.load_credentials() == (
        "https://selected.example.com",
        "selected-token",
    )


def test_incomplete_explicit_env_file_requires_its_own_credentials(
    credential_files, monkeypatch
):
    _, binquant_local, binbot_env = credential_files
    binquant_local.write_text(
        "BINBOT_TERMINAL_API_BASE_URL=https://live.example.com\n"
        "BINBOT_TERMINAL_API_TOKEN=live-token\n"
    )
    binbot_env.write_text("BINBOT_TERMINAL_API_BASE_URL=https://selected.example.com\n")
    monkeypatch.setenv("BINBOT_ENV_FILE", str(binbot_env))

    with pytest.raises(SystemExit, match="Missing API credentials"):
        analyze.load_credentials()


def candle(open_time: int, high: float, low: float) -> list[float]:
    return [open_time, (high + low) / 2, high, low, (high + low) / 2]


def active_bot(**overrides) -> dict:
    bot = {
        "status": "active",
        "stop_loss": 3.5,
        "trailing_profit": 4.5,
        "trailing_deviation": 2.5,
        "deal": {"position_size_order": None, "trailing_stop_loss_price": 0},
    }
    bot.update(overrides)
    return bot


def test_stop_scales_with_the_recent_candle_range():
    values = analyze.recommend(4.98)

    assert values == {
        "stop_loss": 4.0,
        "trailing_profit": 5.0,
        "trailing_deviation": 3.0,
    }


def test_quiet_market_values_stay_inside_the_bounds():
    values = analyze.recommend(0.8)

    assert values == {
        "stop_loss": 1.5,
        "trailing_profit": 2.0,
        "trailing_deviation": 1.0,
    }


@pytest.mark.parametrize("median_range", [0.3, 0.8, 2.0, 4.28, 4.98, 9.0, 20.0])
def test_trailing_locks_at_least_one_point_of_profit(median_range):
    values = analyze.recommend(median_range)

    assert (
        values["trailing_profit"] - values["trailing_deviation"]
        >= analyze.MIN_LOCKED_PROFIT
    )
    assert values["stop_loss"] <= analyze.STOP_BOUNDS[1]
    assert values["trailing_profit"] <= analyze.PROFIT_BOUNDS[1]


def test_values_that_fit_the_market_are_left_alone():
    rec = analyze.recommend(4.28)
    bot = active_bot(stop_loss=3.0, trailing_profit=5.0, trailing_deviation=3.0)

    result = analyze.decide(rec, bot, "short", "neutral", "neutral")

    assert result["verdict"] == "HOLD"
    assert result["values"] == {
        "stop_loss": 3.0,
        "trailing_profit": 5.0,
        "trailing_deviation": 3.0,
    }


def test_adverse_structure_only_tightens_never_widens():
    rec = {"stop_loss": 3.5, "trailing_profit": 4.5, "trailing_deviation": 2.5}
    bot = active_bot(stop_loss=2.0, trailing_profit=6.0, trailing_deviation=4.0)

    result = analyze.decide(rec, bot, "short", "adverse", "neutral")

    assert result["verdict"] == "TIGHTEN"
    assert result["values"] == {
        "stop_loss": 2.0,
        "trailing_profit": 4.5,
        "trailing_deviation": 2.5,
    }


def test_armed_trailing_stop_is_never_widened_when_the_market_gets_wider():
    rec = {"stop_loss": 6.0, "trailing_profit": 6.0, "trailing_deviation": 5.0}
    bot = active_bot(
        stop_loss=2.0,
        trailing_profit=3.0,
        trailing_deviation=1.5,
        deal={"position_size_order": None, "trailing_stop_loss_price": 0.79},
    )

    result = analyze.decide(rec, bot, "short", "neutral", "neutral")

    assert result["verdict"] == "HOLD"
    assert result["values"] == {
        "stop_loss": 2.0,
        "trailing_profit": 3.0,
        "trailing_deviation": 1.5,
    }


def test_pending_dynamic_sizing_order_freezes_parameters():
    rec = {"stop_loss": 1.5, "trailing_profit": 2.0, "trailing_deviation": 1.0}
    bot = active_bot(deal={"position_size_order": {"client_oid": "x"}})

    result = analyze.decide(rec, bot, "short", "adverse", "adverse")

    assert result["verdict"] == "FREEZE"
    assert result["values"]["stop_loss"] == bot["stop_loss"]


def test_bot_without_a_position_gets_the_rule_values():
    rec = analyze.recommend(4.28)

    result = analyze.decide(
        rec, active_bot(status="inactive"), "short", "adverse", "neutral"
    )

    assert result["verdict"] == "PRE-ENTRY"
    assert result["values"] == rec


def test_changes_below_the_order_replace_threshold_are_skipped():
    rec = {"stop_loss": 3.5, "trailing_profit": 4.5, "trailing_deviation": 2.5}
    bot = active_bot(stop_loss=3.5, trailing_profit=4.5, trailing_deviation=2.6)

    result = analyze.decide(rec, bot, "short", "adverse", "neutral")

    assert result["verdict"] == "HOLD"


def test_lower_high_is_favorable_for_a_short_and_adverse_for_a_long():
    # Fractal highs at index 3 (1.0) and index 9 (0.9): a lower high.
    highs = [0.5, 0.6, 0.7, 1.0, 0.7, 0.6, 0.5, 0.6, 0.7, 0.9, 0.7, 0.6, 0.5]
    lows = [h - 0.1 for h in highs]
    bars = [candle(i, h, low) for i, (h, low) in enumerate(zip(highs, lows))]

    short = analyze.structure(bars, "short")
    long = analyze.structure(bars, "long")

    assert short["lower_high"] is True
    assert short["label"] in {"favorable", "mixed"}
    assert long["label"] in {"adverse", "mixed"}
