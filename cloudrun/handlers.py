"""Load the Lambda handlers by path so the shared ``handler.py`` name does not collide."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SHARED = ROOT / "shared" / "python"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_handler(module_name: str, relative_path: str) -> ModuleType:
    path = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {relative_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


detector = load_handler("cloudrun_detector_handler", "detect/detector/handler.py")
request_handler = load_handler("cloudrun_request_handler", "detect/request_handler/handler.py")
cross_checker = load_handler(
    "cloudrun_cross_checker_handler", "alert-show/cross_checker/handler.py"
)
alert_api = load_handler("cloudrun_alert_api_handler", "alert-show/api_handler/handler.py")
