"""Minimal normalized, replayable membership facts without raw webhook payloads."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "010_membership_events"
down_revision = "009_session_boundary"
branch_labels = None
depends_on = None


def upgrade():
    # Historical 001 creates tables from current ORM metadata on a fresh database.
    table = "billing_webhook_events"
    inspector = sa.inspect(op.get_bind())
    columns = {row["name"]: row for row in inspector.get_columns(table)}
    for key, expected in (("membership_digest", sa.String(64)), ("transition_json", JSONB())):
        if key not in columns:
            op.add_column(table, sa.Column(key, expected, nullable=True))
        elif not columns[key]["nullable"] or str(columns[key]["type"]) != str(expected):
            raise RuntimeError("Incompatible billing transition column.")
    index = "ix_billing_webhook_events_membership_digest"
    indexes = {row["name"]: row for row in inspector.get_indexes(table)}
    if index not in indexes:
        op.create_index(index, table, ["membership_digest"])
    elif indexes[index]["column_names"] != ["membership_digest"] or indexes[index]["unique"]:
        raise RuntimeError("Incompatible billing transition index.")


def downgrade():
    raise RuntimeError("An automatic downgrade would discard outstanding subscription transitions.")
