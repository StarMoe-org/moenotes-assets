"""Short-lived, loopback-only Playfetch egress. No global proxy, TUN or controller."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


MAX_SUBSCRIPTION = 4 << 20
PLAY_HOST = 'android.clients.google.com'
PLAY_DOMAINS = ('google.com', 'googleapis.com', 'googleusercontent.com', 'gvt1.com', 'gvt2.com', 'gstatic.com', 'ggpht.com')


class NetworkError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def subscription(url):
    # The URL is itself a secret. Never pass it to a child process, a log, or a redirect.
    try:
        address = urlsplit(url)
        if (address.scheme != 'https' or not address.hostname or address.username is not None
                or address.password is not None or address.fragment or address.port not in (None, 443)
                or any(c.isspace() or ord(c) < 32 for c in url)):
            raise ValueError()
        request = Request(url, headers={'User-Agent': 'mihomo/1.19.35', 'Accept-Encoding': 'identity'})
        with build_opener(_NoRedirect(), ProxyHandler({})).open(request, timeout=25) as response:
            data = response.read(MAX_SUBSCRIPTION + 1)
        if not 0 < len(data) <= MAX_SUBSCRIPTION:
            raise ValueError()
        return data
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        raise NetworkError('Mihomo subscription unavailable or invalid') from None


def configuration(port):
    # Only the node provider is data from the subscription. Do not run its listeners, DNS or rules.
    provider = {
        'type': 'file',
        'path': './nodes.yaml',
        'exclude-type': 'direct|reject|pass|dns',
        'exclude-filter': '剩余|到期|重置|流量|官网|订阅|套餐|群组|通知|公告|地址',
        'override': {'skip-cert-verify': False},
        'health-check': {
            'enable': True,
            'url': 'https://www.gstatic.com/generate_204',
            'interval': 300,
            'timeout': 5000,
        },
    }
    egress = {
        'name': 'egress',
        'type': 'url-test',
        'use': ['sub'],
        'url': 'https://www.gstatic.com/generate_204',
        'interval': 300,
        'timeout': 5000,
        'tolerance': 50,
        'lazy': False,
    }
    return {'port': port, 'allow-lan': False, 'bind-address': '127.0.0.1', 'mode': 'rule',
            'log-level': 'silent', 'ipv6': False, 'geo-auto-update': False,
            'proxy-providers': {'sub': provider},
            'proxy-groups': [egress],
            'rules': [f'DOMAIN-SUFFIX,{domain},egress' for domain in PLAY_DOMAINS] + ['MATCH,REJECT']}


def private_file(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), 'wb') as stream:
        stream.write(data)


def child_env(root):
    # The parent may hold CNB imports for multiple programs. Pass only paths to each child.
    keep = ('PATH', 'SystemRoot', 'WINDIR', 'DOTNET_ROOT', 'LD_LIBRARY_PATH')
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(HOME=str(root), XDG_CONFIG_HOME=str(root / 'config'), XDG_CACHE_HOME=str(root / 'cache'),
               TMPDIR=str(root), TMP=str(root), TEMP=str(root))
    return env


def wait_for_play(process, port, stderr_path=None):
    deadline = time.monotonic() + 10
    while True:
        if process.poll() is not None or time.monotonic() >= deadline:
            detail = ''
            if stderr_path is not None:
                try:
                    raw = Path(stderr_path).read_text(encoding='utf-8', errors='replace').strip()
                    if raw:
                        detail = ': ' + ' | '.join(line.strip() for line in raw.splitlines()[-6:] if line.strip())[:400]
                except OSError:
                    pass
            raise NetworkError(f'Mihomo failed to start (rc={process.poll()}){detail}')
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.3):
                break
        except OSError:
            time.sleep(0.1)
    # HTTPSConnection verifies the Google certificate after CONNECT. The root normally returns 404.
    # Retry briefly while url-test finishes probing and electing the fastest healthy egress node.
    last_error = None
    probe_deadline = time.monotonic() + 25
    while True:
        conn = http.client.HTTPSConnection('127.0.0.1', port, timeout=15)
        try:
            conn.set_tunnel(PLAY_HOST, 443)
            conn.request('HEAD', '/')
            status = conn.getresponse().status
            if status not in (200, 204, 404, 405):
                raise NetworkError(f'Unexpected Google Play HTTPS status: {status}')
            print(f'[apk-data] stage=play.tls status=verified http={status}', flush=True)
            return
        except (OSError, http.client.HTTPException) as error:
            last_error = error
            if process.poll() is not None or time.monotonic() >= probe_deadline:
                raise NetworkError(f'Google Play HTTPS connection via Mihomo failed ({type(error).__name__}: {error})') from None
            time.sleep(1.0)
        finally:
            conn.close()


@contextmanager
def play_proxy(executable='mihomo'):
    url = os.environ.get('subscribe_url')
    tool = shutil.which(executable)
    if not url or not tool:
        raise NetworkError('Mihomo and a trusted subscribe_url are required')
    with tempfile.TemporaryDirectory(prefix='play-egress-') as tmp:
        root = Path(tmp).absolute()
        private_file(root / 'nodes.yaml', subscription(url))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        private_file(root / 'config.yaml', json.dumps(configuration(port)).encode())
        stderr_path = root / 'mihomo.stderr.log'
        with open(stderr_path, 'wb') as stderr_file:
            proc = subprocess.Popen([str(Path(tool).absolute()), '-d', str(root)], cwd=root, env=child_env(root),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_file)
        try:
            wait_for_play(proc, port, stderr_path=stderr_path)
            yield f'http://127.0.0.1:{port}'
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
