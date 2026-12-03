"""PSO 演算法、目標函數與共用電池計算。"""

from secrets import randbits

import numpy as np

from pso.config import (
    ALLOW_GRID_CHARGING,
    BESS_CAPACITY_KWH,
    COGNITIVE_COEFFICIENT,
    CRITICAL_SHORTAGE_PENALTY_WEIGHT,
    CURTAILMENT_PENALTY_WEIGHT,
    DEFAULT_SETTINGS,
    FEED_IN_RATE,
    DT,
    EARLY_STOP_PATIENCE,
    EARLY_STOP_REL_TOLERANCE,
    ETA_CHARGE,
    ETA_DISCHARGE,
    FINAL_SOC_PENALTY_WEIGHT,
    INERTIA_MAX,
    INERTIA_MIN,
    INITIAL_SOC,
    MAX_ITERATIONS,
    MIN_ITERATIONS,
    NUM_INTERVALS,
    NUM_PARTICLES,
    OUTAGE_SOC_MIN,
    SOCIAL_COEFFICIENT,
    SOC_MAX,
    SOC_MIN,
    TARGET_FINAL_SOC,
)


def is_outage_interval(interval_index, settings=DEFAULT_SETTINGS):
    """判斷目前是否為停電時段；結束時間不包含在內。"""
    return settings.outage_start <= interval_index < settings.outage_end


def battery_energy_change_kwh(actual_bess_kw):
    """回傳一個時段的電池內部能量變化；充電為正、放電為負。"""
    if actual_bess_kw > 0:  # 放電
        return -(actual_bess_kw * DT / ETA_DISCHARGE)
    if actual_bess_kw < 0:  # 充電
        return (-actual_bess_kw * DT * ETA_CHARGE)
    return 0.0


def limit_bess_power_by_soc(current_energy_kwh, requested_bess_kw, outage=False, *, settings=DEFAULT_SETTINGS):
    """依供電狀態套用 SOC 下限，並限制在電池額定功率與 SOC 上限內。"""
    requested_bess_kw = float(  # 額定功率限制後的要求功率
        max(-settings.bess_max_kw, min(settings.bess_max_kw, requested_bess_kw))
    )
    minimum_soc = OUTAGE_SOC_MIN if outage else SOC_MIN  # 目前供電狀態的 SOC 下限
    min_energy_kwh = minimum_soc * BESS_CAPACITY_KWH  # SOC 下限對應的最低能量
    max_energy_kwh = SOC_MAX * BESS_CAPACITY_KWH  # SOC 上限對應的最高能量

    if requested_bess_kw > 0:  # 放電
        available_energy_kwh = max(  # 可供放電的能量
            current_energy_kwh - min_energy_kwh,
            0.0
        )
        max_discharge_kw = (  # SOC 限制下的最大放電功率
            available_energy_kwh * ETA_DISCHARGE / DT
        )
        return min(requested_bess_kw, max_discharge_kw)

    if requested_bess_kw < 0:  # 充電
        remaining_capacity_kwh = max(  # 可供充電的剩餘容量
            max_energy_kwh - current_energy_kwh,
            0.0
        )
        max_charge_kw = (  # SOC 限制下的最大充電功率
            remaining_capacity_kwh / (ETA_CHARGE * DT)
        )
        return max(requested_bess_kw, -max_charge_kw)

    return 0.0


def limit_bess_power_by_power_balance(
    requested_bess_kw,
    load_demand_kw,
    pv_kw,
    outage,
):
    """依電力平衡修正命令；停電時關鍵負載供電具有最高優先權。"""
    if outage:
        critical_shortfall_kw = max(  # 關鍵負載的功率缺口
            load_demand_kw - pv_kw,
            0.0,
        )
        if critical_shortfall_kw > 0:
            # 有缺口時自動要求電池補足；之後仍會套用 SOC 與額定功率限制。
            return critical_shortfall_kw

        # PV 已足夠供應關鍵負載：不需要放電，只能用剩餘 PV 充電。
        surplus_pv_kw = max(pv_kw - load_demand_kw, 0.0)  # 剩餘太陽能功率
        if requested_bess_kw < 0:
            return max(requested_bess_kw, -surplus_pv_kw)
        return 0.0

    if requested_bess_kw > 0:
        # 電池放電最多只補足「負載 - PV」的缺口。
        useful_discharge_kw = max(  # 不會造成逆送電的有效放電功率
            load_demand_kw - pv_kw,
            0.0,
        )
        return min(requested_bess_kw, useful_discharge_kw)

    if requested_bess_kw < 0 and not ALLOW_GRID_CHARGING:
        # 若未允許電網充電，正常供電時也只能使用剩餘 PV 充電。
        surplus_pv_kw = max(pv_kw - load_demand_kw, 0.0)  # 剩餘太陽能功率
        return max(requested_bess_kw, -surplus_pv_kw)

    return requested_bess_kw


