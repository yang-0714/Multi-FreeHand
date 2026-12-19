"""通过本机 CLI 的登录态访问指定 Box 的管理服务。"""
import json
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import quote


def request(config, method, path, body):
    box, app, root = (config.get(key, '') for key in ('box', 'app', 'instanceRoot'))
    name = r'[A-Za-z0-9_][A-Za-z0-9_.-]*'
    if not re.fullmatch(f'{name}(/{name})?', box) or not re.fullmatch(name, app):
        raise ValueError('Configure the target Box and web app in Plugins → ABox.')
    if not root.startswith('/') or '..' in PurePosixPath(root).parts:
        raise ValueError('Configure an absolute instance directory in Plugins → ABox.')
    cli = shutil.which('abox-cli') or str(Path.home() / '.local/bin/abox-cli')
    expected = str(PurePosixPath(root) / 'home')

    def call(verb, suffix, payload=None):
        timeout = 1830 if suffix == '/api/instance/start' else 60
        args = [cli, '--box', box, '--timeout', f'{timeout}s', 'api', verb, f'/_a/{app}{suffix}',
                '--header', 'X-MFH-Home=' + quote(expected)]
        if payload is not None:
            args += ['--header', 'Content-Type=application/json', '--data', '-']
        proc = subprocess.run(args, input=json.dumps(payload) if payload is not None else '',
                              capture_output=True, text=True, timeout=timeout + 5)
        if proc.returncode:
            try:
                detail = json.loads(proc.stdout).get('error')
            except (ValueError, AttributeError):
                detail = None
            raise RuntimeError(detail or proc.stderr.strip()[:400] or 'ABox request failed')
        return json.loads(proc.stdout)

    if call('GET', '/healthz').get('home') != expected:
        raise ValueError('The ABox app serves a different instance directory.')
    return call(method, path, body)
