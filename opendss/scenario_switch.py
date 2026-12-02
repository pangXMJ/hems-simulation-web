"""網站情境的負載產生、PSO 與 OpenDSS 驗證。"""

from math import isfinite
from shutil import copyfile

import numpy as np
import pandas as pd

from website_paths import ACTIVE_LOAD_CSV, PSO_OUTPUT_DIR, SAMPLE_DIR, WEB_DATA_DIR

from pso import config
from pso import main as pso_main

TEMPLATE_LOAD_CSV = WEB_DATA_DIR / "LoadShapes_All_Nodes_15min_template.csv"
PATTERN_LOAD_CSV = WEB_DATA_DIR / "LoadShapes_All_pattern.csv"
OUTPUT_DIR = SAMPLE_DIR

BATTERY_SCHEDULE_FILENAMES = {
    "two_stage": "battery_usage_two_stage_summer_weekday_15min.csv",
    "three_stage": "battery_usage_three_stage_summer_weekday_15min.csv",
    "progressive": "battery_usage_progressive_summer_weekday_15min.csv",
}

WEATHER_PV_FILENAMES = {
    "sunny": "pv_curve_15min.csv",
    "cloudy": "cloudy_day_pv_curve_15min.csv",
    "rainy": "rain_day_pv_curve_15min.csv",
}

MAX_RETRY = 3


# ==========================================
# 階段一：寫出新的負載 CSV（設備強制開啟時段的 0/1 遮罩）
# ==========================================
def _time_to_step(time_str: str) -> int: #將時間轉成步數 提供給hems_basecontrol.py/server.py 使用96個元素的list做使用
    return config.time_to_interval(time_str)

#CYCLE_PROFILES是固定週期設備的專屬曲線資料
#因為不是所有設備打開就是同一個功率跑到底，洗衣機，烘衣機這類的東西 會經歷 放水 洗衣 脫水的環節 功率是會上下變動的 所以要額外去自訂他的曲線，工作週期也會長短不一要看設備
CYCLE_PROFILES = {
    "ep_washer_an": [1.0, 0.8, 0.5, 0.5, 0.8, 0.6, 0.2, 0.0],#洗衣機
    "ep_dryer_bn":  [0.0, 0.9, 1.0, 1.0, 0.85, 0.4, 0.0],#烘衣機
}

#把「幾步的曲線」伸縮成「任意長度」
def _resample_profile(profile: list, target_len: int) -> np.ndarray:#-> np.ndarray 表示這個函式回傳值的型態是 NumPy 的陣列
    profile = np.asarray(profile, dtype=float)
    if target_len <= 0:#如果如果目標長度是 0 或負數（不合理的輸入),直接回傳一個空陣列,避免後面的計算出錯
        return np.array([])
    if len(profile) == 1:
        return np.full(target_len, profile[0])
    #不管原始曲線有幾步（洗衣機8步、烘衣機7步),都先把它們壓縮成「進度百分比」（x_old,從 0% 到 100% 的進度軸),不再用「第幾步」這種絕對數字去描述位置
    x_old = np.linspace(0, 1, len(profile))#用linspace 函數，在 0 到 1 之間，平均切出與 profile 長度相同數量的點
    x_new = np.linspace(0, 1, target_len)#把「這次真正想要的長度」（例如使用者設定開啟90分鐘 = 6步),也切成同樣 0~1 的進度軸。
    return np.interp(x_new, x_old, profile)

