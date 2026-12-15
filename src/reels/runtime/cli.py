"""Локальный запуск без учётных записей и сетевых запросов."""

import argparse
import json
from dataclasses import asdict

from reels.adapters.synthetic import synthetic_observation
from reels.application.demo import Settings, run_demo


def main() -> None:
    parser = argparse.ArgumentParser(prog="reels", description="Проверка обработки показа Reels")
    parser.add_argument("command", choices=["demo"], help="обработать один вымышленный показ")
    parser.parse_args()

    observation = run_demo(synthetic_observation, Settings())
    data = asdict(observation)
    data["observed_at"] = observation.observed_at.isoformat()
    result = {"mode": "demo", "schema_version": 1, "observation": data}
    print(json.dumps(result, ensure_ascii=False))
