from typing import cast

from streaming.context_evaluator import LifecycleContextEvaluator
from streaming.strategies.base import BaseLifecycleStrategy, LifecycleContext
from streaming.strategies.top_gainer_short import TopGainerShortLifecycleStrategy


def test_strategy_dispatch_retains_only_binquant_top_gainer_short_adapter():
    assert isinstance(
        LifecycleContextEvaluator.resolve("top_gainer_short"),
        TopGainerShortLifecycleStrategy,
    )

    fallback = LifecycleContextEvaluator.resolve("dark_knight")
    assert type(fallback) is BaseLifecycleStrategy
    assert fallback.signal(cast(LifecycleContext, object())).parameter_update is None
