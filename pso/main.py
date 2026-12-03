"""配對負載與 PV 資料，為各情境產生三種電價的 PSO 排程。"""

import argparse
import warnings
from math import inf, isfinite
from pathlib import Path

import pandas as pd

from pso.config import (
    BESS_CAPACITY_KWH,
    CRITICAL_LOAD_COLUMNS,
    CSV_ENCODING,
    INITIAL_SOC,
    INPUT_POWER_W_TO_KW,
    DATA_DIR,
    RESULT_DIR,
    LOAD_METADATA_COLUMNS,
    NUM_INTERVALS,
    DAY_TYPES,
    DEFAULT_SETTINGS,
    DT,
    FEED_IN_RATE,
    PROGRESSIVE_TARIFF_CSV_PATH,
    SCENARIOS,
    SCENARIO_POWER_TO_KW,
    SEASONS,
    SimulationSettings,
    WEATHERS,
    scenario_paths,
    time_to_interval,
    TARIFF_CSV_PATH,
    TARIFF_DAY_TYPE,
    TARIFF_SEASON,
    TARIFF_TYPES,
    TARGET_FINAL_SOC,
)
from pso.pso import battery_energy_change_kwh, dispatch_interval, run_pso


EXPECTED_TIMES = [  # 一天應有的 96 個標準時間字串
    f"{minute // 60:02d}:{minute % 60:02d}"
    for minute in range(0, 24 * 60, 15)
]


def _read_csv(path, data_name, usecols=None):
    """以固定的 UTF-8-SIG 編碼讀取 CSV。"""
    path = Path(path)  # CSV 檔案路徑
    if not path.exists():
        raise FileNotFoundError(f"找不到{data_name}：{path}")
    return pd.read_csv(path, encoding=CSV_ENCODING, usecols=usecols)


def _read_tariff_csv(path):
    """以固定的 UTF-8-SIG 編碼讀取電價規則。"""
    return _read_csv(path, "電價 CSV")


def _validate_and_sort_time(df, data_name):
    if "Time" not in df.columns:
        raise ValueError(f"{data_name}缺少 Time 欄位")
    if df["Time"].isna().any():
        raise ValueError(f"{data_name}的 Time 欄位含有空值")

    parsed = pd.to_datetime(  # 解析後的時間資料
        df["Time"].astype(str),
        format="%H:%M",
        errors="coerce",
    )
    if parsed.isna().any():
        bad_values = df.loc[parsed.isna(), "Time"].tolist()  # 無法解析的時間值
        raise ValueError(f"{data_name}有無法辨識的時間：{bad_values}")

    checked = df.copy()  # 完成時間檢查與排序的資料表
    checked["Time"] = parsed.dt.strftime("%H:%M")  # 標準化後的時間字串
    if checked["Time"].duplicated().any():
        duplicates = checked.loc[
            checked["Time"].duplicated(), "Time"
        ].tolist()  # 重複的時間值
        raise ValueError(f"{data_name}有重複時間：{duplicates}")

    checked["_minutes"] = (  # 排序用的當日累計分鐘數
        parsed.dt.hour * 60 + parsed.dt.minute
    )
    checked = (  # 依時間排序完成的資料表
        checked.sort_values("_minutes")
        .drop(columns="_minutes")
        .reset_index(drop=True)
    )

    if len(checked) != NUM_INTERVALS or checked["Time"].tolist() != EXPECTED_TIMES:
        raise ValueError(
            f"{data_name}必須包含 00:00～23:45 的 {NUM_INTERVALS} 筆 15 分鐘資料"
        )
    return checked


def _to_numeric_columns(df, columns, data_name):
    numeric = df.copy()  # 轉換成數值格式後的資料表
    for column in columns:
        numeric[column] = pd.to_numeric(  # 轉換後的數值欄位
            numeric[column],
            errors="coerce",
        )
    if numeric[list(columns)].isna().any().any():
        bad_columns = numeric[list(columns)].columns[
            numeric[list(columns)].isna().any()
        ].tolist()  # 含有非數字或空值的欄位
        raise ValueError(f"{data_name}有非數字或空值欄位：{bad_columns}")
    return numeric


