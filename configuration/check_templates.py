"""Offline syntax checks for Node 2 configuration templates."""

import json
import re
from pathlib import Path

root = Path(__file__).resolve().parent

keys = set()

for line in (root / "node2.env.example").read_text().splitlines():
    line = line.strip()

    if not line or line.startswith("#"):
        continue

    key, separator, value = line.partition("=")

    assert separator, "Invalid environment assignment"
    assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
    assert key not in keys, "Duplicate environment variable"

    keys.add(key)

assert keys, "Empty environment template"

services = json.loads(
    (root / "services.example.json").read_text()
)

assert isinstance(services, (dict, list)) and services

print("[PASS] Node 2 environment template syntax.")
print("[PASS] Service configuration JSON syntax.")
print("[PASS] Offline template checks completed.")
