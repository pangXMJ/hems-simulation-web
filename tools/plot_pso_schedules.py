"""從 PSO 排程 CSV 產生可離線開啟的互動圖表。"""

import argparse
import csv
import json
import sys
import warnings
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pso.config import DT, RESULT_DIR, TARIFF_TYPES

DEFAULT_INPUT = RESULT_DIR
DEFAULT_OUTPUT = RESULT_DIR / "pso_schedules.html"
TIMES = [f"{minute // 60:02d}:{minute % 60:02d}" for minute in range(0, 1440, 15)]


def read_day(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if [row.get("Time") for row in rows] != TIMES:
        raise ValueError(f"{path} 必須包含 96 筆依時間排序的資料")
    return rows


def read_schedules(input_dir):
    scenarios = {}
    required = {"load_kw", "pv_kw", "grid_import_kw", "grid_export_kw", "is_outage"}
    for path in sorted(input_dir.rglob("battery_usage_*_15min.csv")):
        stem = path.stem.removeprefix("battery_usage_").removesuffix("_15min")
        tariff = next((item for item in TARIFF_TYPES if stem.startswith(item + "_")), None)
        if tariff is None:
            warnings.warn(f"跳過舊格式排程：{path}", stacklevel=2)
            continue
        name = stem.removeprefix(tariff + "_")
        batch = path.parent.relative_to(input_dir).parts[:-1]
        if batch:
            name = f"{'/'.join(batch)} / {name}"
        try:
            rows = read_day(path)
        except FileNotFoundError:
            warnings.warn(f"找不到排程：{path}", stacklevel=2)
            continue
        if not required.issubset(rows[0]):
            warnings.warn(f"排程缺少負載或停電資訊，請重新產生：{path}", stacklevel=2)
            continue

        def series(column):
            return [float(row[column]) for row in rows]

        grid = series("grid_import_kw")
        sell = series("grid_export_kw")
        schedules = scenarios.setdefault(name, {"schedules": {}})["schedules"]
        schedules[tariff] = {
            "load": series("load_kw"),
            "pv": series("pv_kw"),
            "power": series("battery_power_kw"),
            "grid": grid,
            "sell": sell,
            "grid_kwh": sum(grid) * DT,
            "sell_kwh": sum(sell) * DT,
            "outage": [bool(int(row["is_outage"])) for row in rows],
            "soc": series("soc_percent"),
        }

    if not scenarios:
        raise ValueError(f"找不到可繪製的情境排程：{input_dir}")
    for name, scenario in scenarios.items():
        missing = set(TARIFF_TYPES).difference(scenario["schedules"])
        if missing:
            warnings.warn(f"{name} 缺少 {', '.join(sorted(missing))} 排程，略過缺檔方案", stacklevel=2)
    return scenarios


TEMPLATE = Path(__file__).with_name("templates") / "pso_schedules.html"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--include-swarm", action="store_true", help="記錄範例情境並加入粒子群動畫")
    args = parser.parse_args()
    data = read_schedules(args.input_dir)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    page = TEMPLATE.read_text(encoding="utf-8-sig").replace("__SCHEDULE_DATA__", payload)
    trace = None
    if args.include_swarm:
        from tools.swarm_trace import build_showcase_trace

        trace = build_showcase_trace(args.input_dir)
    page = page.replace("__SWARM_DATA__", json.dumps(trace, allow_nan=False))
    args.output.write_text(page, encoding="utf-8")
    print(f"已繪製 {len(data)} 組情境：{args.output}")


if __name__ == "__main__":
    main()