def read_load_data(load_csv_path, power_to_kw=INPUT_POWER_W_TO_KW):
    """按照來源單位轉成 kW 後加總各類負載。"""
    load_df = _validate_and_sort_time(  # 檢查完成的負載資料表
        _read_csv(load_csv_path, "負載 CSV"),
        "負載 CSV",
    )

    missing_columns = [  # 缺少的關鍵負載欄位
        column for column in CRITICAL_LOAD_COLUMNS if column not in load_df.columns
    ]
    if missing_columns:
        raise ValueError(f"負載 CSV 缺少關鍵設備欄位：{missing_columns}")

    appliance_columns = [  # 所有設備功率欄位
        column
        for column in load_df.columns
        if column not in LOAD_METADATA_COLUMNS
    ]
    if not appliance_columns:
        raise ValueError("負載 CSV 找不到任何設備功率欄位")

    load_df = _to_numeric_columns(  # 數值化後的負載資料表
        load_df,
        appliance_columns,
        "負載 CSV",
    )
    if (load_df[appliance_columns] < 0).any().any():
        raise ValueError("負載功率不可為負數")
    load_df[appliance_columns] *= power_to_kw

    result = pd.DataFrame({"Time": load_df["Time"]})  # 整理後的負載資料表
    result["load_kw"] = load_df[appliance_columns].sum(axis=1)  # 總負載功率
    result["critical_load_kw"] = load_df[CRITICAL_LOAD_COLUMNS].sum(
        axis=1
    )  # 關鍵負載功率
    result["noncritical_load_kw"] = (  # 非關鍵負載功率
        result["load_kw"] - result["critical_load_kw"]
    )
    return result


def read_pv_data(pv_csv_path, power_to_kw=INPUT_POWER_W_TO_KW):
    """按照來源單位將 PV 功率轉成 kW。"""
    pv_df = _validate_and_sort_time(  # 檢查完成的太陽能資料表
        _read_csv(
            pv_csv_path,
            "PV CSV",
            usecols=lambda column: column in {"Time", "pv_kw"},
        ),
        "PV CSV",
    )
    if "pv_kw" not in pv_df.columns:
        raise ValueError("PV CSV 缺少 pv_kw 欄位")

    pv_df = _to_numeric_columns(  # 數值化後的太陽能資料表
        pv_df,
        ["pv_kw"],
        "PV CSV",
    )
    if (pv_df["pv_kw"] < 0).any():
        raise ValueError("pv_kw 不可為負數")
    pv_df["pv_kw"] *= power_to_kw
    return pv_df[["Time", "pv_kw"]]


def build_price_curve(
    tariff_df,
    time_series,
    tariff_type,
    season=TARIFF_SEASON,
    day_type=TARIFF_DAY_TYPE,
):
    """將費率規則展開為 00:00～23:45 的 96 筆電價。"""
    required_columns = {  # 電價資料必須包含的欄位
        "tariff_type",
        "charge_type",
        "season",
        "day_type",
        "start_minute",
        "end_minute",
        "price",
    }
    missing_columns = sorted(  # 電價資料缺少的欄位
        required_columns - set(tariff_df.columns)
    )
    if missing_columns:
        raise ValueError(f"電價 CSV 缺少欄位：{missing_columns}")

    rules = tariff_df.loc[  # 符合目前電價方案、季節與日別的規則
        (tariff_df["tariff_type"] == tariff_type)
        & (tariff_df["charge_type"] == "energy")
        & (tariff_df["season"] == season)
        & (tariff_df["day_type"] == day_type)
    ].copy()
    if rules.empty:
        raise ValueError(
            f"找不到 {tariff_type}/{season}/{day_type} 的電量費率規則"
        )

    rules = _to_numeric_columns(  # 數值化後的電價規則
        rules,
        ["start_minute", "end_minute", "price"],
        "電價 CSV",
    )
    prices = []  # 96 個時段的每度電價
    for time_text in time_series:
        hour, minute = (int(value) for value in time_text.split(":"))  # 小時、分鐘
        minute_of_day = hour * 60 + minute  # 從午夜起算的分鐘數
        matched = rules.loc[  # 此時段符合的電價規則
            (rules["start_minute"] <= minute_of_day)
            & (minute_of_day < rules["end_minute"])
        ]
        if len(matched) != 1:
            raise ValueError(
                f"{tariff_type} 在 {time_text} 應恰好符合一條規則，"
                f"目前符合 {len(matched)} 條"
            )
        prices.append(float(matched.iloc[0]["price"]))

    return pd.Series(prices, name="price_per_kwh")


