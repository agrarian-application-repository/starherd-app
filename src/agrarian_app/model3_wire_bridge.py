"""Strict conversion of a <=5kB Model-3 v2 *wire payload* to backend v0.1.

This runs on Node 2 after socket reassembly and authenticated gateway delivery.
It never accepts raw inference diagnostics, imagery, bounding boxes or model paths.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import math
from typing import Any

MAX_WIRE_BYTES = 5000
HEADINGS = (
    "Step 1 - Presence and count",
    "Step 2 - Observation overview",
    "Step 3 - Distribution and grouping",
    "Step 4 - Behaviour and activity",
    "Step 5 - Potential events / anomalies",
    "Step 6 - Health and welfare indicators",
    "Step 7 - Environment / relevant surroundings",
    "Step 8 - Observation limitations",
)
TOPICS = ("latest_observation", "mission_summary")


class WireBridgeError(ValueError):
    pass


def _canonical_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _timestamp(value: Any) -> str:
    if not isinstance(value, str):
        raise WireBridgeError("Invalid timestamp")
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None:
            raise ValueError("Missing timezone")
    except ValueError as exc:
        raise WireBridgeError("Invalid timezone-aware timestamp") from exc
    if date.astimezone(timezone.utc) > datetime.now(timezone.utc):
        raise WireBridgeError("Observation timestamp is in the future")
    return date.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_steps(text: str) -> list[str]:
    if not isinstance(text, str):
        raise WireBridgeError("context must be a string")
    lines = text.splitlines()
    starts = []
    for index, line in enumerate(lines):
        if line.strip() in HEADINGS:
            starts.append((HEADINGS.index(line.strip()), index))
        elif re.fullmatch(r"Step\s+\d+\s*-.*", line.strip()):
            raise WireBridgeError("Unknown or malformed Step heading")
    if [n for n, _ in starts] != list(range(8)):
        raise WireBridgeError("Exactly the canonical eight Step headings are required")
    parts = []
    for i, (_, start) in enumerate(starts):
        stop = starts[i + 1][1] if i < 7 else len(lines)
        body = " ".join(ln.strip() for ln in lines[start + 1:stop] if ln.strip())
        if not body:
            raise WireBridgeError(f"Step {i+1} body is empty")
        parts.append(body)
    return parts


def convert_model3_wire(wire: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(wire, dict) or len(_canonical_bytes(wire)) > MAX_WIRE_BYTES:
        raise WireBridgeError("Expected a <=5000 UTF-8 byte Model-3 wire object")
    # Fail closed: never accidentally forward the full inference report.
    if not {"v", "message_id", "mission_id", "ts", "type", "source", "observation", "context"}.issubset(wire):
        raise WireBridgeError("Missing Model-3 wire contract fields")
    required = {"v", "message_id", "mission_id", "ts", "type", "source", "observation", "context"}
    if set(wire) not in (required, required | {"geo"}):
        raise WireBridgeError("Unexpected top-level diagnostic fields")
    if wire["v"] != "2" or wire["type"] != "livestock_context":
        raise WireBridgeError("Unsupported Model-3 wire contract")
    obs = wire["observation"]
    if not isinstance(obs, dict):
        raise WireBridgeError("Missing structured observation")
    present, count = obs.get("livestock_present"), obs.get("livestock_count")
    if not isinstance(present, bool) or type(count) is not int or count < 0 or (present != (count > 0)):
        raise WireBridgeError("Inconsistent authoritative Presence/Count")
    steps = _parse_steps(wire["context"])
    match = re.search(r"\bPresence:\s*(Yes|No)\b", steps[0])
    if not match or (match.group(1) == "Yes") != present:
        raise WireBridgeError("Step 1 disagrees with authoritative Presence")
    over_match = re.search(r"\bCount:\s*>\s*(\d+)\b", steps[0])
    if over_match:
        if count <= int(over_match.group(1)):
            raise WireBridgeError("Step 1 Count disagrees with raw Count")
    else:
        count_match = re.search(r"\bCount:\s*(\d+)(?:\s*[-–]\s*(\d+))?\b", steps[0])
        if not count_match:
            raise WireBridgeError("Missing Step 1 Count")
        lower = int(count_match.group(1))
        upper = int(count_match.group(2) or lower)
        if not lower <= count <= upper:
            raise WireBridgeError("Step 1 Count disagrees with raw Count")
    message_id = wire["message_id"]
    mission_id = wire["mission_id"]
    if not isinstance(message_id, str) or not 1 <= len(message_id) <= 128:
        raise WireBridgeError("Invalid message_id")
    if not isinstance(mission_id, str) or not 1 <= len(mission_id) <= 128:
        raise WireBridgeError("Invalid mission_id")
    stamp = _timestamp(wire["ts"])
    geo = validate_wire_geo(wire.get("geo"), stamp)
    observed = geo["captured_utc"] if geo and "captured_utc" in geo else stamp
    short = hashlib.sha256((mission_id + "\0" + message_id).encode()).hexdigest()[:24]
    # Keep step-local evidence separate; do not invent BCS, diagnoses or scores.
    observations = [
        {
            "observation_id": f"obs_model3_{short}_{i}",
            "observation_type": "livestock_step",
            "label": f"step_{i}",
            "summary": value[:500],
            "observed_at": observed,
            "attributes": {"step_id": i},
        }
        for i, value in enumerate(steps, 1)
    ]
    # Step text may be >500 characters; keep full context via summary, but
    # do not silently misrepresent an overlong per-step observation.
    if any(len(step) > 500 for step in steps):
        raise WireBridgeError("Step body exceeds backend observation maxLength 500")
    return {
        "schema_version": "star-herd-context/v0.1",
        "context_payload_id": f"ctx_model3_{short}",
        "profile_id": "star-herd",
        "generated_at": stamp,  # Deterministic replay: same wire message -> same vector fingerprint.
        "observed_at": observed,
        "context": {"mission_id": mission_id, "session_id": None},
        "source": {
            "source_id": f"source_model3_{short}", "source_type": "uav", "device_ref": None,
            "producer": {"name": "STAR-HERD-Model3", "version": "v56.31-bridge"},
        },
        "location": geo["location"] if geo else None,
        "summary": {"text": steps[1][:1000], "language": "en"},
        "observations": observations,
        "event_refs": [],
        "queryable_topics": list(TOPICS),
        "extensions": {
            "star_herd_model3": {
                "livestock_present": present,
                "livestock_count": count,
                "livestock_count_range": obs.get("livestock_count_range"),
                "count_reporting_policy": obs.get("count_reporting_policy"),
                "wire_message_id": message_id,
                **({"uav_metadata": geo["extras"]} if geo else {}),
            }
        },
    }


def decode_model3_wire(raw: bytes) -> dict[str, Any]:
    if len(raw) > MAX_WIRE_BYTES:
        raise WireBridgeError("Model-3 wire payload exceeds 5000 bytes")
    try:
        return convert_model3_wire(json.loads(raw.decode("utf-8")))
    except (UnicodeError, json.JSONDecodeError, TypeError, OverflowError) as exc:
        raise WireBridgeError("Invalid Model-3 wire JSON") from exc


def validate_wire_geo(value: Any, processed_at: str) -> dict[str, Any] | None:
    """Bounded extension; never treat aircraft coordinates as cow coordinates."""
    if value is None:
        return None
    if not isinstance(value, dict) or not value or set(value) - {"lat","lon","alt","rel","gy","fy","ct","tz","src"}:
        raise WireBridgeError("Invalid geo extension fields")
    if value.get('src') != 'exif':
        raise WireBridgeError("Unsupported location provenance")
    def n(k, minimum=None, maximum=None):
        x = value.get(k)
        if x is None: return None
        if type(x) not in (float, int) or not math.isfinite(x):
            raise WireBridgeError("Invalid geo number")
        if (minimum is not None and x < minimum) or (maximum is not None and x > maximum):
            raise WireBridgeError("Geo coordinate out of range")
        return x
    lat, lon = n('lat',-90,90), n('lon',-180,180)
    if (lat is None) != (lon is None):
        raise WireBridgeError("Geo latitude/longitude must be paired")
    if lat is None and any(k in value for k in ('alt','rel','gy','fy')):
        raise WireBridgeError("Geo altitude/heading without a position")
    loc = {'latitude':lat,'longitude':lon} if lat is not None else None
    alt = n('alt')
    if alt is not None: loc['altitude_m'] = alt
    extras = {'location_source':'image_exif', 'coordinate_subject':'uav_camera'}
    for wire_key, key in (('rel','relative_altitude_m'),('gy','gimbal_yaw_deg'),('fy','flight_yaw_deg')):
        v = n(wire_key)
        if v is not None: extras[key] = v
    ct = value.get('ct')
    if ct is not None:
        if not isinstance(ct,str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d',ct):
            raise WireBridgeError("Invalid capture local time")
        try: datetime.fromisoformat(ct)
        except ValueError as exc: raise WireBridgeError("Invalid capture local time") from exc
        extras['captured_at_local'] = ct
    tz = value.get('tz')
    if tz is not None:
        if ct is None or not isinstance(tz,str) or not re.fullmatch(r'[+-](?:0\d|1[0-4]):[0-5]\d',tz):
            raise WireBridgeError("Invalid explicit capture UTC offset")
        dt = datetime.fromisoformat(ct + tz).astimezone(timezone.utc)
        utc_stamp = dt.isoformat(timespec='seconds').replace('+00:00','Z')
        if dt > datetime.fromisoformat(processed_at.replace('Z','+00:00')):
            raise WireBridgeError("Capture time cannot exceed processing time")
        extras['capture_utc_offset'] = tz
        extras['captured_at_utc'] = utc_stamp
    if loc is None and ct is None:
        raise WireBridgeError("Empty geo extension")
    out = {'location':loc, 'extras':extras}
    if 'captured_at_utc' in extras: out['captured_utc'] = extras['captured_at_utc']
    return out