def terminal_soc_request_kw(current_energy_kwh, interval_index, settings=DEFAULT_SETTINGS):
    """自回充起點起，平均補足剩餘時段所需的能量。"""
    if interval_index < settings.recovery_start:
        return None
    shortage = TARGET_FINAL_SOC * BESS_CAPACITY_KWH - current_energy_kwh
    remaining = NUM_INTERVALS - interval_index
    return -max(shortage, 0.0) / (ETA_CHARGE * DT * remaining)


def dispatch_interval(requested_kw, energy_kwh, interval, load_kw, critical_kw, pv_kw, settings):
    outage = is_outage_interval(interval, settings)
    demand_kw = critical_kw if outage else load_kw
    terminal_kw = terminal_soc_request_kw(energy_kwh, interval, settings)
    if terminal_kw is not None:
        requested_kw = terminal_kw
    balanced_kw = limit_bess_power_by_power_balance(requested_kw, demand_kw, pv_kw, outage)
    actual_kw = limit_bess_power_by_soc(energy_kwh, balanced_kw, outage, settings=settings)
    grid_kw = demand_kw - pv_kw - actual_kw
    return actual_kw, outage, grid_kw


def _validate_series(*series):
    if any(len(values) != NUM_INTERVALS for values in series):
        lengths = [len(values) for values in series]  # 各輸入序列的實際長度
        raise ValueError(f"所有輸入必須各有 {NUM_INTERVALS} 筆，目前長度為 {lengths}")


def hems_objective(
    bess_schedule_kw,
    critical_load_kw,
    noncritical_load_kw,
    pv_kw,
    price_per_kwh,
    *,
    tier_cost=None,
    settings=DEFAULT_SETTINGS,
):
    """計算一組 96 點電池排程的電費與限制懲罰，數值越小越好。"""
    _validate_series(
        bess_schedule_kw,
        critical_load_kw,
        noncritical_load_kw,
        pv_kw,
        price_per_kwh,
    )

    current_energy_kwh = INITIAL_SOC * BESS_CAPACITY_KWH  # 目前電池能量（kWh）
    total_cost = 0.0  # 累計購電費用
    grid_import_kwh = 0.0
    export_income = 0.0
    penalty = 0.0  # 累計限制懲罰值

    for t in range(NUM_INTERVALS):
        actual_kw, outage, grid_kw = dispatch_interval(
            bess_schedule_kw[t], current_energy_kwh, t,
            critical_load_kw[t] + noncritical_load_kw[t], critical_load_kw[t],
            pv_kw[t], settings,
        )
        current_energy_kwh += battery_energy_change_kwh(actual_kw)
        if outage:
            penalty += CRITICAL_SHORTAGE_PENALTY_WEIGHT * max(grid_kw, 0.0) * DT
            penalty += CURTAILMENT_PENALTY_WEIGHT * max(-grid_kw, 0.0) * DT
        else:
            interval_import_kwh = max(grid_kw, 0.0) * DT
            grid_import_kwh += interval_import_kwh
            total_cost += interval_import_kwh * price_per_kwh[t]
            export_income += max(-grid_kw, 0.0) * DT * FEED_IN_RATE

    final_soc = current_energy_kwh / BESS_CAPACITY_KWH  # 模擬結束時的 SOC
    penalty += (  # 累加終端 SOC 偏差懲罰
        FINAL_SOC_PENALTY_WEIGHT
        * max(TARGET_FINAL_SOC - final_soc, 0.0) ** 2
    )

    if tier_cost is not None:
        total_cost = tier_cost(grid_import_kwh)
    return total_cost - export_income + penalty