def read_input_data(
    load_csv_path, pv_csv_path, power_to_kw=INPUT_POWER_W_TO_KW, *, pv_power_to_kw=None,
):
    load_data = read_load_data(load_csv_path, power_to_kw)
    pv_data = read_pv_data(pv_csv_path, power_to_kw if pv_power_to_kw is None else pv_power_to_kw)

    data = load_data.merge(  # 依時間合併後的輸入資料
        pv_data,
        on="Time",
        how="inner",
        validate="one_to_one",
    )
    if len(data) != NUM_INTERVALS:
        raise ValueError("負載與 PV 的時間欄位無法完整對齊")
    return data


def simulate_best_schedule(input_data, requested_schedule_kw, *, settings=DEFAULT_SETTINGS):
    """套用與 PSO 評分相同的調度規則，輸出實際排程。"""
    current_energy_kwh = INITIAL_SOC * BESS_CAPACITY_KWH
    records = []
    for t, row in enumerate(input_data.itertuples(index=False)):
        actual_kw, outage, grid_kw = dispatch_interval(
            float(requested_schedule_kw[t]), current_energy_kwh, t,
            row.load_kw, row.critical_load_kw, row.pv_kw, settings,
        )
        energy_change_kwh = battery_energy_change_kwh(actual_kw)
        current_energy_kwh += energy_change_kwh
        if actual_kw > 1e-9:
            status = "Discharging"
        elif actual_kw < -1e-9:
            status = "Charging"
        else:
            status = "Idling"
        records.append({
            "Time": row.Time,
            "battery_power_kw": actual_kw,
            "battery_status": status,
            "battery_energy_change_kwh": energy_change_kwh,
            "battery_energy_kwh": current_energy_kwh,
            "soc_percent": current_energy_kwh / BESS_CAPACITY_KWH * 100,
            "is_outage": int(outage),
            "load_kw": row.load_kw,
            "pv_kw": row.pv_kw,
            "grid_import_kw": 0.0 if outage else max(0.0, grid_kw),
            "grid_export_kw": 0.0 if outage else max(0.0, -grid_kw),
        })

    final_soc = current_energy_kwh / BESS_CAPACITY_KWH
    if final_soc < TARGET_FINAL_SOC - 1e-8:
        warnings.warn(
            f"日終 SOC {final_soc:.2%} 低於目標 {TARGET_FINAL_SOC:.0%}，仍輸出排程",
            stacklevel=2,
        )
    return pd.DataFrame(records)


def build_progressive_cost(tariff_df, season, monthly_used_kwh=0.0):
    if not isfinite(monthly_used_kwh) or monthly_used_kwh < 0:
        raise ValueError("本月已用度數須為非負的有限數值")
    rules = tariff_df.loc[
        (tariff_df["tariff_type"] == "progressive") & (tariff_df["season"] == season)
    ].copy()
    rules = _to_numeric_columns(rules, ["tier_lower_kwh", "price"], "累進電價")
    rules["tier_upper_kwh"] = pd.to_numeric(
        rules["tier_upper_kwh"].fillna(inf), errors="raise"
    )
    tiers = list(rules.sort_values("tier_lower_kwh")[
        ["tier_lower_kwh", "tier_upper_kwh", "price"]
    ].itertuples(index=False, name=None))
    next_lower = 0.0
    for lower, upper, rate in tiers:
        if lower != next_lower or not lower < upper or not isfinite(rate) or rate <= 0:
            raise ValueError(f"{season} 累進電價級距無效")
        next_lower = upper
    if next_lower != inf:
        raise ValueError(f"{season} 累進電價缺少最高級距")

    def purchase_cost(grid_kwh):
        end = monthly_used_kwh + grid_kwh
        return sum(
            max(0.0, min(end, upper) - max(monthly_used_kwh, lower)) * rate
            for lower, upper, rate in tiers
        )

    return purchase_cost