def _build_pattern_baseline() -> pd.DataFrame:
    """讀 template（額定最大值）+ pattern（0~1 日用電曲線),逐欄相乘出有真實形狀的基準負載"""
     #TEMPLATE_LOAD_CSV = LoadShapes_All_Nodes_15min_template.csv
     #PATTERN_LOAD_CSV  = LoadShapes_All_pattern.csv
    if not TEMPLATE_LOAD_CSV.exists():
        raise FileNotFoundError(f"找不到負載模板：{TEMPLATE_LOAD_CSV}")
    if not PATTERN_LOAD_CSV.exists():
        raise FileNotFoundError(f"找不到日用電曲線檔：{PATTERN_LOAD_CSV}")

    df_template = pd.read_csv(TEMPLATE_LOAD_CSV)
    df_pattern = pd.read_csv(PATTERN_LOAD_CSV)

    if len(df_template) != len(df_pattern):
        raise ValueError(f"template（{len(df_template)}列）跟 pattern（{len(df_pattern)}列）筆數不一致") #檢查兩個csv檔案的欄位數有沒有一樣，因為要做相乘的動作
    #df_template["Time"] 和 df_pattern["Time"]分別取出兩個資料表中名為 "Time" 的那一欄數據（在 Pandas 中這叫 Series）
    #.reset_index(drop=True)作用：把這一欄的「索引（Index，即最左邊的 0, 1, 2... 行號）」重設，並且丟棄舊的索引（drop=True）
    #.all()這是 Pandas 的函數，意思是「是否全數皆為 True？」
    #如果「不是」所有時間都一樣（也就是：只要有任何時間對不起來），就執行 if 裡面的程式碼
    if not (df_template["Time"].reset_index(drop=True) == df_pattern["Time"].reset_index(drop=True)).all(): #驗證兩份檔案的「時間軸」逐列都對得上
        raise ValueError("template 跟 pattern 的 Time 欄位對不上")

    #驗證設備的名稱有沒有一樣
    device_cols = [c for c in df_template.columns if c not in ("Time", "Hour", "Minute")]
    pattern_cols = [c for c in df_pattern.columns if c not in ("Time", "Hour", "Minute")]
    missing = set(device_cols) - set(pattern_cols)#差集運算template 有、但 pattern 沒有
    extra = set(pattern_cols) - set(device_cols)#差集運算pattern 有、但 template 沒有的多餘欄位
    if missing or extra:
        raise ValueError(f"pattern.csv 欄位對不上：缺 {missing or '無'}，多 {extra or '無'}")

    df_baseline = df_template.copy()#先複製一份df_template 也就是LoadShapes_All_Nodes_15min_template.csv 的內容
    #把 Pandas 的資料，轉成 NumPy 的二維陣列格式
    #為什麼要轉：NumPy 陣列之間做 * 相乘，是逐一對應位置相乘（第1列乘第1列、第2欄乘第2欄……)
    #將「同一個設備、同一個時間點,額定值乘上使用習慣曲線倍率」
    #df_baseline[device_cols] = 把算出來的相乘結果，寫回 df_baseline 這個 DataFrame 裡對應的設備欄位
    df_baseline[device_cols] = df_template[device_cols].to_numpy() * df_pattern[device_cols].to_numpy()
    return df_baseline



def write_load_csv(device_schedules: list):#在按下按鈕後 第414行接受到請求後執行
    df = _build_pattern_baseline()
    df_template = pd.read_csv(TEMPLATE_LOAD_CSV)  # 額定功率一律從這裡查，不用 df.max()

    for dev in device_schedules:
        col = dev["column"]
        if col not in df.columns:
            raise ValueError(f"負載 CSV 沒有這個設備欄位：{col}")

        start_step = _time_to_step(dev["start_time"])#把 config裡面的停電開使時間例如15:00 跟關閉時間16:00抓出來改成 步數
        end_step = _time_to_step(dev["end_time"])
        if start_step >= end_step:
            raise ValueError(f"設備 {col} 的開始時間必須早於結束時間（目前 {dev['start_time']} ~ {dev['end_time']}）")#判斷填寫的人 有沒有填反

        if "on_power_kw" in dev:
            rated_power_w = float(dev["on_power_kw"]) * 1000.0 #去 dev 這個資料庫（字典）裡，抓出名字叫 on_power_kw（運轉功率，單位是千瓦/kW）的數值
        else:
            rated_power_w = float(df_template[col].max())
        #得到一個叫 rated_power_w 的數字——代表「這個設備被強制開啟時,要套用多少瓦特的功率」

        window_len = end_step - start_step

        if col in CYCLE_PROFILES:
            values = _resample_profile(CYCLE_PROFILES[col], window_len) * rated_power_w #
            #如果我設定的設備 有在CYCLE_PROFILES的list裡面，例如col 剛好是 "ep_washer_an" 或 "ep_dryer_bn" 這種有登記在案的固定週期設備，才走這條路徑
            #這裡的 window_len 對應到函式定義裡的 target_len 代表 使用者這次在 07_control.html 上,實際設定的開啟時段長度（換算成幾步)
        else:
            values = np.full(window_len, rated_power_w)

        df.iloc[start_step:end_step, df.columns.get_loc(col)] = values

    ACTIVE_LOAD_CSV.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(ACTIVE_LOAD_CSV, index=False)
    return ACTIVE_LOAD_CSV


