"""Shared website inputs and generated files."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WEB_DATA_DIR = PROJECT_ROOT / "data" / "inputs" / "website"
RUNTIME_DIR = PROJECT_ROOT / "output" / "website"
ACTIVE_LOAD_CSV = RUNTIME_DIR / "LoadShapes_All_Nodes_15min.csv"
PSO_OUTPUT_DIR = RUNTIME_DIR / "pso"
SAMPLE_DIR = RUNTIME_DIR / "open_dss"