def run_pair(
    load_path, pv_path, tariff_df, output_dir, *,
    scenario=("summer", "weekday", "sunny"), settings=DEFAULT_SETTINGS,
    tariff_types=TARIFF_TYPES, progressive_df=None, monthly_used_kwh=0.0, seed=None,
    load_power_to_kw=INPUT_POWER_W_TO_KW, pv_power_to_kw=INPUT_POWER_W_TO_KW,
):
    season, day_type, _ = scenario
    scenario_name = "_".join(scenario)
    input_data = read_input_data(
        load_path, pv_path, load_power_to_kw, pv_power_to_kw=pv_power_to_kw,
    )
    output_dir = Path(output_dir) / scenario_name
    output_dir.mkdir(parents=True, exist_ok=True)

    all_results = {}
    for tariff_type in tariff_types:
        tier_cost = None
        if tariff_type == "progressive":
            if progressive_df is None:
                progressive_df = _read_tariff_csv(PROGRESSIVE_TARIFF_CSV_PATH)
            prices = [0.0] * NUM_INTERVALS
            tier_cost = build_progressive_cost(progressive_df, season, monthly_used_kwh)
        else:
            prices = build_price_curve(
                tariff_df, input_data["Time"], tariff_type, season, day_type,
            ).to_numpy()

        pso_result = run_pso(
            input_data["critical_load_kw"].to_numpy(),
            input_data["noncritical_load_kw"].to_numpy(),
            input_data["pv_kw"].to_numpy(),
            prices, tier_cost=tier_cost, settings=settings, seed=seed,
        )
        battery_result = simulate_best_schedule(
            input_data, pso_result["after_position"], settings=settings,
        )
        grid_energy = battery_result["grid_import_kw"] * DT
        purchase_cost = tier_cost(grid_energy.sum()) if tier_cost else (grid_energy * prices).sum()
        export_kwh = battery_result["grid_export_kw"].sum() * DT
        export_income = export_kwh * FEED_IN_RATE

        filename = f"{tariff_type}_{scenario_name}{settings.outage_suffix}_15min.csv"
        output_path = output_dir / f"battery_usage_{filename}"
        iteration_output_path = output_dir / f"pso_iteration_history_{filename}"
        battery_result.to_csv(
            output_path, index=False, encoding=CSV_ENCODING, float_format="%.6f",
        )
        iteration_history = pd.DataFrame(pso_result["iteration_history"])
        iteration_history.to_csv(
            iteration_output_path, index=False, encoding=CSV_ENCODING, float_format="%.10f",
        )
        all_results[tariff_type] = {
            "battery_result": battery_result,
            "iteration_history": iteration_history,
            "pso_result": pso_result,
            "output_path": output_path,
            "iteration_output_path": iteration_output_path,
            "purchase_cost": purchase_cost,
            "export_income": export_income,
            "net_cost": purchase_cost - export_income,
        }
        print(
            f"{scenario_name}/{tariff_type}: seed={pso_result['seed']}, SOC={battery_result['soc_percent'].iloc[-1]:.2f}%, "
            f"購電={grid_energy.sum():.3f} 度, 售電={export_kwh:.3f} 度, "
            f"淨電費={purchase_cost - export_income:.2f} 元, {output_path}"
        )
    return all_results


def run(load_csv_path, pv_csv_path, tariff_csv_path, output_dir, **options):
    """以 W 讀取直接提供的負載及 PV CSV。"""
    return run_pair(
        Path(load_csv_path), Path(pv_csv_path), _read_tariff_csv(tariff_csv_path),
        output_dir, **options,
    )


