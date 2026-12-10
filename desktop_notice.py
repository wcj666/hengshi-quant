"""Build and launch the Mac app that owns Hengshi desktop notifications."""
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import platform
import plistlib
import re
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep, time
from uuid import uuid4


_LOGGER = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parent
_SOURCE = _ROOT / 'native_desktop_notice.swift'
_APP_NAME = '衡势通知.app'
_BUNDLE_ID = 'local.ashare.ab.desktop-notifier'
_EXECUTABLE = 'HengshiDesktopNotifier'
_PACKET_SUFFIX = '.hengshi-notice'
_PACKET_RETENTION_SECONDS = 30 * 24 * 60 * 60
_SUBMISSION_TIMEOUT = 8
_PACKET_NAME = re.compile(r'[a-f0-9]{32}\.hengshi-notice(?:\.receipt)?')


def _atomic_write(path, content):
    with NamedTemporaryFile(dir=path.parent, prefix='.notice-', delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def _bundle_info():
    return {
        'CFBundleDevelopmentRegion': 'zh_CN',
        'CFBundleDisplayName': '衡势通知',
        'CFBundleExecutable': _EXECUTABLE,
        'CFBundleIdentifier': _BUNDLE_ID,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': '衡势通知',
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': '1.0',
        'CFBundleVersion': '1',
        'CFBundleDocumentTypes': [{
            'CFBundleTypeExtensions': [_PACKET_SUFFIX.removeprefix('.')],
            'CFBundleTypeName': '衡势通知记录',
            'CFBundleTypeRole': 'Viewer',
            'LSHandlerRank': 'Alternate',
        }],
        'LSUIElement': True,
    }


def prepare_desktop_notifier(output=None):
    """Build a signed app bundle once per source version, across all workers."""
    folder = Path(output) if output is not None else _ROOT / 'output'
    native = folder / 'native'
    native.mkdir(parents=True, exist_ok=True)
    app = native / _APP_NAME
    stamp = native / 'desktop-notifier.sha256'
    info = plistlib.dumps(_bundle_info())
    digest = sha256(_SOURCE.read_bytes() + info).hexdigest()
    with (native / 'desktop-notifier.lock').open('a+b') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if ((app / 'Contents' / 'MacOS' / _EXECUTABLE).is_file()
                and stamp.is_file() and stamp.read_text(encoding='ascii') == digest):
            return app
        with TemporaryDirectory(dir=native) as temporary:
            staging = Path(temporary)
            bundle = staging / _APP_NAME
            executable = bundle / 'Contents' / 'MacOS' / _EXECUTABLE
            executable.parent.mkdir(parents=True)
            (bundle / 'Contents' / 'Info.plist').write_bytes(info)
            subprocess.run(['/usr/bin/swiftc', str(_SOURCE), '-o', str(executable)],
                           check=True, timeout=90, capture_output=True)
            subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(bundle)],
                           check=True, timeout=10, capture_output=True)
            previous = staging / 'previous.app'
            if app.exists():
                app.rename(previous)
            try:
                bundle.rename(app)
            except OSError:
                if previous.exists():
                    previous.rename(app)
                raise
            _atomic_write(stamp, digest.encode('ascii'))
    return app


def _remove_packet(packet):
    receipt = packet.with_name(packet.name + '.receipt')
    for path in (packet, receipt):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            _LOGGER.debug('Could not remove a desktop notice staging file')


def _create_packet(app, title, subtitle, body, sound, url):
    directory = app.parent / 'desktop-notices'
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    cutoff = time() - _PACKET_RETENTION_SECONDS
    for path in directory.iterdir():
        if _PACKET_NAME.fullmatch(path.name):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                _LOGGER.debug('Could not clean up an old desktop notice')
    identity = uuid4().hex
    packet = directory / (identity + _PACKET_SUFFIX)
    payload = dict(id=identity, title=title, subtitle=subtitle, body=body, sound=bool(sound),
                   submitted_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
    if url:
        payload['url'] = url
    _atomic_write(packet, json.dumps(payload, ensure_ascii=False).encode('utf-8'))
    return packet


def submit_desktop_notification(title, subtitle, body, *, sound=False, url=None, output=None):
    """Return True after submission, False for a rejection, None when uncertain."""
    if platform.system() != 'Darwin':
        return False
    try:
        app = prepare_desktop_notifier(output)
        packet = _create_packet(app, title, subtitle, body, sound, url)
    except (OSError, subprocess.SubprocessError) as exc:
        _LOGGER.warning('Could not prepare the desktop notifier (%s)', type(exc).__name__)
        return False
    deadline = monotonic() + _SUBMISSION_TIMEOUT
    try:
        subprocess.run(['/usr/bin/open', '-g', '-a', str(app), str(packet)],
                       check=True, timeout=_SUBMISSION_TIMEOUT, capture_output=True)
    except subprocess.TimeoutExpired:
        _LOGGER.warning('Desktop notification launch timed out')
        return None
    except (OSError, subprocess.CalledProcessError) as exc:
        _LOGGER.warning('Could not launch the desktop notifier (%s)', type(exc).__name__)
        _remove_packet(packet)
        return False

    receipt = packet.with_name(packet.name + '.receipt')
    while monotonic() < deadline:
        try:
            result = receipt.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            sleep(0.1)
            continue
        except (OSError, UnicodeError):
            break
        if result == 'submitted':
            try:
                receipt.unlink(missing_ok=True)
            except OSError:
                _LOGGER.debug('Could not remove a desktop notification receipt')
            return True
        if result == 'rejected':
            _remove_packet(packet)
            return False
        break
    _LOGGER.warning('Desktop notification submission was not confirmed')
    return None
