"""Capture and project a reproducible run of the HEMS particle swarm."""

import numpy as np

from pso.config import DATA_DIR, SCENARIO_POWER_TO_KW, TARIFF_CSV_PATH, scenario_paths
from pso.main import build_price_curve, read_input_data
from pso.pso import run_pso
import pandas as pd


def build_showcase_trace(input_dir):
    """Replay the sunny summer weekday two-stage run shown in the showcase."""
    scenario = ("summer", "weekday", "sunny")
    tariff = "two_stage"
    name = "_".join(scenario)
    history_path = input_dir / name / f"pso_iteration_history_{tariff}_{name}_15min.csv"
    # 舊版展示的收斂紀錄未記種子，當時使用固定的 42。
    seed = 42
    if history_path.is_file():
        history = pd.read_csv(history_path, nrows=1)
        if "seed" in history and not history.empty:
            seed = int(history["seed"].iloc[0])
    load_path, pv_path = scenario_paths(DATA_DIR, scenario)
    data = read_input_data(load_path, pv_path, SCENARIO_POWER_TO_KW)
    prices = build_price_curve(
        pd.read_csv(TARIFF_CSV_PATH, encoding="utf-8-sig"),
        data["Time"], tariff, *scenario[:2],
    )
    snapshots = []

    def collect(iteration, positions, fitness, best_position, best_fitness):
        snapshots.append((
            iteration, positions.copy(), fitness.copy(), best_position.copy(), best_fitness,
        ))

    result = run_pso(
        data["critical_load_kw"].to_numpy(), data["noncritical_load_kw"].to_numpy(),
        data["pv_kw"].to_numpy(), prices.to_numpy(), trace=collect, seed=seed,
    )
    positions = np.concatenate([frame[1] for frame in snapshots])
    center = positions.mean(axis=0)
    centered = positions - center
    _, vectors = np.linalg.eigh(centered.T @ centered)
    axes = vectors[:, -1:-3:-1]

    def project(position):
        return (position - center) @ axes

    frames = [
        {
            "iteration": iteration,
            "particles": np.column_stack((project(positions), fitness)).round(5).tolist(),
            "best": [*project(best_position).round(5).tolist(), round(best_fitness, 5)],
        }
        for iteration, positions, fitness, best_position, best_fitness in snapshots
    ]
    return {
        "scenario": "_".join(scenario),
        "tariff": tariff,
        "particles": len(snapshots[0][1]),
        "seed": result["seed"],
        "iterations": result["actual_iterations"],
        "frames": frames,
    }