# ==========================================
# 階段二：呼叫 PSO
# ==========================================
def run_pso_for_scenario(pricing, season, day_type, weather, monthly_cumulative_kwh,
                         outage_start, outage_end, bess_max_kw_override=None):
    settings = config.SimulationSettings(
        _time_to_step(outage_start) if outage_start is not None else 0,
        _time_to_step(outage_end) if outage_end is not None else 0,
        config.P_BESS_MAX_KW if bess_max_kw_override is None else bess_max_kw_override,
    )
    results = pso_main.run(
        ACTIVE_LOAD_CSV, WEB_DATA_DIR / WEATHER_PV_FILENAMES[weather],
        config.TARIFF_CSV_PATH, PSO_OUTPUT_DIR,
        scenario=(season, day_type, weather), settings=settings,
        tariff_types=(pricing,), monthly_used_kwh=monthly_cumulative_kwh,
    )
    result = results[pricing]
    # 目前情境的相容檔名供即時引擎及 OpenDSS 驗證讀取。
    active_schedule = PSO_OUTPUT_DIR / BATTERY_SCHEDULE_FILENAMES[pricing]
    copyfile(result["output_path"], active_schedule)
    copyfile(
        result["iteration_output_path"],
        PSO_OUTPUT_DIR / f"pso_iteration_history_{pricing}_{season}_{day_type}_15min.csv",
    )
    return result["battery_result"], active_schedule


# ==========================================
# 階段三：呼叫離線驗證線
# ==========================================
def run_offline_validation(mode: str, pricing: str, weather: str,
                            outage_start_step: int, outage_end_step: int):
    """
    呼叫 hems_basecontrol.run_simulation() 跑一次完整 24 小時。
    回傳 (是否過載, 警告 DataFrame, 歷史 DataFrame)

    現在 is_target_outage 已經跟 mode 解耦，不用再用 mode='island' 當
    「觸發停電」的暫代手法了：baseline/pso 都可以直接傳入 outage_start_step/
    outage_end_step，沒有停電就傳 -1, -1（函式預設值）。

    補上存檔步驟：run_simulation() 本身只會存 bess_status/All_meter/floor
    設備明細這三種 CSV，不會存 _History.csv / _Warning_Report.csv——這兩個
    原本只有 main_hems.py 自己呼叫 save_history_and_warning() 才會產生。
    透過 API（scenario_switch.py）觸發時之前完全沒有這一步，導致離線驗證
    跑完卻找不到 _History.csv，這裡補上，讓兩條路徑產生的檔案一致。
    """
    import hems_basecontrol

    schedule_filename = BATTERY_SCHEDULE_FILENAMES[pricing]

 #從這裡去觸發opendss的計算
    print(f"🔎 [天氣檢查] 離線驗證這次使用的 PV 檔案：{WEATHER_PV_FILENAMES[weather]}")
    df_history, df_warning = hems_basecontrol.run_simulation(
        mode=mode,
        outage_start_step=outage_start_step,
        outage_end_step=outage_end_step,
        battery_schedule_filename=schedule_filename,
        pv_csv_filename=WEATHER_PV_FILENAMES[weather],
    )

    has_overload = not df_warning.empty

    # 存檔，檔名前綴跟 main_hems.py 的慣例一致（mode.capitalize()）
    prefix = mode.capitalize()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    df_history.to_csv(OUTPUT_DIR / f"{prefix}_History.csv", index=False, encoding="utf-8-sig")
    warning_path = OUTPUT_DIR / f"{prefix}_Warning_Report.csv"
    if not df_warning.empty:
        df_warning.to_csv(warning_path, index=False, encoding="utf-8-sig")
    else:
        warning_path.unlink(missing_ok=True)

    return has_overload, df_warning, df_history


