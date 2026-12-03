"""Read safe delivery metadata for the local Hengshi dashboard."""
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo


CN = ZoneInfo("Asia/Shanghai")
STATUS = {
    "queued", "sending", "accepted", "rejected", "expired", "unconfirmed", "disabled",
    "invalid", "preparing", "pending_calendar", "pending_data", "pending_binding", "skipped", "transport_unavailable",
    "recipient_changed",
}
SAFE_CODE = re.compile(r"[A-Za-z0-9_:.|+-]{1,120}")


def _small_dict(path):
    try:
        with path.open("rb") as stream:
            value = json.loads(stream.read(2_000_000))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _time(value):
    if not isinstance(value, str) or len(value) > 50:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(CN) if stamp.tzinfo is not None else None
    except ValueError:
        return None


def _code(value):
    return value if isinstance(value, str) and SAFE_CODE.fullmatch(value) else None


def _row(record, now):
    status = _code(record.get("status"))
    category = _code(record.get("category"))
    queued = _time(record.get("queued_at"))
    updated = _time(record.get("updated_at")) or queued
    attempted = _time(record.get("attempted_at"))
    if not category or status not in STATUS or not updated or (queued or updated).date() != now.date():
        return None
    expires = _time(record.get("expires_at"))
    if status == "rejected" and expires is not None and expires <= now:
        status = "expired"
    attempts = record.get("attempts")
    batch_size = record.get("batch_size")
    return {
        "event_id": _code(record.get("event_id")),
        "category": category,
        "status": status,
        "updated_at": updated.isoformat(),
        "queued_at": queued.isoformat() if queued else None,
        "attempted_at": attempted.isoformat() if attempted else None,
        "attempts": attempts if type(attempts) is int and attempts >= 0 else None,
        "batch_size": batch_size if type(batch_size) is int and 1 <= batch_size <= 10 else None,
        "error": _code(record.get("error")),
    }


def _legacy_rows(path, now, cutoff):
    # Earlier bridge versions recorded each attempt on a text line.
    try:
        with path.open("rb") as stream:
            length = stream.seek(0, 2)
            stream.seek(max(0, length - 65_536))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        parts = line.split()
        if len(parts) != 3:
            continue
        observed = _time(parts[0])
        if not observed or (cutoff is not None and observed >= cutoff):
            continue
        row = _row({"updated_at": parts[0], "category": parts[1], "status": parts[2]}, now)
        if row:
            rows.append(row)
    return rows


def delivery_status(openclaw_dir=None, now=None):
    """Expose outcomes without message bodies, credentials or recipient identifiers."""
    now = (now or datetime.now(CN)).astimezone(CN)
    root = Path(openclaw_dir) if openclaw_dir is not None else Path.home() / ".openclaw"
    bridge = _small_dict(root / "state" / "hengshi-event-bridge.json")
    recent = bridge.get("delivery_history")
    entries = [_row(row, now) for row in recent if isinstance(row, dict)] if isinstance(recent, list) else []
    cutoff = _time(bridge.get("delivery_history_started_at"))
    entries.extend(_legacy_rows(root / "logs" / "hengshi-event-bridge.out.log", now, cutoff))
    close = _small_dict(root / "state" / "hengshi-close-summary.json")
    if close.get("day") == now.date().isoformat():
        entries.append(_row({**close, "category": "close-summary", "attempts": close.get("attempt"),
                             "updated_at": close.get("updated_at") or now.isoformat(),
                             "error": close.get("reason")}, now))
    entries = sorted(filter(None, entries), key=lambda row: row["updated_at"], reverse=True)
    return {"date": now.date().isoformat(), "counts": dict(Counter(row["status"] for row in entries)),
            "total": len(entries), "recent": entries[:20]}
