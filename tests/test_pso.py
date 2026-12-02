"""PSO 電池 SOC 動態下限的回歸測試。"""

import unittest

import numpy as np
import pandas as pd

from pso.config import (
    BESS_CAPACITY_KWH,
    NUM_INTERVALS,
    OUTAGE_END_INDEX,
    OUTAGE_SOC_MIN,
    OUTAGE_START_INDEX,
    SOC_MIN,
    TARGET_FINAL_SOC,
    SimulationSettings,
)
from pso.main import simulate_best_schedule
from pso.pso import battery_energy_change_kwh, limit_bess_power_by_soc


OUTAGE_SETTINGS = SimulationSettings(OUTAGE_START_INDEX, OUTAGE_END_INDEX)


class DynamicSocLimitTests(unittest.TestCase):
    def test_normal_operation_keeps_twenty_percent_floor(self):
        energy_kwh = SOC_MIN * BESS_CAPACITY_KWH

        actual_power_kw = limit_bess_power_by_soc(energy_kwh, 1.0)

        self.assertAlmostEqual(actual_power_kw, 0.0)

    def test_outage_can_discharge_below_twenty_percent(self):
        energy_kwh = SOC_MIN * BESS_CAPACITY_KWH

        actual_power_kw = limit_bess_power_by_soc(
            energy_kwh,
            5.0,
            outage=True,
        )
        remaining_energy_kwh = (
            energy_kwh + battery_energy_change_kwh(actual_power_kw)
        )

        self.assertGreater(actual_power_kw, 0.0)
        self.assertLess(remaining_energy_kwh, energy_kwh)
        self.assertGreaterEqual(
            remaining_energy_kwh,
            OUTAGE_SOC_MIN * BESS_CAPACITY_KWH,
        )

    def test_outage_stops_discharge_at_ten_percent(self):
        energy_kwh = OUTAGE_SOC_MIN * BESS_CAPACITY_KWH

        actual_power_kw = limit_bess_power_by_soc(
            energy_kwh,
            1.0,
            outage=True,
        )

        self.assertAlmostEqual(actual_power_kw, 0.0)

    def test_noncritical_load_is_shed_during_outage(self):
        times = [
            f"{minute // 60:02d}:{minute % 60:02d}"
            for minute in range(0, 24 * 60, 15)
        ]
        input_data = pd.DataFrame(
            {
                "Time": times,
                "load_kw": np.full(NUM_INTERVALS, 5.0),
                "critical_load_kw": np.zeros(NUM_INTERVALS),
                "pv_kw": np.zeros(NUM_INTERVALS),
            }
        )

        result = simulate_best_schedule(
            input_data,
            np.zeros(NUM_INTERVALS),
            settings=OUTAGE_SETTINGS,
        )

        outage_power = result.loc[
            OUTAGE_START_INDEX : OUTAGE_END_INDEX - 1,
            "battery_power_kw",
        ]
        self.assertTrue(np.allclose(outage_power, 0.0))

    def test_schedule_recovers_from_ten_to_forty_percent_by_midnight(self):
        times = [
            f"{minute // 60:02d}:{minute % 60:02d}"
            for minute in range(0, 24 * 60, 15)
        ]
        input_data = pd.DataFrame(
            {
                "Time": times,
                "load_kw": np.zeros(NUM_INTERVALS),
                "critical_load_kw": np.zeros(NUM_INTERVALS),
                "pv_kw": np.zeros(NUM_INTERVALS),
            }
        )
        input_data.loc[
            OUTAGE_START_INDEX : OUTAGE_END_INDEX - 1,
            ["load_kw", "critical_load_kw"],
        ] = 5.0

        result = simulate_best_schedule(
            input_data,
            np.zeros(NUM_INTERVALS),
            settings=OUTAGE_SETTINGS,
        )

        self.assertAlmostEqual(
            result.loc[OUTAGE_END_INDEX - 1, "soc_percent"],
            OUTAGE_SOC_MIN * 100.0,
        )
        self.assertGreater(
            result.loc[OUTAGE_END_INDEX, "soc_percent"],
            OUTAGE_SOC_MIN * 100.0,
        )
        self.assertAlmostEqual(
            result.iloc[-1]["soc_percent"],
            TARGET_FINAL_SOC * 100.0,
        )

    def test_late_outage_with_low_power_warns_and_returns_schedule(self):
        settings = SimulationSettings(72, 94, 2.56)
        data = pd.DataFrame({
            "Time": [f"{i // 4:02d}:{i % 4 * 15:02d}" for i in range(NUM_INTERVALS)],
            "load_kw": 5.0,
            "critical_load_kw": 5.0,
            "pv_kw": 0.0,
        })
        with self.assertWarns(UserWarning):
            result = simulate_best_schedule(data, np.zeros(NUM_INTERVALS), settings=settings)
        self.assertEqual(len(result), NUM_INTERVALS)
        self.assertEqual(result["is_outage"].sum(), 22)
        self.assertLess(result.iloc[-1]["soc_percent"], 40)
        self.assertAlmostEqual(result.iloc[94]["battery_power_kw"], -2.56)


if __name__ == "__main__":
    unittest.main()