# ==========================================
#  電費計算：拿離線驗證跑出來的累積 kWh，套用 PSO 已經有的電價表
# ==========================================
METER_COLUMN = "總電錶T_當前累積功率(kWh)"  # ⚠️ 請對照你實際 df_history 的欄位名稱，若不同要改這裡


def compute_total_cost(df_history: pd.DataFrame, pricing: str, season: str, day_type: str, monthly_cumulative_kwh: float = 0.0) -> float:
    """
    用「總電錶T」這個電表的累積 kWh（df_history 每步都有記錄）算出全天總電費。
    價格曲線直接重用 PSO 隊友已經寫好的 build_price_curve()，不用另外重造輪子。
    """

    if METER_COLUMN not in df_history.columns:
        raise KeyError(
            f"df_history 裡沒有欄位 '{METER_COLUMN}'，"
            f"請確認 hems_basecontrol.py 實際輸出的電表欄位名稱，並修改這裡的 METER_COLUMN。"
            f"目前欄位有：{list(df_history.columns)[:20]} ..."
        )

# 改成
    cumulative_kwh = df_history[METER_COLUMN].to_numpy()
    # 第一步的用電量 = 累積值本身（假設從 0 開始）；之後每步 = 跟前一步的差值
    kwh_per_step = np.diff(cumulative_kwh, prepend=0.0)
    kwh_per_step = np.clip(kwh_per_step, 0, None)  # 避免电表重置或雜訊造成負值

    if pricing == "progressive":
        tariff = pso_main._read_tariff_csv(config.PROGRESSIVE_TARIFF_CSV_PATH)
        cost = pso_main.build_progressive_cost(tariff, season, monthly_cumulative_kwh)
        return round(cost(float(kwh_per_step.sum())), 2)

    tariff_df = pso_main._read_tariff_csv(config.TARIFF_CSV_PATH)
    tariff_type = pricing
    price_series = pso_main.build_price_curve(tariff_df, df_history["Time"], tariff_type,season=season, day_type=day_type,)

    total_cost = float(np.sum(kwh_per_step * price_series.to_numpy()))
    return round(total_cost, 2)

def compute_export_revenue(df_history: pd.DataFrame) -> tuple[float, float]:
    """
    用「總電錶T」的累積 kWh 算出全天賣電度數與賣電收入。
    電表 T 每 15 分鐘的變化量為負時，代表 PV 餘電送入電網（電池只放給自家負載，不會送電），
    以躉購費率計價。回傳 (賣電度數, 賣電收入)。
    """
    cumulative_kwh = df_history[METER_COLUMN].to_numpy()
    kwh_per_step = np.diff(cumulative_kwh, prepend=0.0)
    export_kwh = float(np.clip(-kwh_per_step, 0, None).sum())  # 只取負值（送電）的部分
    return round(export_kwh, 3), round(export_kwh * config.FEED_IN_RATE, 2)

SOC_COLUMN = "電池_SOC(%)"

# 改成
def compute_battery_asset_value(df_history: pd.DataFrame, pricing: str, season: str, day_type: str, monthly_cumulative_kwh: float = 0.0) -> float:
    """
    把「這一天結束時，電池電量跟起點相比的變化」折算成金錢價值。
    邏輯：價值 =（結束電量 − 起始電量）× 這份電價表裡最便宜的離峰價格
    正值：比起點多存的電，視為隔天可少買的電（從電費扣掉）
    負值：比起點少的電，隔天要用離峰電價買回來（加到電費上）
    """
