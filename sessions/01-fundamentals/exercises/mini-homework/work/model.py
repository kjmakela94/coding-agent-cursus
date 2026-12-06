"""Mini homework · Weekly staffing model on HiGHS through highspy."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import highspy


def _to_number(value: float) -> int | float:
    rounded = round(value)
    if abs(value - rounded) < 1e-9:
        return int(rounded)
    return float(value)


def solve() -> dict[str, object]:
    base_dir = Path(__file__).resolve().parent.parent
    data_path = base_dir / "data" / "demand.csv"

    with data_path.open(newline="", encoding="utf-8") as f:
        rows = [(row["day"], int(row["demand"])) for row in csv.DictReader(f)]

    n_days = len(rows)
    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("mip_rel_gap", 0.0)

    x_cols: list[int] = []
    for i in range(n_days):
        col = h.getNumCol()
        h.addCol(1.0, 0.0, highspy.kHighsInf, 0, [], [])
        h.changeColIntegrality(col, highspy.HighsVarType.kInteger)
        x_cols.append(col)

    # Each employee works 5 consecutive days starting on day s:
    # day d is covered by start days (d - k) % n_days for k in 0..4.
    for d, (_day_name, demand) in enumerate(rows):
        cover_cols = [x_cols[(d - k) % n_days] for k in range(5)]
        h.addRow(
            float(demand),
            highspy.kHighsInf,
            len(cover_cols),
            cover_cols,
            [1.0] * len(cover_cols),
        )

    h.run()
    col_value = h.getSolution().col_value

    return {
        "objective": _to_number(float(h.getObjectiveValue())),
        "start": {
            day_name: _to_number(float(col_value[x_cols[i]]))
            for i, (day_name, _demand) in enumerate(rows)
        },
    }


if __name__ == "__main__":
    base_dir = Path(__file__).resolve().parent.parent
    solution = solve()
    out_path = base_dir / "solution.json"
    out_path.write_text(json.dumps(solution, indent=2) + "\n", encoding="utf-8")
    print(f"objective {solution['objective']}; wrote {out_path}")
