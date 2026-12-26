"""Collector connection lifetime and reconstruction of in-memory checkpoints."""

import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import Connection

from api.databases.crud.cvd_crud import acquire_cvd_owner, load_cvd_checkpoint
from api.databases.utils import engine
from cronjobs.cvd.flow import Bucket, Flow, LATE_SECONDS, Minute


def restore(connection: Connection, flow: Flow) -> None:
    cutoff = flow.started_ns // 60_000_000_000 * 60 - LATE_SECONDS
    for row in load_cvd_checkpoint(connection, flow.source, cutoff):
        flow.last_trade_ns = max(flow.last_trade_ns, row["last_trade_ns"])
        flow.replay_cutoffs[row["symbol"]] = max(
            flow.replay_cutoffs.get(row["symbol"], 0), row["last_trade_ns"]
        )
        # Restart uncertainty is permanent for these minutes.
        flow.minutes.setdefault(row["minute"], Minute({})).symbols[row["symbol"]] = (
            Bucket(
                row["multiplier"],
                row["buy"],
                row["sell"],
                False,
                row["last_trade_ns"],
            )
        )


@asynccontextmanager
async def owner_connection():
    connection = await asyncio.to_thread(engine.connect)
    try:
        await asyncio.to_thread(acquire_cvd_owner, connection)
        yield connection
    finally:
        try:
            await asyncio.to_thread(connection.invalidate)
        finally:
            connection.close()
