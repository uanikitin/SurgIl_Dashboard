"""extend pressure_mask types and methods v4 - add gdis, zero_all, note

Revision ID: pm3_extend_pressure_mask_v3
Revises: so001_segment
Create Date: 2026-07-22

Adds:
- correction_method: 'bridge_median', 'seasonal_reconstruct', 'zero_all', 'note'
- problem_type: 'gdis'

This migration handles multiple starting states:
- Database with v2 constraints (chk_mask_method_v2, chk_mask_problem_type_v2)
- Database with v3 constraints (idempotent, upgrades to v4)
- Database with v4 constraints already (idempotent, skips)
"""
from alembic import op
from sqlalchemy import text

revision = "pm3_extend_pressure_mask_v3"
down_revision = "so001_segment"
branch_labels = None
depends_on = None


def _constraint_exists(conn, constraint_name: str, table_name: str = "pressure_mask") -> bool:
    """Check if a constraint exists on the table."""
    result = conn.execute(text(
        "SELECT 1 FROM pg_constraint c "
        "JOIN pg_class t ON c.conrelid = t.oid "
        "WHERE c.conname = :name AND t.relname = :table"
    ), {"name": constraint_name, "table": table_name})
    return result.fetchone() is not None


def upgrade():
    conn = op.get_bind()

    # --- correction_method constraint ---
    # Target: v4 with 'note' method added
    if _constraint_exists(conn, "chk_mask_method_v4"):
        pass  # Already at v4
    else:
        # Drop v3 or v2 if they exist
        if _constraint_exists(conn, "chk_mask_method_v3"):
            op.drop_constraint("chk_mask_method_v3", "pressure_mask", type_="check")
        elif _constraint_exists(conn, "chk_mask_method_v2"):
            op.drop_constraint("chk_mask_method_v2", "pressure_mask", type_="check")
        # Create v4
        op.create_check_constraint(
            "chk_mask_method_v4",
            "pressure_mask",
            "correction_method IN ("
            "'median_1d', 'median_3d', 'delta_reconstruct', 'delta_noise', "
            "'interpolate', 'interpolate_noise', 'exclude', 'zero_flow', "
            "'bridge_median', 'seasonal_reconstruct', 'zero_all', 'note'"
            ")",
        )

    # --- problem_type constraint ---
    if _constraint_exists(conn, "chk_mask_problem_type_v3"):
        pass  # Already at v3
    else:
        if _constraint_exists(conn, "chk_mask_problem_type_v2"):
            op.drop_constraint("chk_mask_problem_type_v2", "pressure_mask", type_="check")
        op.create_check_constraint(
            "chk_mask_problem_type_v3",
            "pressure_mask",
            "problem_type IN ("
            "'hydrate', 'comm_loss', 'sensor_fault', 'manual', 'degradation', 'purge', "
            "'pipeline_maintenance', 'gsp_switch', 'well_shutdown', 'gdis'"
            ")",
        )


def downgrade():
    conn = op.get_bind()

    # --- problem_type constraint ---
    if _constraint_exists(conn, "chk_mask_problem_type_v3"):
        op.drop_constraint("chk_mask_problem_type_v3", "pressure_mask", type_="check")
    if not _constraint_exists(conn, "chk_mask_problem_type_v2"):
        op.create_check_constraint(
            "chk_mask_problem_type_v2",
            "pressure_mask",
            "problem_type IN ("
            "'hydrate', 'comm_loss', 'sensor_fault', 'manual', 'degradation', 'purge', "
            "'pipeline_maintenance', 'gsp_switch', 'well_shutdown'"
            ")",
        )

    # --- correction_method constraint ---
    if _constraint_exists(conn, "chk_mask_method_v4"):
        op.drop_constraint("chk_mask_method_v4", "pressure_mask", type_="check")
    if _constraint_exists(conn, "chk_mask_method_v3"):
        op.drop_constraint("chk_mask_method_v3", "pressure_mask", type_="check")
    if not _constraint_exists(conn, "chk_mask_method_v2"):
        op.create_check_constraint(
            "chk_mask_method_v2",
            "pressure_mask",
            "correction_method IN ("
            "'median_1d', 'median_3d', 'delta_reconstruct', 'delta_noise', "
            "'interpolate', 'interpolate_noise', 'exclude', 'zero_flow'"
            ")",
        )
