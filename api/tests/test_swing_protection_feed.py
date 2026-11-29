from typing import Any
from concurrent.futures import Future
from unittest.mock import Mock

from pybinbot import Position

from streaming.swing_protection import SwingProtectionFeed

NOW_MS = 1_800_000_000_000


def rows(interval, *, wide=False):
    highs = [100.0] * 7 + [100, 101, 106.35 if wide else 102, 101, 100]
    result = []
    previous_close = highs[0] - 0.1
    for i, high in enumerate(highs):
        result.append(
            [
                NOW_MS - (12 - i) * interval * 60000,
                previous_close,
                max(high, previous_close),
                min(high - 0.2, previous_close),
                high - 0.1,
                10,
                NOW_MS - (11 - i) * interval * 60000 - 1,
            ]
        )
        previous_close = high - 0.1
    return result


def feed_with_pending_reads():
    feed = SwingProtectionFeed(Mock())
    feed.close()
    feed.executor = Mock()
    feed.executor.submit.side_effect = lambda *args, **kwargs: Future()
    return feed


def resolve(feed, *, symbol="NESUSDTM", wide=True):
    return feed.resolve(
        candles=rows(15, wide=wide),
        symbol=symbol,
        position=Position.short,
        reference_price=100,
        now_ms=NOW_MS,
        price_precision=4,
        not_before_ms=NOW_MS - 3600000,
        max_distance_pct=2.5,
    )


def test_valid_fifteen_minute_protection_uses_no_background_requests():
    feed = feed_with_pending_reads()
    candidate = resolve(feed, wide=False)
    assert candidate is not None and candidate.interval_minutes == 15
    feed.executor.submit.assert_not_called()


def test_pending_smaller_candles_return_without_waiting_or_resubmitting():
    feed = feed_with_pending_reads()
    assert resolve(feed) is None
    assert resolve(feed) is None
    assert len(feed.requests) == 1
    feed.executor.submit.assert_called_once()
    request = next(iter(feed.requests.values()))
    assert not request.done()
    request.set_result(rows(5))
    candidate = resolve(feed)
    assert candidate is not None and candidate.interval_minutes == 5


def test_refinement_reaches_one_minute_only_after_five_minute_swing_fails():
    feed = feed_with_pending_reads()
    assert resolve(feed) is None
    next(iter(feed.requests.values())).set_result(rows(5, wide=True))
    assert resolve(feed) is None
    feed.requests[("NESUSDTM", 1, NOW_MS // 60000)].set_result(rows(1))
    candidate = resolve(feed)
    assert candidate is not None and candidate.interval_minutes == 1
    assert feed.executor.submit.call_count == 2


def test_exchange_failure_does_not_block_protection_or_retry_every_tick():
    feed = feed_with_pending_reads()
    assert resolve(feed) is None
    next(iter(feed.requests.values())).set_exception(
        RuntimeError("exchange unavailable")
    )
    assert resolve(feed) is None
    assert resolve(feed) is None
    assert (
        feed.executor.submit.call_count == 1
    )  # Failed 5m cached; keep existing protection.


def test_multiple_bots_cannot_queue_unbounded_exchange_requests():
    feed = feed_with_pending_reads()
    assert resolve(feed, symbol="AUSDTM") is None
    assert resolve(feed, symbol="BUSDTM") is None
    assert resolve(feed, symbol="CUSDTM") is None
    assert feed.executor.submit.call_count == 2


def test_gapped_one_minute_history_returns_a_bounded_coarser_stop():
    feed = feed_with_pending_reads()
    coarse, five, fine = rows(15), rows(5), rows(1)
    coarse[9][3] = five[9][3] = 95
    fine.pop(-4)
    kwargs: dict[str, Any] = dict(
        candles=coarse,
        symbol="NESUSDTM",
        position=Position.short,
        reference_price=100,
        now_ms=NOW_MS,
        price_precision=4,
        not_before_ms=NOW_MS - 3600000,
        max_distance_pct=2.5,
    )
    assert feed.resolve(**kwargs) is None
    feed.requests[("NESUSDTM", 5, NOW_MS // 300000)].set_result(five)
    assert feed.resolve(**kwargs) is None
    feed.requests[("NESUSDTM", 1, NOW_MS // 60000)].set_result(fine)
    candidate = feed.resolve(**kwargs)
    assert candidate is not None
    assert candidate.interval_minutes == 5
    assert 0 < candidate.distance_pct <= 2.5
