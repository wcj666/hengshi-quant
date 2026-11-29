"""Identify the runtime code and verify a running local release."""
from hashlib import sha256
import json
from pathlib import Path
from urllib.request import urlopen


def runtime_files(folder):
    folder = Path(folder)
    root_suffixes = {'.py', '.swift', '.applescript'}
    for path in sorted(folder.iterdir()):
        if (path.is_file() and not path.is_symlink()
                and (path.name in ('VERSION.txt', 'requirements.txt')
                     or path.suffix in root_suffixes and not path.name.startswith('test_'))):
            yield path
    for directory in ('static', 'templates'):
        for path in sorted((folder / directory).rglob('*')):
            if path.is_file() and not path.is_symlink() and not path.name.startswith('.'):
                yield path


def release_info(folder):
    folder = Path(folder)
    source = sha256()
    for path in runtime_files(folder):
        source.update(path.relative_to(folder).as_posix().encode() + b'\0')
        source.update(sha256(path.read_bytes()).digest())
    version = (folder / 'VERSION.txt').read_text(encoding='utf-8').strip()
    return {'version': version, 'build': source.hexdigest()[:16]}


def check_running_release(base_url, expected):
    """Check the running process and the supported read-only entry points."""
    checks = {
        '/api/version': ('build', 'version'),
        '/': ('data-build="' + expected['build'] + '"',),
        '/api/state': ('account_revision', 'config'),
        '/api/intraday': ('account_revision', 'status'),
        '/api/v1-screen': (),
        '/trade-reconcile': ('id="broker-sync"',),
        '/close-review': (),
    }
    for path, required in checks.items():
        try:
            with urlopen(base_url.rstrip('/') + path, timeout=10) as response:
                raw = response.read()
                if response.status != 200 or not raw:
                    raise ValueError('空响应或状态异常')
            if path.startswith('/api/'):
                data = json.loads(raw)
                if not isinstance(data, dict) or any(key not in data for key in required):
                    raise ValueError('响应缺少必要字段')
                if path == '/api/version' and any(data[key] != expected[key] for key in required):
                    raise ValueError('运行构建与已安装代码不同')
            elif any(marker.encode() not in raw for marker in required):
                raise ValueError('页面缺少新版标记')
        except (ValueError, OSError) as exc:
            raise RuntimeError(f'新版验收失败 {path}：{exc}') from exc
    return tuple(checks)
