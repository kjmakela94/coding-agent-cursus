"""P01 model: EV linehaul scheduling and charging."""

from __future__ import annotations

import csv
import json
import time
from dataclasses import dataclass
from pathlib import Path

import highspy

DATA_DIR = Path(__file__).parent / "data"

NUM_SLOTS = 48
SLOT_MINUTES = 30
DAY_MINUTES = NUM_SLOTS * SLOT_MINUTES
SRC = "__SRC__"
SNK = "__SNK__"


@dataclass(frozen=True)
class Trip:
    trip_id: str
    origin: str
    destination: str
    start_min: int
    end_min: int
    energy_kwh: float
    cancel_penalty: float


@dataclass(frozen=True)
class Vehicle:
    vehicle_id: str
    home_depot: str
    min_soc: float
    initial_soc: float
    max_soc: float
    max_charge_kw: float
    maint_start: int | None
    maint_end: int | None


@dataclass(frozen=True)
class Depot:
    depot_id: str
    chargers_slow: int
    chargers_fast: int
    slow_kw: float
    fast_kw: float

    def count(self, charger_type: str) -> int:
        return self.chargers_slow if charger_type == "slow" else self.chargers_fast

    def kw(self, charger_type: str) -> float:
        return self.slow_kw if charger_type == "slow" else self.fast_kw


@dataclass(frozen=True)
class Arc:
    u: str
    w: str
    dh_start: int
    dh_min: int
    dh_kwh: float
    wait_depot: str
    wait_start: int
    wait_end: int


def _parse_hhmm(value: str) -> int:
    hours_s, mins_s = value.strip().split(":")
    return int(hours_s) * 60 + int(mins_s)


def _overlaps(a: int, b: int, c: int, d: int) -> bool:
    return a < b and c < d and a < d and c < b


def _load_instance(data_dir: Path):
    with (data_dir / "trips.csv").open(newline="", encoding="utf-8") as f:
        trips = [
            Trip(
                trip_id=row["trip_id"],
                origin=row["origin_depot"],
                destination=row["destination_depot"],
                start_min=_parse_hhmm(row["start_time"]),
                end_min=_parse_hhmm(row["end_time"]),
                energy_kwh=float(row["energy_kwh"]),
                cancel_penalty=float(row["cancel_penalty"]),
            )
            for row in csv.DictReader(f)
        ]
    trips.sort(key=lambda t: (t.start_min, t.end_min, t.trip_id))

    with (data_dir / "vehicles.csv").open(newline="", encoding="utf-8") as f:
        vehicles = []
        for row in csv.DictReader(f):
            ms = row["maintenance_start"].strip()
            me = row["maintenance_end"].strip()
            vehicles.append(
                Vehicle(
                    vehicle_id=row["vehicle_id"],
                    home_depot=row["home_depot"],
                    min_soc=float(row["min_soc_kwh"]),
                    initial_soc=float(row["initial_soc_kwh"]),
                    max_soc=float(row["max_soc_kwh"]),
                    max_charge_kw=float(row["max_charge_kw"]),
                    maint_start=_parse_hhmm(ms) if ms and me else None,
                    maint_end=_parse_hhmm(me) if ms and me else None,
                )
            )

    with (data_dir / "depots.csv").open(newline="", encoding="utf-8") as f:
        depots = {
            row["depot"]: Depot(
                depot_id=row["depot"],
                chargers_slow=int(row["chargers_slow"]),
                chargers_fast=int(row["chargers_fast"]),
                slow_kw=float(row["slow_kw"]),
                fast_kw=float(row["fast_kw"]),
            )
            for row in csv.DictReader(f)
        }

    with (data_dir / "deadhead_minutes.csv").open(newline="", encoding="utf-8") as f:
        deadheads: dict[tuple[str, str], tuple[int, float]] = {
            (row["from_depot"], row["to_depot"]): (
                int(row["minutes"]),
                float(row["energy_kwh"]),
            )
            for row in csv.DictReader(f)
        }

    with (data_dir / "tariff_blocks.csv").open(newline="", encoding="utf-8") as f:
        blocks = [
            (
                _parse_hhmm(row["start_time"]),
                _parse_hhmm(row["end_time"]),
                float(row["price_per_kwh"]),
            )
            for row in csv.DictReader(f)
        ]

    slot_prices: list[float] = []
    for t in range(NUM_SLOTS):
        s_start = t * SLOT_MINUTES
        s_end = (t + 1) * SLOT_MINUTES
        price = next(
            p for b_start, b_end, p in blocks if b_start <= s_start and s_end <= b_end
        )
        slot_prices.append(price)

    with (data_dir / "parameters.csv").open(newline="", encoding="utf-8") as f:
        params = {row["parameter"]: float(row["value"]) for row in csv.DictReader(f)}

    return trips, vehicles, depots, deadheads, slot_prices, params


