# Bot status

The bot `status` enum has six stored values. `all` is a query filter.

| Status | Meaning |
| --- | --- |
| `inactive` | Saved configuration that is not trading, including expired conditional entries. |
| `pending` | Waiting for an exchange entry fill, or for a free execution slot before a conditional entry order is submitted. |
| `active` | Managing a confirmed position, or reconciling its close and remaining exit orders. |
| `completed` | The position closed, closing fills were recorded, and native protection was retired. |
| `error` | An execution or reconciliation failure requires attention. |
| `closed` | A failed conditional-entry candidate archived for analysis. |

Conditional candidates become `inactive` if they expire before submission.
After submission, Binbot sets the bot to `inactive` once cancellation and
reconciliation confirm zero fills and a flat position. The bot retains its
order history and logs the reason for the status change. Use a new bot to submit
another order after a submitted entry expires. Partial fills and uncertain
exchange outcomes remain available for reconciliation.

A conditional candidate that cannot afford the minimum contract becomes `closed`.

Closing preserves the bot, signal link, deal, orders, entry configuration, and
timestamped reason in its logs. It does not represent a completed trade and does
not permit reactivation. There is no separate `archived` enum value.

Bot GET endpoints hide closed candidates by default, including `status=all`.
Use `status=closed` on the list endpoints to retrieve only closed candidates,
or `include_closed=true` to include them in lists, ID/symbol lookups, and algorithm
rankings. An explicit status filter continues to take precedence over
`include_closed`. Active-pair queries always return only active/pending bots.

Install `pybinbot` from PyPI. Version 2.1.2 lacks `Status.closed`; publish an
updated PyPI release containing both `Status.closed` and the last-price order
changes, then upgrade binbot's minimum dependency version and lockfile to that
release. Do not use local-path, editable, or Git source overrides.
Apply the closed-status Alembic migration before deploying API/streaming workers.
Its upgrade safely replays when the enum value already exists. Downgrade retains
the value and archived records because PostgreSQL cannot remove one enum value
without rebuilding its type and rewriting dependent data.
