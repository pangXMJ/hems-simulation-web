"""從 PSO 排程 CSV 產生可離線開啟的互動圖表。"""

import argparse
import csv
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "02_pso"))
from config import DT, LOAD_METADATA_COLUMNS, OUTAGE_START_INDEX, OUTAGE_END_INDEX

DEFAULT_RAW = ROOT / "data" / "01_raw"
DEFAULT_INPUT = ROOT / "data" / "04_optimized_pso"
DEFAULT_OUTPUT = ROOT / "04_results" / "pso_schedules.html"
TARIFFS = ("two_stage", "three_stage", "non_tou")
TIMES = [f"{minute // 60:02d}:{minute % 60:02d}" for minute in range(0, 1440, 15)]


def read_day(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if [row.get("Time") for row in rows] != TIMES:
        raise ValueError(f"{path} 必須包含 96 筆依時間排序的資料")
    return rows


def read_schedules(input_dir, raw_dir):
    scenarios = {}
    for folder in sorted(input_dir.iterdir()):
        if not folder.is_dir() or not any(folder.glob("battery_usage_*_15min.csv")):
            continue
        load_rows = read_day(raw_dir / "Load" / f"Load_{folder.name}.csv")
        pv_rows = read_day(raw_dir / "PV" / f"PV_{folder.name}.csv")
        load = [
            sum(float(v) for key, v in row.items() if key not in LOAD_METADATA_COLUMNS)
            for row in load_rows
        ]
        pv = [float(row["pv_kw"]) for row in pv_rows]
        schedules = {}
        for tariff in TARIFFS:
            path = folder / f"battery_usage_{tariff}_{folder.name.lower()}_15min.csv"
            rows = read_day(path)
            power = [float(row["battery_power_kw"]) for row in rows]
            grid = [
                0.0 if OUTAGE_START_INDEX <= i < OUTAGE_END_INDEX
                else max(0.0, load_kw - pv_kw - battery_kw)
                for i, (load_kw, pv_kw, battery_kw) in enumerate(zip(load, pv, power))
            ]
            schedules[tariff] = {
                "power": power,
                "grid": grid,
                "grid_kwh": sum(grid) * DT,
                "soc": [float(row["soc_percent"]) for row in rows],
            }
        scenarios[folder.name] = {"load": load, "pv": pv, "schedules": schedules}
    if not scenarios:
        raise ValueError(f"找不到情境排程：{input_dir}")
    return scenarios


HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PSO 電池排程比較</title>
<style>
* { box-sizing: border-box; }
body { margin: 0; background: #eff4f9; color: #14283e; font: 16px/1.5 system-ui, sans-serif; }
main { max-width: 1120px; margin: auto; padding: 30px 18px; }
h1 { font-size: clamp(24px, 4vw, 36px); margin: 0 0 16px; }
h2 { font-size: 18px; margin: 0 0 4px; }
.controls, .legend { display: flex; flex-wrap: wrap; align-items: center; gap: 12px 20px; }
select { padding: 8px; border: 1px solid #8294a8; border-radius: 6px; background: white; color: inherit; font: inherit; }
.legend label { display: inline-flex; align-items: center; gap: 6px; }
.key { width: 22px; border-top: 3px solid; }
section { margin-top: 14px; padding: 14px; border: 1px solid #d6e1ec; border-radius: 10px; background: white; }
.totals { display: flex; flex-wrap: wrap; gap: 8px 22px; margin: 10px 0; }
.totals span { background: #eff4f9; border-radius: 6px; padding: 5px 9px; }
section p { font-size: 13px; margin: 0; color: #42576d; }
canvas { display: block; width: 100%; height: 240px; }
output { display: block; min-height: 3em; color: #364d63; font-size: 13px; }
</style>
</head>
<body>
<main>
<h1>PSO 電池排程比較</h1>
<div class="controls">
<label>情境 <select id="scenario"></select></label>
<div class="legend" id="legend" aria-label="顯示電價方案"></div>
</div>
<section>
<h2>電力平衡與台電購電</h2>
<p>正常供電時，台電購電功率 = max(0, Load − PV − 電池功率)。電池功率為負時代表充電。</p>
<p>停電時段 __OUTAGE_TIME__ 台電購電為 0。圖中的 Load 為原始總負載。</p>
<div class="totals" id="grid-totals" aria-label="每日台電購電量"></div>
<div class="controls">
<label>電力平衡方案 <select id="balance-plan"></select></label>
<div class="legend" id="balance-legend"></div>
</div>
<canvas id="balance" aria-label="負載、太陽能、電池與台電購電功率"></canvas>
<output id="balance-detail"></output>
</section>
<section>
<h2>電池功率（kW）</h2>
<p>正值為放電，負值為充電。</p>
<canvas id="power" aria-label="各電價方案的每 15 分鐘電池功率"></canvas>
<output id="power-detail" aria-live="off"></output>
</section>
<section>
<h2>電池荷電狀態（SOC %）</h2>
<p>每筆 SOC 對應該 15 分鐘時段結束時的電量。</p>
<canvas id="soc" aria-label="各電價方案的時段結束 SOC"></canvas>
<output id="soc-detail" aria-live="off"></output>
</section>
</main>
<script id="schedule-data" type="application/json">__SCHEDULE_DATA__</script>
<script>
"use strict";
const scenarios = JSON.parse(document.getElementById("schedule-data").textContent);
const plans = [
  {id: "two_stage", name: "兩段式", color: "#1766b2", dash: []},
  {id: "three_stage", name: "三段式", color: "#a34a07", dash: [8, 5]},
  {id: "non_tou", name: "非時間電價", color: "#187557", dash: [2, 5]},
];
const select = document.getElementById("scenario");
for (const name of Object.keys(scenarios)) select.add(new Option(name, name));
for (const plan of plans) {
  const label = document.createElement("label");
  plan.toggle = document.createElement("input");
  plan.toggle.type = "checkbox";
  plan.toggle.checked = true;
  const key = document.createElement("span");
  key.className = "key";
  key.style.borderColor = plan.color;
  if (plan.dash.length) key.style.borderTopStyle = plan.id === "non_tou" ? "dotted" : "dashed";
  label.append(plan.toggle, key, plan.name);
  document.getElementById("legend").append(label);
}
const balancePlan = document.getElementById("balance-plan");
for (const plan of plans) balancePlan.add(new Option(plan.name, plan.id));
const balanceKeys = [
  {id: "load", name: "Load 負載", color: "#465772", dash: []},
  {id: "pv", name: "PV 發電", color: "#94621a", dash: [8, 4]},
  {id: "power", name: "電池充放電", color: "#1766b2", dash: [3, 4]},
  {id: "grid", name: "台電購電", color: "#b52c53", dash: []},
];
for (const series of balanceKeys) {
  const label = document.createElement("label");
  const key = document.createElement("span");
  key.className = "key";
  key.style.borderColor = series.color;
  if (series.dash.length) key.style.borderTopStyle = "dashed";
  label.append(key, series.name);
  document.getElementById("balance-legend").append(label);
}
const charts = [
  {id: "balance", unit: "kW"},
  {id: "power", unit: "kW", range: [-6, 6], ticks: [-5, -2.5, 0, 2.5, 5]},
  {id: "soc", unit: "%", range: [0, 100], ticks: [0, 25, 50, 75, 100]},
];
const formatTime = index => {
  const minutes = index * 15;
  return String(Math.floor(minutes / 60)).padStart(2, "0") + ":" +
    String(minutes % 60).padStart(2, "0");
};
function draw(chart) {
  const canvas = document.getElementById(chart.id);
  const {width, height} = canvas.getBoundingClientRect();
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  const ctx = canvas.getContext("2d");
  ctx.scale(scale, scale);
  const left = 45, right = width - 23, top = 12, bottom = height - 31;
  const x = index => left + index / 96 * (right - left);
  const scenario = scenarios[select.value];
  let active;
  let {range, ticks} = chart;
  if (chart.id === "balance") {
    const schedule = scenario.schedules[balancePlan.value];
    const data = {...schedule, load: scenario.load, pv: scenario.pv};
    active = balanceKeys.map(key => ({...key, values: data[key.id]}));
    const peak = Math.max(1, ...active.flatMap(series => series.values));
    const minimum = Math.min(0, ...schedule.power);
    const step = Math.ceil(peak / 4);
    range = [Math.min(-step, Math.floor(minimum / step) * step), step * 4];
    ticks = Array.from({length: (range[1] - range[0]) / step + 1},
      (_, i) => range[0] + step * i);
  } else {
    active = plans.filter(plan => plan.toggle.checked)
      .map(plan => ({...plan, values: scenario.schedules[plan.id][chart.id]}));
  }
  const y = value => bottom - (value - range[0]) /
    (range[1] - range[0]) * (bottom - top);
  const gridLine = (x1, y1, x2, y2, color) => {
    ctx.beginPath();
    ctx.strokeStyle = color;
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.stroke();
  };
  ctx.font = "12px system-ui, sans-serif";
  ctx.fillStyle = "#42576d";
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (const tick of ticks) {
    gridLine(left, y(tick), right, y(tick), tick === 0 ? "#8597ab" : "#e1e8f0");
    ctx.fillText(tick, left - 8, y(tick));
  }
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  for (let i = 0; i <= 96; i += width < 500 ? 24 : 12) {
    gridLine(x(i), top, x(i), bottom, "#e1e8f0");
    ctx.fillText(formatTime(i), x(i), bottom + 8);
  }
  for (const plan of active) {
    const values = plan.values;
    ctx.beginPath();
    ctx.strokeStyle = plan.color;
    ctx.lineWidth = 2;
    ctx.setLineDash(plan.dash);
    if (chart.id !== "soc") {
      ctx.moveTo(x(0), y(values[0]));
      values.forEach((value, i) => {
        ctx.lineTo(x(i), y(value));
        ctx.lineTo(x(i + 1), y(value));
      });
    } else {
      ctx.moveTo(x(1), y(values[0]));
      values.forEach((value, i) => ctx.lineTo(x(i + 1), y(value)));
    }
    ctx.stroke();
  }
  ctx.setLineDash([]);
  ctx.lineWidth = 1;
  const detail = document.getElementById(chart.id + "-detail");
  const i = chart.cursor;
  if (i === undefined || active.length === 0) {
    detail.textContent = active.length ? "移動游標或點選圖表可查看數值。" : "請勾選要比較的電價方案。";
    return;
  }
  gridLine(x(i + (chart.id === "soc" ? 1 : 0)), top,
    x(i + (chart.id === "soc" ? 1 : 0)), bottom, "#75899e");
  detail.textContent = formatTime(i) + "–" + formatTime(i + 1) + "　" +
    active.map(plan => plan.name + " " + plan.values[i].toFixed(2) +
      " " + chart.unit).join("　");
}
function redraw() {
  const totals = document.getElementById("grid-totals");
  const schedules = scenarios[select.value].schedules;
  totals.textContent = "";
  for (const plan of plans) {
    const item = document.createElement("span");
    item.textContent = plan.name + " " + schedules[plan.id].grid_kwh.toFixed(2) + " 度／日";
    totals.append(item);
  }
  charts.forEach(draw);
}
for (const chart of charts) {
  const canvas = document.getElementById(chart.id);
  const inspect = event => {
    const rect = canvas.getBoundingClientRect();
    const position = (event.clientX - rect.left - 45) / (rect.width - 68) * 96;
    chart.cursor = Math.min(95, Math.max(0, Math.floor(position)));
    draw(chart);
  };
  canvas.addEventListener("pointermove", inspect);
  canvas.addEventListener("pointerdown", inspect);
}
select.addEventListener("change", redraw);
balancePlan.addEventListener("change", () => draw(charts[0]));
plans.forEach(plan => plan.toggle.addEventListener("change", redraw));
window.addEventListener("resize", redraw);
redraw();
</script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    data = read_schedules(args.input_dir, args.raw_dir)
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    outage_time = f"{TIMES[OUTAGE_START_INDEX]}–{TIMES[OUTAGE_END_INDEX]}"
    page = HTML.replace("__OUTAGE_TIME__", outage_time).replace("__SCHEDULE_DATA__", payload)
    args.output.write_text(page, encoding="utf-8")
    print(f"已繪製 {len(data)} 組情境：{args.output}")


if __name__ == "__main__":
    main()
