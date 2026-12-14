"""conversation delegated

Adds ``conversations.delegated`` (#582): a thread a delegate caller
(conductor) opened, left out of PCC's chat list and closed to anyone but a
delegate. A plain ``add_column`` with a server default, as in
``c4a91e7d52b3``: SQLite adds a NOT NULL column with a default in place.

Backfill: a thread is marked when it holds a sign only a delegate run leaves,
either a user turn with an ``Idempotency-Key`` (only delegate callers send
one, since #502) or an assistant turn that is the delegate handoff (code-built
for delegate runs only, since #482). Delegate threads from before #482 carry
neither and stay unmarked; they can't be told apart from the person's own.

Revision ID: 47b2953c502e
Revises: c4a91e7d52b3
Create Date: 2026-12-13 22:05:15

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "47b2953c502e"
down_revision: Union[str, None] = "c4a91e7d52b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The opening of ``narration.HANDOFF_HEAD`` as #482 wrote it, kept here so a
# later edit to the live string can't change what this revision matched.
_HANDOFF_PREFIX = "PCC's record of this run (built by the app from its tool results"


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("delegated", sa.Boolean(), server_default="0", nullable=False),
    )
    op.execute(
        sa.text(
            "UPDATE conversations SET delegated = 1 WHERE id IN ("
            " SELECT conversation_id FROM conversation_messages"
            " WHERE (role = 'user' AND idempotency_key IS NOT NULL)"
            " OR (role = 'assistant' AND substr(content, 1, :n) = :prefix))"
        ).bindparams(n=len(_HANDOFF_PREFIX), prefix=_HANDOFF_PREFIX)
    )


def downgrade() -> None:
    op.drop_column("conversations", "delegated")
