"""Add spectral_reconstruct to correction_method constraint.

Revision ID: pm_method_v5
Revises:
Create Date: 2026-08-04
"""
from alembic import op

revision = 'pm_method_v5'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Drop old constraint
    op.drop_constraint('chk_mask_method_v4', 'pressure_mask', type_='check')

    # Create new constraint with spectral_reconstruct
    op.create_check_constraint(
        'chk_mask_method_v5',
        'pressure_mask',
        "correction_method IN ("
        "'median_1d', 'median_3d', 'delta_reconstruct', 'delta_noise', "
        "'interpolate', 'interpolate_noise', 'exclude', 'zero_flow', "
        "'bridge_median', 'seasonal_reconstruct', 'spectral_reconstruct', "
        "'zero_all', 'note'"
        ")"
    )


def downgrade() -> None:
    op.drop_constraint('chk_mask_method_v5', 'pressure_mask', type_='check')

    op.create_check_constraint(
        'chk_mask_method_v4',
        'pressure_mask',
        "correction_method IN ("
        "'median_1d', 'median_3d', 'delta_reconstruct', 'delta_noise', "
        "'interpolate', 'interpolate_noise', 'exclude', 'zero_flow', "
        "'bridge_median', 'seasonal_reconstruct', 'zero_all', 'note'"
        ")"
    )