def run_pso(critical_load_kw, noncritical_load_kw, pv_kw, price_per_kwh, *, tier_cost=None, settings=DEFAULT_SETTINGS, trace=None, seed=None):
    """執行 96 維 PSO，回傳最佳排程、fitness 與逐代指標。"""
    _validate_series(
        critical_load_kw,
        noncritical_load_kw,
        pv_kw,
        price_per_kwh,
    )

    # 未指定時抽出新種子，記下實際使用的值，供之後重跑。
    seed = randbits(32) if seed is None else seed
    rng = np.random.default_rng(seed)
    lower_bound = -settings.bess_max_kw  # 粒子位置下限（最大充電功率）
    upper_bound = settings.bess_max_kw  # 粒子位置上限（最大放電功率）

    positions = rng.uniform(  # 所有粒子的目前位置（電池功率排程）
        lower_bound,
        upper_bound,
        size=(NUM_PARTICLES, NUM_INTERVALS),
    )
    velocities = rng.uniform(  # 所有粒子的目前速度
        -settings.bess_max_kw,
            size=(NUM_PARTICLES, NUM_INTERVALS),
    )

    def fitness(position):
        return hems_objective(
            position,
            critical_load_kw,
            noncritical_load_kw,
            pv_kw,
            price_per_kwh,
            tier_cost=tier_cost,
            settings=settings,
        )

    pbest_positions = positions.copy()  # 各粒子的歷史最佳位置
    pbest_fitness = np.array(  # 各粒子的歷史最佳適應值
        [fitness(position) for position in positions]
    )

    gbest_index = int(np.argmin(pbest_fitness))  # 全域最佳粒子索引
    gbest_position = pbest_positions[gbest_index].copy()  # 全域最佳位置
    gbest_fitness = float(pbest_fitness[gbest_index])  # 全域最佳適應值

    before_position = gbest_position.copy()  # PSO 迭代前的最佳位置
    before_fitness = gbest_fitness  # PSO 迭代前的最佳適應值

    def calculate_swarm_diversity():
        """計算所有粒子與粒子群中心的平均歐氏距離。"""
        centroid = positions.mean(axis=0)
        distances = np.linalg.norm(positions - centroid, axis=1)
        return float(distances.mean())

    iteration_history = [  # iteration=0 代表尚未開始更新粒子的初始狀態
        {
            "iteration": 0,
            "seed": seed,
            "inertia": float(INERTIA_MAX),
            "gbest_fitness": gbest_fitness,
            "iteration_best_fitness": float(pbest_fitness.min()),
            "mean_fitness": float(pbest_fitness.mean()),
            "std_fitness": float(pbest_fitness.std()),
            "swarm_diversity": calculate_swarm_diversity(),
        }
    ]
    if trace is not None:
        trace(0, positions, pbest_fitness, gbest_position, gbest_fitness)

    stopped_early = False
    stop_reason = f"已達最大迭代次數 {MAX_ITERATIONS}"
    last_relative_improvement = None

    for iteration in range(MAX_ITERATIONS):
        progress = iteration / max(MAX_ITERATIONS - 1, 1)  # 目前迭代進度
        inertia = (  # 線性遞減的慣性權重
            INERTIA_MAX + (INERTIA_MIN - INERTIA_MAX) * progress
        )
        current_fitness_values = np.empty(NUM_PARTICLES)

        for particle in range(NUM_PARTICLES):
            r1 = rng.random(NUM_INTERVALS)  # 個體學習隨機係數
            r2 = rng.random(NUM_INTERVALS)  # 群體學習隨機係數
            velocities[particle] = (  # 更新目前粒子的速度
                inertia * velocities[particle]
                + COGNITIVE_COEFFICIENT
                * r1
                * (pbest_positions[particle] - positions[particle])
                + SOCIAL_COEFFICIENT
                * r2
                * (gbest_position - positions[particle])
            )
            positions[particle] = np.clip(  # 更新目前粒子的位置
                positions[particle] + velocities[particle],
                lower_bound,
                upper_bound,
            )

            current_fitness = fitness(positions[particle])  # 目前粒子的適應值
            current_fitness_values[particle] = current_fitness
            if current_fitness < pbest_fitness[particle]:
                pbest_fitness[particle] = current_fitness  # 更新個體最佳適應值
                pbest_positions[particle] = (  # 更新個體最佳位置
                    positions[particle].copy()
                )

                if current_fitness < gbest_fitness:
                    gbest_fitness = float(current_fitness)  # 更新全域最佳適應值
                    gbest_position = positions[particle].copy()  # 更新全域最佳位置

        iteration_history.append(
            {
                "iteration": iteration + 1,
                "seed": seed,
                "inertia": float(inertia),
                "gbest_fitness": gbest_fitness,
                "iteration_best_fitness": float(current_fitness_values.min()),
                "mean_fitness": float(current_fitness_values.mean()),
                "std_fitness": float(current_fitness_values.std()),
                "swarm_diversity": calculate_swarm_diversity(),
            }
        )

        actual_iteration = iteration + 1
        if trace is not None:
            trace(actual_iteration, positions, current_fitness_values, gbest_position, gbest_fitness)
        if (
            actual_iteration >= MIN_ITERATIONS
            and actual_iteration >= EARLY_STOP_PATIENCE
        ):
            previous_gbest = iteration_history[
                -EARLY_STOP_PATIENCE - 1
            ]["gbest_fitness"]
            last_relative_improvement = (
                previous_gbest - gbest_fitness
            ) / max(abs(previous_gbest), 1e-12)

            if last_relative_improvement < EARLY_STOP_REL_TOLERANCE:
                stopped_early = True
                stop_reason = (
                    f"最近 {EARLY_STOP_PATIENCE} 代的 gbest_fitness "
                    f"相對改善率 {last_relative_improvement:.8e} "
                    f"小於門檻 {EARLY_STOP_REL_TOLERANCE:.8e}"
                )
                break

    return {
        "before_position": before_position,
        "before_fitness": before_fitness,
        "after_position": gbest_position,
        "after_fitness": gbest_fitness,
        "convergence_curve": np.asarray(
            [record["gbest_fitness"] for record in iteration_history]
        ),
        "iteration_history": iteration_history,
        "seed": seed,
        "actual_iterations": len(iteration_history) - 1,
        "stopped_early": stopped_early,
        "stop_reason": stop_reason,
        "last_relative_improvement": last_relative_improvement,
    }