def run_batch(input_dir, tariff_csv_path, output_dir, *, scenarios=SCENARIOS, **options):
    tariff_df = _read_tariff_csv(tariff_csv_path)
    results = {}
    for scenario in scenarios:
        load_path, pv_path = scenario_paths(Path(input_dir), scenario)
        try:
            results["_".join(scenario)] = run_pair(
                load_path, pv_path, tariff_df, output_dir, scenario=scenario,
                load_power_to_kw=SCENARIO_POWER_TO_KW,
                pv_power_to_kw=SCENARIO_POWER_TO_KW,
                **options,
            )
        except FileNotFoundError as exc:
            warnings.warn(str(exc), stacklevel=2)
    return results


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--load", type=Path, help="網站匯出的 W 負載 CSV")
    parser.add_argument("--pv", type=Path, help="自訂 W PV CSV")
    parser.add_argument("--tariff", type=Path, default=TARIFF_CSV_PATH)
    parser.add_argument("--progressive-tariff", type=Path, default=PROGRESSIVE_TARIFF_CSV_PATH)
    parser.add_argument("--tariff-type", choices=TARIFF_TYPES)
    parser.add_argument("--season", choices=SEASONS)
    parser.add_argument("--day-type", choices=DAY_TYPES)
    parser.add_argument("--weather", choices=WEATHERS)
    parser.add_argument("--outage-start", help="停電開始 HH:MM，省略時不停電")
    parser.add_argument("--outage-end", help="停電結束 HH:MM")
    parser.add_argument("--monthly-used-kwh", type=float, default=0.0)
    parser.add_argument("--bess-max-kw", type=float, default=DEFAULT_SETTINGS.bess_max_kw)
    parser.add_argument("--seed", type=int, help="指定亂數種子以重跑，省略時自動抽樣")
    parser.add_argument("--output-dir", type=Path, default=RESULT_DIR)
    args = parser.parse_args()
    if (args.outage_start is None) != (args.outage_end is None):
        parser.error("停電開始及結束時間必須一起指定")
    try:
        if args.seed is not None and args.seed < 0:
            raise ValueError("亂數種子必須為非負整數")
        args.settings = SimulationSettings(
            time_to_interval(args.outage_start) if args.outage_start else 0,
            time_to_interval(args.outage_end) if args.outage_end else 0,
            args.bess_max_kw,
        )
        if not isfinite(args.monthly_used_kwh) or args.monthly_used_kwh < 0:
            raise ValueError("本月已用度數須為非負的有限數值")
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main():
    args = parse_args()
    tariff_types = (args.tariff_type,) if args.tariff_type else TARIFF_TYPES
    options = {
        "settings": args.settings,
        "seed": args.seed,
        "tariff_types": tariff_types,
        "monthly_used_kwh": args.monthly_used_kwh,
        "progressive_df": (
            _read_tariff_csv(args.progressive_tariff) if "progressive" in tariff_types else None
        ),
    }
    filters = (args.season, args.day_type, args.weather)
    if args.load is None and args.pv is None:
        scenarios = [
            scenario for scenario in SCENARIOS
            if all(value is None or value == part for value, part in zip(filters, scenario))
        ]
        if not run_batch(args.input_dir, args.tariff, args.output_dir, scenarios=scenarios, **options):
            raise SystemExit("沒有可執行的情境")
    else:
        scenario = (
            args.season or TARIFF_SEASON, args.day_type or TARIFF_DAY_TYPE,
            args.weather or "sunny",
        )
        load_path, pv_path = scenario_paths(args.input_dir, scenario)
        run_pair(
            args.load or load_path, args.pv or pv_path, _read_tariff_csv(args.tariff),
            args.output_dir, scenario=scenario,
            load_power_to_kw=INPUT_POWER_W_TO_KW if args.load else SCENARIO_POWER_TO_KW,
            pv_power_to_kw=INPUT_POWER_W_TO_KW if args.pv else SCENARIO_POWER_TO_KW,
            **options,
        )


if __name__ == "__main__":
    main()
