"""Submit a reduction alert whose Show action opens its local detail page."""
from hashlib import sha256
import logging
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock


_LOGGER = logging.getLogger(__name__)
_INSTALL_LOCK = Lock()
_ROOT = Path(__file__).resolve().parent
_SOURCE = _ROOT / 'native_opening_reduction.applescript'
_APP_NAME = '衡势减仓提醒.app'
_EXECUTABLE = Path('Contents/MacOS/droplet')


def prepare_reduction_notifier(output=None):
    """Compile the bundled AppleScript helper if this copy is out of date."""
    folder = Path(output) if output is not None else _ROOT / 'output'
    native = folder / 'native'
    app = native / _APP_NAME
    stamp = native / 'opening-reduction-notifier.sha256'
    digest = sha256(_SOURCE.read_bytes()).hexdigest()
    with _INSTALL_LOCK:
        if ((app / _EXECUTABLE).is_file() and stamp.is_file()
                and stamp.read_text() == digest):
            return app
        native.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=native) as temporary:
            compiled = Path(temporary) / _APP_NAME
            subprocess.run(['/usr/bin/osacompile', '-o', str(compiled), str(_SOURCE)],
                           check=True, timeout=12, capture_output=True)
            if not (compiled / _EXECUTABLE).is_file():
                raise OSError('Compiled notification helper has no executable')
            info_path = compiled / 'Contents/Info.plist'
            with info_path.open('rb') as handle:
                info = plistlib.load(handle)
            info.update(CFBundleIdentifier='local.ashare.ab.reduction-notifier', LSUIElement=True,
                        CFBundleDocumentTypes=[{'CFBundleTypeExtensions': ['hengshi-reduction'],
                                                'CFBundleTypeRole': 'Viewer',
                                                'LSHandlerRank': 'Alternate'}])
            with info_path.open('wb') as handle:
                plistlib.dump(info, handle)
            subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(compiled)],
                           check=True, timeout=10, capture_output=True)
            if app.exists():
                shutil.rmtree(app)
            compiled.rename(app)
            stamp.write_text(digest)
    return app


def send_reduction_notice(match, *, sound=False):
    """True if submitted, False if rejected, None if delivery is uncertain."""
    if platform.system() != 'Darwin':
        return False
    try:
        app = prepare_reduction_notifier()
    except (OSError, subprocess.SubprocessError):
        _LOGGER.exception('Could not prepare reduction notice helper')
        return False

    fields = (
        'HENGSHI_OPENING_REDUCTION',
        f"衡势 · {match['label']}",
        f"{match['scope']} · {match['moment']} · 打开查看详情",
        match['action'], match['evidence'], 'sound' if sound else 'silent',
    )
    with TemporaryDirectory(prefix='hengshi-reduction-') as temporary:
        packet = Path(temporary) / 'notification.hengshi-reduction'
        packet.write_text('\n'.join(' '.join(field.splitlines()) for field in fields), encoding='utf-8')
        try:
            subprocess.run(['/usr/bin/open', '-gnjW', '-a', str(app), str(packet)],
                           check=True, timeout=12, capture_output=True)
        except OSError:
            _LOGGER.exception('Could not launch reduction notice helper')
            return False
        except subprocess.SubprocessError as exc:
            _LOGGER.warning('Reduction notice helper did not confirm exit: %s', type(exc).__name__)
        if packet.read_text(encoding='utf-8') == 'submitted':
            return True
        _LOGGER.warning('Reduction notice helper did not confirm notification submission')
        return None