# 改成
    final_soc_percent = df_history[SOC_COLUMN].iloc[-1]
    final_soc_kwh = (final_soc_percent / 100.0) * config.BESS_CAPACITY_KWH
    initial_soc_kwh = config.INITIAL_SOC * config.BESS_CAPACITY_KWH
    # 方案 B：只計算「比起點少」的部分（隔天一定要補回來，扣分）；多存的電不確定用不用得到，不加分
    delta_kwh = min(final_soc_kwh - initial_soc_kwh, 0.0)

    if pricing == "progressive":
        tariff = pso_main._read_tariff_csv(config.PROGRESSIVE_TARIFF_CSV_PATH)
        cumulative_kwh = df_history[METER_COLUMN].to_numpy()
        purchases = np.diff(cumulative_kwh, prepend=0.0).clip(min=0).sum()
        cost = pso_main.build_progressive_cost(
            tariff, season, monthly_cumulative_kwh + float(purchases),
        )
        return round(-cost(-delta_kwh), 2)

    tariff_df = pso_main._read_tariff_csv(config.TARIFF_CSV_PATH)
    tariff_type = pricing

    rules = tariff_df.loc[
        (tariff_df["tariff_type"] == tariff_type)
        & (tariff_df["charge_type"] == "energy")
        & (tariff_df["season"] == season)
        & (tariff_df["day_type"] == day_type)
    ]
    cheapest_price = rules["price"].min()

    return round(delta_kwh * cheapest_price, 2)  # 正：多存的電的價值；負：少掉的電的補電成本  


# ==========================================
# 階段四：重置即時引擎（讓 server.py 常駐的 OpenDSS 讀新設定）
# ==========================================
def reset_online_engine(server_module, pricing: str, weather: str, outage: dict | None = None,outage_start_step: int = -1, outage_end_step: int = -1):
    """
    server_module：直接把 server.py 這個已載入的模組傳進來，
    這樣可以直接改它的全域變數，不用重啟整個 process。

    改用 server_module.RAW_DATA_DIR / server_module.PSO_OUTPUT_DIR
    （對應 server.py 裡新的路徑常數），不再是單一個 TARGET_DATA_DIR。
    """
    schedule_filename = BATTERY_SCHEDULE_FILENAMES[pricing]
    pv_filename = WEATHER_PV_FILENAMES[weather]
    server_module.current_pv_csv_filename = pv_filename
    server_module.df_pv_brain = pd.read_csv(server_module.os.path.join(
        server_module.RAW_DATA_DIR, pv_filename
    ))
    server_module.pv_w_list = server_module.df_pv_brain["pv_kw"].tolist()

    server_module.df_loads_brain = pd.read_csv(ACTIVE_LOAD_CSV)
    load_cols = [c for c in server_module.df_loads_brain.columns if c not in ("Time", "Hour", "Minute")]
    server_module.total_load_w_list = server_module.df_loads_brain[load_cols].sum(axis=1).tolist()

    df_pso = pd.read_csv(server_module.os.path.join(
        server_module.PSO_OUTPUT_DIR, schedule_filename
    ))

    
    server_module.pso_kw_list = df_pso["battery_power_kw"].tolist()

    server_module.startup_event()  # 重建電路
    server_module.current_step = 0 # 改變的是server.py 裡的那個 current_step 變數
    server_module.is_island_mode = False
    server_module.outage_start_step = outage_start_step
    server_module.outage_end_step = outage_end_step
    server_module.CURRENT_SCENARIO = {"pricing": pricing, "outage": outage}
    
   
