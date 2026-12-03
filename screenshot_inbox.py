"""Watch a local macOS folder for fresh broker screenshots (e.g., Tonghuashun) for 1-click OCR sync.

Never accesses broker credentials or submits orders; only reads user-dropped
PNG/JPG images and archives them after explicit user confirmation.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

from broker_screenshot_ocr import MAX_IMAGE_BYTES, recognize_paths

CN = ZoneInfo('Asia/Shanghai')
DEFAULT_INBOX = Path.home() / 'Desktop' / '衡势持仓截图'
STATE_FILE = 'screenshot_inbox_state.json'
VALID_EXTS = {'.png', '.jpg', '.jpeg'}


def inbox_path(cfg=None, *, inbox_dir=None) -> Path:
    if inbox_dir is not None:
        return Path(inbox_dir).expanduser()
    custom = (cfg or {}).get('screenshot_inbox_dir')
    if isinstance(custom, str) and custom.strip():
        return Path(custom.strip()).expanduser()
    return DEFAULT_INBOX


def ensure_inbox_dir(cfg=None, *, inbox_dir=None) -> Path:
    folder = inbox_path(cfg, inbox_dir=inbox_dir)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _is_valid_image(path: Path) -> bool:
    if not path.is_file() or path.name.startswith('.') or path.suffix.lower() not in VALID_EXTS:
        return False
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > MAX_IMAGE_BYTES:
            return False
        head = path.read_bytes()[:8]
        return head.startswith(b'\xff\xd8\xff') or head.startswith(b'\x89PNG\r\n\x1a\n')
    except OSError:
        return False


def _read_state(output) -> dict:
    try:
        data = json.loads((Path(output) / STATE_FILE).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(output, state: dict):
    path = Path(output) / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def scan_inbox(output, cfg=None, *, inbox_dir=None, now=None, max_age_hours=24):
    """Find the newest 1-2 screenshots dropped in the inbox within max_age_hours."""
    folder = inbox_path(cfg, inbox_dir=inbox_dir)
    clock = (now or datetime.now(CN)).astimezone(CN)
    if not folder.is_dir():
        return {
            'exists': False,
            'folder': str(folder),
            'has_new': False,
            'files': [],
            'fingerprint': None,
            'latest_asof': None,
        }
    cutoff = clock - timedelta(hours=max_age_hours)
    candidates = []
    for entry in folder.iterdir():
        if not _is_valid_image(entry):
            continue
        st = entry.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=CN)
        if mtime < cutoff:
            continue
        candidates.append((st.st_mtime_ns, mtime, st.st_size, entry))
    candidates.sort(key=lambda x: x[0], reverse=True)
    if not candidates:
        return {
            'exists': True,
            'folder': str(folder),
            'has_new': False,
            'files': [],
            'fingerprint': None,
            'latest_asof': None,
        }

    selected = [candidates[0]]
    # Pair a second screenshot only if captured within 5 minutes of the newest one (multi-page holdings)
    if len(candidates) >= 2 and abs((candidates[0][1] - candidates[1][1]).total_seconds()) <= 300:
        selected.append(candidates[1])
    selected.sort(key=lambda x: x[0])

    fp_raw = '|'.join(f'{item[3].name}:{item[2]}:{item[0]}' for item in selected)
    fingerprint = hashlib.sha256(fp_raw.encode('utf-8')).hexdigest()[:20]
    state = _read_state(output)
    handled = set(state.get('handled') or [])
    latest_asof = max(item[1] for item in selected).strftime('%Y-%m-%dT%H:%M:%S')
    return {
        'exists': True,
        'folder': str(folder),
        'has_new': fingerprint not in handled,
        'files': [{'name': item[3].name, 'size': item[2], 'mtime': item[1].isoformat(timespec='seconds')} for item in selected],
        'fingerprint': fingerprint,
        'latest_asof': latest_asof,
    }


def recognize_inbox(output, cfg, *, inbox_dir=None, now=None):
    """Run local Vision OCR on the newest 1-2 screenshots in the inbox folder."""
    info = scan_inbox(output, cfg, inbox_dir=inbox_dir, now=now)
    if not info['files']:
        raise ValueError(f"收件箱（{info['folder']}）近 24 小时内暂无新的 PNG/JPG 持仓截图")
    folder = Path(info['folder'])
    paths = [folder / item['name'] for item in info['files']]
    draft = recognize_paths(paths, cfg, output)
    if not draft.get('asof') and info['latest_asof']:
        draft['asof'] = info['latest_asof']
    draft['inbox_fingerprint'] = info['fingerprint']
    draft['inbox_files'] = [item['name'] for item in info['files']]
    draft['inbox_folder'] = info['folder']
    return draft


def archive_inbox(output, fingerprint, filenames=None, *, cfg=None, inbox_dir=None):
    """Mark inbox screenshots handled and move them into a local `已同步` subfolder."""
    folder = inbox_path(cfg, inbox_dir=inbox_dir)
    moved = []
    if folder.is_dir() and filenames:
        archive_dir = folder / '已同步'
        archive_dir.mkdir(exist_ok=True)
        for name in filenames:
            if not isinstance(name, str) or '/' in name or '\\' in name or name in ('.', '..'):
                continue
            src = folder / name
            if src.is_file():
                dst = archive_dir / name
                if dst.exists():
                    dst = archive_dir / f'{src.stem}_{secrets.token_hex(2)}{src.suffix}'
                try:
                    os.replace(src, dst)
                    moved.append(dst.name)
                except OSError:
                    pass
    if fingerprint:
        state = _read_state(output)
        handled = list(state.get('handled') or [])
        if fingerprint not in handled:
            handled.append(fingerprint)
        state['handled'] = handled[-60:]
        state['updated_at'] = datetime.now(CN).isoformat(timespec='seconds')
        _write_state(output, state)
    return {'archived': moved, 'fingerprint': fingerprint}
