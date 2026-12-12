"""Persist and backfill historical peak worker concurrency.

Revision ID: 486df5c3db11
Revises: c36e60cf7b31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "486df5c3db11"
down_revision: str | Sequence[str] | None = "c36e60cf7b31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the counter and reconstruct it from retained lease intervals."""

    op.add_column(
        "campaign",
        sa.Column(
            "peak_active_workers",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.create_check_constraint(
        "campaign_peak_workers_nonnegative",
        "campaign",
        "peak_active_workers >= 0",
    )
    op.execute(
        sa.text(
            """
            WITH assignment_events AS (
                SELECT work_unit.campaign_id AS campaign_id,
                       assignment.leased_at AS event_at,
                       1 AS change
                  FROM assignment
                  JOIN work_unit ON work_unit.id = assignment.work_unit_id
                UNION ALL
                SELECT work_unit.campaign_id AS campaign_id,
                       CASE
                         WHEN assignment.completed_at IS NOT NULL
                              AND assignment.completed_at < assignment.lease_expires_at
                           THEN assignment.completed_at
                         ELSE assignment.lease_expires_at
                       END AS event_at,
                       -1 AS change
                  FROM assignment
                  JOIN work_unit ON work_unit.id = assignment.work_unit_id
            ), running_totals AS (
                SELECT campaign_id,
                       SUM(change) OVER (
                           PARTITION BY campaign_id
                           ORDER BY event_at, change
                           ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                       ) AS active_workers
                  FROM assignment_events
            ), campaign_peaks AS (
                SELECT campaign_id, MAX(active_workers) AS peak_active_workers
                  FROM running_totals
                 GROUP BY campaign_id
            )
            UPDATE campaign
               SET peak_active_workers = COALESCE(
                   (SELECT campaign_peaks.peak_active_workers
                      FROM campaign_peaks
                     WHERE campaign_peaks.campaign_id = campaign.id),
                   0
               )
            """
        )
    )
    op.alter_column("campaign", "peak_active_workers", server_default=None)


def downgrade() -> None:
    """Remove the derived peak counter."""

    op.drop_constraint("campaign_peak_workers_nonnegative", "campaign", type_="check")
    op.drop_column("campaign", "peak_active_workers")