def _overlaps_maint(start: int, end: int, v: Vehicle) -> bool:
    if v.maint_start is None or v.maint_end is None:
        return False
    return _overlaps(start, end, v.maint_start, v.maint_end)


def _build_vehicle_dag(
    v: Vehicle,
    trips: list[Trip],
    deadheads: dict[tuple[str, str], tuple[int, float]],
) -> tuple[list[Trip], list[Arc]]:
    valid_trips: list[Trip] = []
    for trip in trips:
        if _overlaps_maint(trip.start_min, trip.end_min, v):
            continue
        dh_to_min, _ = deadheads[(v.home_depot, trip.origin)]
        dh_home_min, _ = deadheads[(trip.destination, v.home_depot)]
        if dh_to_min > trip.start_min:
            continue
        if trip.end_min + dh_home_min > DAY_MINUTES:
            continue
        valid_trips.append(trip)

    arcs: list[Arc] = [
        Arc(
            u=SRC,
            w=SNK,
            dh_start=0,
            dh_min=0,
            dh_kwh=0.0,
            wait_depot=v.home_depot,
            wait_start=0,
            wait_end=DAY_MINUTES,
        )
    ]

    for trip in valid_trips:
        dh_min, dh_kwh = deadheads[(v.home_depot, trip.origin)]
        if not _overlaps_maint(0, dh_min, v):
            arcs.append(
                Arc(
                    u=SRC,
                    w=trip.trip_id,
                    dh_start=0,
                    dh_min=dh_min,
                    dh_kwh=dh_kwh,
                    wait_depot=trip.origin,
                    wait_start=dh_min,
                    wait_end=trip.start_min,
                )
            )

        dh_home_min, dh_home_kwh = deadheads[(trip.destination, v.home_depot)]
        if not _overlaps_maint(trip.end_min, trip.end_min + dh_home_min, v):
            arcs.append(
                Arc(
                    u=trip.trip_id,
                    w=SNK,
                    dh_start=trip.end_min,
                    dh_min=dh_home_min,
                    dh_kwh=dh_home_kwh,
                    wait_depot=v.home_depot,
                    wait_start=trip.end_min + dh_home_min,
                    wait_end=DAY_MINUTES,
                )
            )

    for idx_i, trip_i in enumerate(valid_trips):
        for trip_j in valid_trips[idx_i + 1 :]:
            dh_min, dh_kwh = deadheads[(trip_i.destination, trip_j.origin)]
            arrive = trip_i.end_min + dh_min
            if arrive > trip_j.start_min:
                continue
            if _overlaps_maint(trip_i.end_min, arrive, v):
                continue
            arcs.append(
                Arc(
                    u=trip_i.trip_id,
                    w=trip_j.trip_id,
                    dh_start=trip_i.end_min,
                    dh_min=dh_min,
                    dh_kwh=dh_kwh,
                    wait_depot=trip_j.origin,
                    wait_start=arrive,
                    wait_end=trip_j.start_min,
                )
            )

    # Prune any trip lacking an incoming or outgoing arc to fixed point.
    valid_ids = {t.trip_id for t in valid_trips}
    while True:
        has_in = {a.w for a in arcs if a.w in valid_ids}
        has_out = {a.u for a in arcs if a.u in valid_ids}
        keep_ids = has_in & has_out
        if keep_ids == valid_ids:
            break
        valid_ids = keep_ids
        arcs = [
            a
            for a in arcs
            if (a.u == SRC or a.u in valid_ids) and (a.w == SNK or a.w in valid_ids)
        ]

    valid_trips = [t for t in valid_trips if t.trip_id in valid_ids]
    return valid_trips, arcs


