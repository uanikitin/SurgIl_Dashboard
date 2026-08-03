#!/usr/bin/env python3
"""
Обновление constraints для pressure_mask до v4.
Добавляет: gdis (problem_type), zero_all и note (correction_method).

Запуск: python scripts/update_mask_constraints.py
"""
import sys
from pathlib import Path

# Add parent to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text
from backend.db import engine


def main():
    with engine.begin() as conn:
        # Check current constraints
        result = conn.execute(text("""
            SELECT conname, pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conrelid = 'pressure_mask'::regclass AND contype = 'c'
        """))
        constraints = {row[0]: row[1] for row in result}

        print("Текущие constraints:")
        for name, defn in constraints.items():
            print(f"  {name}: {defn[:80]}...")
        print()

        # Update correction_method constraint to v4
        if "chk_mask_method_v4" in constraints:
            print("✓ chk_mask_method_v4 уже существует")
        else:
            # Drop old versions
            for old in ("chk_mask_method_v3", "chk_mask_method_v2", "chk_mask_method"):
                if old in constraints:
                    print(f"  Удаляю {old}...")
                    conn.execute(text(f"ALTER TABLE pressure_mask DROP CONSTRAINT {old}"))

            print("  Создаю chk_mask_method_v4...")
            conn.execute(text("""
                ALTER TABLE pressure_mask ADD CONSTRAINT chk_mask_method_v4
                CHECK (correction_method IN (
                    'median_1d', 'median_3d', 'delta_reconstruct', 'delta_noise',
                    'interpolate', 'interpolate_noise', 'exclude', 'zero_flow',
                    'bridge_median', 'seasonal_reconstruct', 'zero_all', 'note'
                ))
            """))
            print("✓ chk_mask_method_v4 создан")

        # Update problem_type constraint to v3
        if "chk_mask_problem_type_v3" in constraints:
            print("✓ chk_mask_problem_type_v3 уже существует")
        else:
            for old in ("chk_mask_problem_type_v2", "chk_mask_problem_type"):
                if old in constraints:
                    print(f"  Удаляю {old}...")
                    conn.execute(text(f"ALTER TABLE pressure_mask DROP CONSTRAINT {old}"))

            print("  Создаю chk_mask_problem_type_v3...")
            conn.execute(text("""
                ALTER TABLE pressure_mask ADD CONSTRAINT chk_mask_problem_type_v3
                CHECK (problem_type IN (
                    'hydrate', 'comm_loss', 'sensor_fault', 'manual', 'degradation', 'purge',
                    'pipeline_maintenance', 'gsp_switch', 'well_shutdown', 'gdis'
                ))
            """))
            print("✓ chk_mask_problem_type_v3 создан")

        print("\nГотово! Теперь можно создавать маски с типами gdis, zero_all, note.")


if __name__ == "__main__":
    main()
