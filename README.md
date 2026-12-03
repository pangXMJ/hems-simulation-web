# HEMS Simulation Web

家庭能源管理系統的本機模擬平台。網站提供情境設定與圖表，PSO 產生 15 分鐘電池排程，OpenDSS 驗證電路並計算電錶、電池和設備結果。

## 第一次啟動

在專案根目錄執行：

```powershell
python -m pip install -r requirements.txt
python web/server.py
```

開啟 [設備與停電控制](http://127.0.0.1:8000/07_control.html)。選擇季節、日別、天氣和電價，可加上設備開啟時段。啟用停電後可用 15 分鐘刻度設定起訖，關閉即為全天不停電。按下確認會重新產生負載和 PSO 排程，再執行 OpenDSS 驗證並更新網站。

## 程式放在哪裡

| 資料夾 | 從哪裡開始看 |
| --- | --- |
| `web/` | `server.py` 是 FastAPI 入口，`static/` 放首頁、樓層、光電、電錶、配電盤和設備控制頁。 |
| `pso/` | `main.py` 是批次入口，`pso.py` 是最佳化和電池調度，`config.py` 放共用參數。 |
| `opendss/` | `scenario_switch.py` 負責從網站串接負載、排程與驗證，`hems_circuit.py` 建立電路，`hems_basecontrol.py` 執行整日模擬。 |
| `preprocessing/` | `data_preprocess.py` 將專案附的 1 分鐘 W 負載轉為 1 分鐘與 15 分鐘 kW 資料。 |
| `tools/` | `plot_pso_schedules.py` 將批次排程轉為離線互動 HTML。 |
| `tests/` | PSO 電池 SOC、停電與功率上限的回歸測試。 |

## 資料放在哪裡

| 資料夾 | 內容與單位 |
| --- | --- |
| `data/source/` | 來源負載、PV CSV 和原始試算表。 |
| `data/inputs/website/` | 設備額定功率模板、使用倍率，以及晴、陰、雨三份 PV。功率讀入時從 W 轉為 kW。 |
| `data/inputs/batch/` | `Load/` 和 `PV/` 各有 12 份情境檔，沿用既有 kW 單位。 |
| `data/inputs/tariffs/` | 網站與批次共同讀取的時間電價、累進電價。 |
| `output/website/` | 網站當次負載、PSO 排程和 OpenDSS 驗證結果。 |
| `output/batch/` | 獨立批次的排程、收斂紀錄和互動圖表。 |
| `output/preprocessing/` | 前處理工具轉換出的資料。 |
| `archive/legacy/` | 舊程式、舊網站樣本、歷史批次結果、壓縮檔、備用電價表與舊目錄佔位檔。保留供比對，現行網站和批次流程從上面的輸入目錄讀取。 |

`output/` 會在執行時建立，已排除在 Git 之外。要保留報告用的批次結果時，建議用不同的 `--output-dir`，避免相同情境名稱覆寫。

## PSO 成果展示

[開啟或下載展示頁](showcase/index.html)。展示頁已內嵌這次 12 組全天不停電情境和三種電價的模擬結果，下載 HTML 後即可離線開啟。

粒子動畫示範夏月、平日、晴天的兩段式電價排程。2D 使用主成分投影，3D 加上實際目標函數值。

要更新展示版，從專案根目錄執行 `python -m tools.plot_pso_schedules --include-swarm --output showcase/index.html`。

## 網站以外的常用指令

```powershell
# 單一情境，13:00 到 15:00 停電
python -m pso.main --tariff-type two_stage --season summer --day-type weekday --weather sunny --outage-start 13:00 --outage-end 15:00

# 產生互動圖表
python -m tools.plot_pso_schedules

# 前處理來源資料與執行測試
python preprocessing/data_preprocess.py
python -m unittest discover -s tests
```

省略 PSO 的情境與電價選項時，會批次執行 12 組情境和三種電價。省略停電起訖時，會模擬全天不停電。

每次 PSO 預設會抽取新的隨機種子，並在終端和收斂紀錄 CSV 的 `seed` 欄位記下實際值。用相同輸入與參數加上 `--seed <數值>` 即可重跑。要保留同一情境的多次紀錄，可以用 `--output-dir` 分開存放。