def contract_status(model_status, has_solution):
    """Translate a HiGHS model status into 'optimal', 'feasible' or 'no_solution'.

    A proven optimum is 'optimal'. A stop on the time limit with an incumbent is
    'feasible', never 'optimal'. No primal solution is 'no_solution', whatever the status.
    """
    if not has_solution:
        return "no_solution"
    if model_status == highspy.HighsModelStatus.kOptimal:
        return "optimal"
    return "feasible"


def solve(data_dir=DATA_DIR, time_limit=120.0):
    """Solve the instance in data_dir and return a JSON-serialisable solution dict.

    The dict has status, objective, assign, cancel and charge (see README.md), and
    optionally solve_seconds.
    """
    t0 = time.perf_counter()
    trips, vehicles, depots, deadheads, slot_prices, params = _load_instance(
        Path(data_dir)
    )
    dh_cost_per_min = params["deadhead_cost_per_minute"]
    deg_cost_per_kwh = params["degradation_cost_per_kwh"]

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("time_limit", float(time_limit))
    h.setOptionValue("mip_rel_gap", 0.0)
    h.setOptionValue("mip_abs_gap", 1e-6)

    def add_col(lb: float, ub: float, cost: float, binary: bool) -> int:
        idx = h.getNumCol()
        h.addCol(cost, lb, ub, 0, [], [])
        if binary:
            h.changeColIntegrality(idx, highspy.HighsVarType.kInteger)
        return idx

    def add_row(lb: float, ub: float, terms: list[tuple[int, float]]) -> None:
        if not terms:
            return
        indices = [idx for idx, _ in terms]
        values = [val for _, val in terms]
        h.addRow(lb, ub, len(indices), indices, values)

    # 1. Decision variables
    y_var: dict[str, int] = {
        trip.trip_id: add_col(0.0, 1.0, trip.cancel_penalty, True) for trip in trips
    }

    x_var: dict[tuple[str, str], int] = {}
    f_var: dict[tuple[str, int], int] = {}
    z_var: dict[tuple[str, str, int, str], int] = {}
    p_var: dict[tuple[str, str, int, str], int] = {}
    soc_var: dict[tuple[str, int], int] = {}

    vehicle_dags: dict[str, tuple[list[Trip], list[Arc]]] = {}
    cover_arcs: dict[tuple[str, str, int], list[int]] = {}

    for v in vehicles:
        vid = v.vehicle_id
        valid_trips, arcs = _build_vehicle_dag(v, trips, deadheads)
        vehicle_dags[vid] = (valid_trips, arcs)

        for trip in valid_trips:
            x_var[(vid, trip.trip_id)] = add_col(0.0, 1.0, 0.0, True)

        for a_idx, arc in enumerate(arcs):
            f_var[(vid, a_idx)] = add_col(
                0.0, 1.0, dh_cost_per_min * arc.dh_min, True
            )

        for t in range(NUM_SLOTS):
            s_start = t * SLOT_MINUTES
            s_end = (t + 1) * SLOT_MINUTES
            if _overlaps_maint(s_start, s_end, v):
                continue
            by_depot: dict[str, list[int]] = {}
            for a_idx, arc in enumerate(arcs):
                if arc.wait_start <= s_start and s_end <= arc.wait_end:
                    by_depot.setdefault(arc.wait_depot, []).append(a_idx)
            for depot_id, arc_indices in by_depot.items():
                cover_arcs[(vid, depot_id, t)] = arc_indices
                depot = depots[depot_id]
                for ctype in ("slow", "fast"):
                    if depot.count(ctype) <= 0:
                        continue
                    max_kwh = min(v.max_charge_kw, depot.kw(ctype)) * 0.5
                    z_var[(vid, depot_id, t, ctype)] = add_col(0.0, 1.0, 0.0, True)
                    p_var[(vid, depot_id, t, ctype)] = add_col(
                        0.0, max_kwh, slot_prices[t] + deg_cost_per_kwh, False
                    )

        for t in range(NUM_SLOTS + 1):
            if t == 0:
                lb = ub = v.initial_soc
            elif t == NUM_SLOTS:
                lb = max(v.min_soc, v.initial_soc)
                ub = v.max_soc
            else:
                lb = v.min_soc
                ub = v.max_soc
            soc_var[(vid, t)] = add_col(lb, ub, 0.0, False)

    # 2. Constraints
    # Coverage: sum_v x[v, i] + y[i] == 1
    for trip in trips:
        tid = trip.trip_id
        terms = [
            (x_var[(v.vehicle_id, tid)], 1.0)
            for v in vehicles
            if (v.vehicle_id, tid) in x_var
        ]
        terms.append((y_var[tid], 1.0))
        add_row(1.0, 1.0, terms)

    # Sequence (per-vehicle flow conservation)
    for v in vehicles:
        vid = v.vehicle_id
        valid_trips, arcs = vehicle_dags[vid]

        out_arcs: dict[str, list[int]] = {SRC: []}
        in_arcs: dict[str, list[int]] = {}
        for trip in valid_trips:
            out_arcs[trip.trip_id] = []
            in_arcs[trip.trip_id] = []
        for a_idx, arc in enumerate(arcs):
            out_arcs[arc.u].append(a_idx)
            if arc.w != SNK:
                in_arcs[arc.w].append(a_idx)

        add_row(1.0, 1.0, [(f_var[(vid, a_idx)], 1.0) for a_idx in out_arcs[SRC]])

        for trip in valid_trips:
            tid = trip.trip_id
            x_col = x_var[(vid, tid)]
            add_row(
                0.0,
                0.0,
                [(f_var[(vid, a_idx)], 1.0) for a_idx in in_arcs[tid]]
                + [(x_col, -1.0)],
            )
            add_row(
                0.0,
                0.0,
                [(f_var[(vid, a_idx)], 1.0) for a_idx in out_arcs[tid]]
                + [(x_col, -1.0)],
            )

    # Charging window: sum_k z[v, d, t, k] <= sum_{a covering (d, t)} f[v, a]
    for (vid, depot_id, t), arc_indices in cover_arcs.items():
        z_terms = [
            (z_var[(vid, depot_id, t, ctype)], 1.0)
            for ctype in ("slow", "fast")
            if (vid, depot_id, t, ctype) in z_var
        ]
        if not z_terms:
            continue
        f_terms = [(f_var[(vid, a_idx)], -1.0) for a_idx in arc_indices]
        add_row(-highspy.kHighsInf, 0.0, z_terms + f_terms)

    # Charging power: p[v, d, t, k] - P_slot * z[v, d, t, k] <= 0
    for (vid, depot_id, t, ctype), p_col in p_var.items():
        v_obj = next(v for v in vehicles if v.vehicle_id == vid)
        max_kwh = min(v_obj.max_charge_kw, depots[depot_id].kw(ctype)) * 0.5
        z_col = z_var[(vid, depot_id, t, ctype)]
        add_row(-highspy.kHighsInf, 0.0, [(p_col, 1.0), (z_col, -max_kwh)])

    # Charger capacity: sum_v z[v, d, t, k] <= K[d, k]
    for depot_id, depot in depots.items():
        for t in range(NUM_SLOTS):
            for ctype in ("slow", "fast"):
                cap = depot.count(ctype)
                if cap <= 0:
                    continue
                terms = [
                    (z_var[(v.vehicle_id, depot_id, t, ctype)], 1.0)
                    for v in vehicles
                    if (v.vehicle_id, depot_id, t, ctype) in z_var
                ]
                if terms:
                    add_row(-highspy.kHighsInf, float(cap), terms)

    # State of charge (SoC) balance across each slot t in 0..47
    for v in vehicles:
        vid = v.vehicle_id
        valid_trips, arcs = vehicle_dags[vid]

        trips_in_slot: list[list[Trip]] = [[] for _ in range(NUM_SLOTS)]
        for trip in valid_trips:
            trips_in_slot[min(NUM_SLOTS - 1, trip.start_min // SLOT_MINUTES)].append(
                trip
            )

        arcs_in_slot: list[list[tuple[int, Arc]]] = [[] for _ in range(NUM_SLOTS)]
        for a_idx, arc in enumerate(arcs):
            if arc.dh_kwh > 0.0:
                slot_idx = min(NUM_SLOTS - 1, arc.dh_start // SLOT_MINUTES)
                arcs_in_slot[slot_idx].append((a_idx, arc))

        p_in_slot: list[list[int]] = [[] for _ in range(NUM_SLOTS)]
        for (p_vid, _d, t, _k), p_col in p_var.items():
            if p_vid == vid:
                p_in_slot[t].append(p_col)

        for t in range(NUM_SLOTS):
            terms: list[tuple[int, float]] = [
                (soc_var[(vid, t + 1)], 1.0),
                (soc_var[(vid, t)], -1.0),
            ]
            for p_col in p_in_slot[t]:
                terms.append((p_col, -1.0))
            for trip in trips_in_slot[t]:
                terms.append((x_var[(vid, trip.trip_id)], trip.energy_kwh))
            for a_idx, arc in arcs_in_slot[t]:
                terms.append((f_var[(vid, a_idx)], arc.dh_kwh))
            add_row(0.0, 0.0, terms)

    # 3. Solve and extract results
    h.run()
    elapsed = time.perf_counter() - t0
    has_solution = (
        h.getInfo().primal_solution_status
        == highspy.SolutionStatus.kSolutionStatusFeasible
    )
    status = contract_status(h.getModelStatus(), has_solution)

    if status == "no_solution":
        return {
            "status": "no_solution",
            "objective": None,
            "assign": {},
            "cancel": {},
            "charge": {},
            "solve_seconds": round(elapsed, 3),
        }

    col_value = h.getSolution().col_value
    tol = 1e-9

    assign: dict[str, dict[str, float]] = {}
    for v in vehicles:
        vid = v.vehicle_id
        valid_trips, _ = vehicle_dags[vid]
        v_assign: dict[str, float] = {}
        for trip in valid_trips:
            val = float(col_value[x_var[(vid, trip.trip_id)]])
            if abs(val) > tol:
                v_assign[trip.trip_id] = val
        if v_assign:
            assign[vid] = v_assign

    cancel: dict[str, float] = {}
    for trip in trips:
        val = float(col_value[y_var[trip.trip_id]])
        if abs(val) > tol:
            cancel[trip.trip_id] = val

    charge: dict[str, list[dict[str, object]]] = {}
    for (vid, _d, t, ctype), p_col in sorted(
        p_var.items(), key=lambda item: (item[0][0], item[0][2], item[0][3], item[0][1])
    ):
        val = float(col_value[p_col])
        if val > tol:
            slot_str = f"{t // 2:02d}:{(t % 2) * 30:02d}"
            charge.setdefault(vid, []).append(
                {"slot": slot_str, "charger": ctype, "kwh": val}
            )

    return {
        "status": status,
        "objective": float(h.getObjectiveValue()),
        "assign": assign,
        "cancel": cancel,
        "charge": charge,
        "solve_seconds": round(elapsed, 3),
    }


if __name__ == "__main__":
    solution = solve()
    Path(__file__).with_name("solution.json").write_text(
        json.dumps(solution, indent=1), encoding="utf-8"
    )
    print(
        f"status {solution['status']}, objective {solution['objective']}; wrote solution.json"
    )
