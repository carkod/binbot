import logging
from dataclasses import dataclass

from streaming.strategies.base import (
    BaseLifecycleStrategy,
    LifecycleContext,
    LifecyclePolicy,
    LifecycleSignal,
    LifecycleStrategy,
)
from streaming.strategies.top_gainer_short import TopGainerShortLifecycleStrategy


@dataclass(frozen=True)
class LifecycleEvaluation:
    policy: LifecyclePolicy
    signal: LifecycleSignal


class LifecycleContextEvaluator:
    STRATEGY_TYPES = (TopGainerShortLifecycleStrategy,)
    STRATEGY_REGISTRY = {
        algorithm_name: strategy_type
        for strategy_type in STRATEGY_TYPES
        for algorithm_name in strategy_type.algorithm_names
    }

    @classmethod
    def resolve(cls, algorithm_name: str) -> LifecycleStrategy:
        strategy_type = cls.STRATEGY_REGISTRY.get(algorithm_name)
        if strategy_type is not None:
            return strategy_type()
        return BaseLifecycleStrategy()

    def evaluate(self, context: LifecycleContext) -> LifecycleEvaluation:
        strategy = self.resolve(context.bot.name)
        try:
            signal = strategy.signal(context)
        except Exception:
            logging.exception(
                "Lifecycle strategy %s raised while processing %s; "
                "continuing without strategy mutations for this tick.",
                context.bot.name,
                context.bot.pair,
            )
            signal = LifecycleSignal(
                log_messages=(
                    f"Lifecycle strategy {context.bot.name} failed; "
                    "skipping strategy-specific mutations for this tick.",
                )
            )
        return LifecycleEvaluation(policy=strategy.policy, signal=signal)