# ==========================================
# 主流程：串起以上四個階段，含過載重試 + baseline 對比
# 因為config_json 這個參數,應該要傳一個 Python 字典進來 所以用dict
# server_module目前正在執行中的 server.py 這個模組本身
# ==========================================
def switch_scenario(config_json: dict, server_module):#兩個參數config_json跟server_module ，函式裡面看到的 config_json["pricing"]、config_json.get("outage")就是到打包過來的config裡面抓資料
    """
    config_json 範例：
    {
        "pricing": "two_stage",
        "outage": {"start_time": "13:00", "end_time": "15:00"},   # 沒勾選就傳 null
        "device_schedules": [
            {"column": "l1_airc_abn", "start_time": "14:00", "end_time": "16:00", "on_power_kw": 1.2}
        ]
    }
    回傳 dict，直接被 FastAPI 路由回傳給前端，包含 PSO / Baseline 兩邊的總電價可供主頁對比。
    """
    pricing = config_json["pricing"]
     # 提早驗證，避免打錯字被靜默當成 three_stage 處理
    if pricing not in ("two_stage", "three_stage", "progressive"): #限定字的內容 如果pricing這個變數的內容不在two_stage跟three_stage  若未來要加時間電價 要在這裡新增
        raise ValueError(f"pricing 必須是 'two_stage' 或 'three_stage'或 'progressive'，收到的是：{pricing}")#有錯誤會顯示
    
    season = config_json["season"]
    day_type = config_json["day_type"]
    weather = config_json["weather"]
    monthly_cumulative_kwh = float(config_json.get("monthly_cumulative_kwh", 0.0))
    if season not in config.SEASONS or day_type not in config.DAY_TYPES or weather not in WEATHER_PV_FILENAMES:
        raise ValueError("季節、日別或天氣設定無效")
    if not isfinite(monthly_cumulative_kwh) or monthly_cumulative_kwh < 0:
        raise ValueError("本月已用度數須為非負的有限數值")

   

    outage = config_json.get("outage")#抓出 json裡面的 停電資訊
    device_schedules = config_json.get("device_schedules", [])#

    outage_start = outage["start_time"] if outage else None
    outage_end = outage["end_time"] if outage else None
    outage_start_step = _time_to_step(outage_start) if outage else -1
    outage_end_step = _time_to_step(outage_end) if outage else -1
    if outage and outage_start_step >= outage_end_step:
        raise ValueError("停電開始時間須早於結束時間")

    # --- 前端防呆的最後一道防線：停電時段跟強制開啟的設備時段有沒有重疊 ---
    if outage:
        for dev in device_schedules:
            dev_start = _time_to_step(dev["start_time"])
            dev_end = _time_to_step(dev["end_time"])
            overlap = max(dev_start, outage_start_step) < min(dev_end, outage_end_step)
            if overlap:
                return {
                    "status": "conflict",
                    "message": f"設備 {dev['column']} 的強制開啟時段與停電時段重疊，請調整設定"
                }

    # --- 步驟一：先寫負載 CSV（PSO 版跟 baseline 版共用同一份負載資料）---
    write_load_csv(device_schedules)

    # --- 步驟二 + 三：跑 PSO，並驗證有沒有過載，過載就重試 ---
    bess_override = None
    df_pso_history = None
    for attempt in range(MAX_RETRY + 1):
        print(f"🔁 [重試檢查] 第 {attempt} 次嘗試，目前 bess_override={bess_override}")
        #run_pso_for_scenario(pricing, season, day_type, outage_start, outage_end, bess_override)
        run_pso_for_scenario(pricing, season, day_type, weather, monthly_cumulative_kwh, outage_start, outage_end, bess_override)
        

        has_overload, df_warning, df_pso_history = run_offline_validation(
            mode="pso",
            pricing=pricing,
            weather=weather,
            outage_start_step=outage_start_step,
            outage_end_step=outage_end_step,
        )

        if not has_overload:
            break

        if attempt == MAX_RETRY:
            return {
                "status": "failed",
                "message": "目前設定下找不到不過載的排程方案，請調整設備或停電時間",
                "warning_preview": df_warning.head(10).to_dict(orient="records"),
            }

        # ⚠️ 暫代的「修正」：每次重試把電池最大功率打八折，不是真正讀懂警告內容去修正
        current_max = bess_override or 5.0
        bess_override = round(current_max * 0.8, 2)

    # 階段三之二：用同一份負載資料額外跑一次 baseline，取得對比用的未優化總電價 ---
    # 這裡不管過不過載都會記錄下來，因為規格書寫的是「未優化電路不放上網站即時運行，
    # 只在背景跑一次拿電價做對比」，baseline 過載與否不影響 PSO 版本能不能上線。
    _, df_baseline_warning, df_baseline_history = run_offline_validation(
        mode="baseline",
        pricing=pricing,
        weather=weather,
        outage_start_step=outage_start_step,
        outage_end_step=outage_end_step,
    )

    #讀 df_baseline_history 裡「總電錶T」的累積 kWh
    #相鄰兩步相減,算出每一步實際買了多少電
    #對照電價表,依照每一步落在離峰還是尖峰,乘上對應價格
    #分別加總兩個模式消耗的總功率
    pso_total_cost = compute_total_cost(df_pso_history, pricing, season, day_type, monthly_cumulative_kwh) 
    baseline_total_cost = compute_total_cost(df_baseline_history, pricing, season, day_type, monthly_cumulative_kwh)


    # 把「電池剩餘電量」折算成資產價值，從成本裡扣掉（存越多電，等於變相少花錢）
    pso_battery_asset_value = compute_battery_asset_value(df_pso_history, pricing, season, day_type, monthly_cumulative_kwh)
    baseline_battery_asset_value = compute_battery_asset_value(df_baseline_history, pricing, season, day_type, monthly_cumulative_kwh)

    # 賣電收入（PV 餘電 × 躉購費率）
    pso_export_kwh, pso_export_revenue = compute_export_revenue(df_pso_history)
    baseline_export_kwh, baseline_export_revenue = compute_export_revenue(df_baseline_history)

    # 淨電費 = 買電費 − 賣電收入 − 電池電量變化價值
    pso_adjusted_cost = round(pso_total_cost - pso_export_revenue - pso_battery_asset_value, 2)
    baseline_adjusted_cost = round(baseline_total_cost - baseline_export_revenue - baseline_battery_asset_value, 2)

    savings = round(baseline_adjusted_cost - pso_adjusted_cost, 2)

    # --- 階段四：重置即時引擎（只有 PSO 版本會被搬上網站即時展示）---
    reset_online_engine(server_module, pricing, weather, outage, outage_start_step, outage_end_step)
    #呼叫天氣季節的設定值
    server_module.CURRENT_SCENARIO.update({
        "season": season,
        "day_type": day_type,
        "weather": weather,
        "monthly_cumulative_kwh": monthly_cumulative_kwh,
        "device_schedules": device_schedules,
    })

    server_module.CURRENT_COST_SUMMARY = {
        "pso_cost": pso_adjusted_cost,
        "baseline_cost": baseline_adjusted_cost,
        "savings": savings,
}

    return {
        "status": "success",
        "message": "切換成功",
        "pso_total_cost": pso_total_cost,              # 原始電費（未考慮電池餘電）
        "baseline_total_cost": baseline_total_cost,     # 原始電費（未考慮電池餘電）
        "pso_battery_asset_value": pso_battery_asset_value,
        "baseline_battery_asset_value": baseline_battery_asset_value,
        "pso_adjusted_cost": pso_adjusted_cost,          # 扣掉電池餘電價值後的「真實成本」
        "baseline_adjusted_cost": baseline_adjusted_cost,
         "savings": savings,                              # 現在是用 adjusted_cost 算出來的
        "pso_export_kwh": pso_export_kwh,                # 賣電度數
        "pso_export_revenue": pso_export_revenue,        # 賣電收入
        "baseline_export_kwh": baseline_export_kwh,
        "baseline_export_revenue": baseline_export_revenue,
        "baseline_had_overload": not df_baseline_warning.empty,
    }#這裡面的東西會被送到 07網站去顯示 730行