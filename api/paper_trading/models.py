"""Paper bot responses.

A paper bot is a bot plus the funding its position would have paid, which the
shared DealModel does not carry.
"""

from typing import Any

from pybinbot import BotModel, DealModel
from pydantic import BaseModel, Field


class PaperDealModel(DealModel):
    total_funding: float = Field(
        default=0, description="Funding paid (negative) or received, in fiat"
    )


class PaperBotModel(BotModel):
    deal: PaperDealModel = Field(default_factory=PaperDealModel)

    @classmethod
    def dump_from_table(cls, bot: Any) -> "PaperBotModel":
        model = BotModel.dump_from_table(bot)
        return cls.model_construct(
            **{
                **dict(model),
                "deal": PaperDealModel(
                    **model.deal.model_dump(), total_funding=bot.deal.total_funding
                ),
            }
        )


class PaperBotResponse(BaseModel):
    message: str
    error: int = Field(default=0)
    data: PaperBotModel | None = None


class PaperBotListResponse(BaseModel):
    message: str
    error: int = Field(default=0)
    data: list[PaperBotModel] = Field(default_factory=list)
