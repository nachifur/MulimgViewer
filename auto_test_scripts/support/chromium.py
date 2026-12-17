"""Minimal local Chromium driver for viewer UI tests without a Python WebSocket dependency."""
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener
import base64
import json
import os
import socket
import subprocess
import time


def eventually(condition, description, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(.03)
    raise AssertionError(description)


class Browser:
    def __init__(self, address):
        url = urlsplit(address)
        self.socket = socket.create_connection((url.hostname, url.port), timeout=15)
        self.stream = self.socket.makefile('rb')
        self.sequence = 0
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        self.socket.sendall((
            f'GET {url.path} HTTP/1.1\r\nHost: {url.netloc}\r\nUpgrade: websocket\r\n'
            f'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n'
        ).encode('ascii'))
        status = self.stream.readline()
        if b' 101 ' not in status:
            self.close()
            raise RuntimeError(f'Chromium rejected DevTools connection: {status!r}')
        for header in self.stream:
            if header == b'\r\n':
                break
        else:
            self.close()
            raise EOFError('Chromium closed the DevTools connection during the handshake')

    def close(self):
        self.stream.close()
        self.socket.close()

    def _send(self, payload, opcode=1):
        length = len(payload)
        if length < 126:
            header = bytes([length | 0x80])
        else:
            width = 2 if length < 65536 else 8
            header = bytes([0xfe if width == 2 else 0xff]) + length.to_bytes(width, 'big')
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self.socket.sendall(bytes([0x80 | opcode]) + header + mask + masked)

    def _messages(self):
        fragments = bytearray()
        while True:
            header = self.stream.read(2)
            if len(header) != 2 or header[0] & 15 == 8:
                raise EOFError('Chromium DevTools connection closed')
            opcode, length = header[0] & 15, header[1] & 127
            if length >= 126:
                length = int.from_bytes(self.stream.read(2 if length == 126 else 8), 'big')
            payload = self.stream.read(length)
            if opcode == 9:
                self._send(payload, opcode=10)
            elif opcode in (0, 1):
                fragments.extend(payload)
                if header[0] & 0x80:
                    yield json.loads(fragments)
                    fragments.clear()

    def call(self, method, params):
        self.sequence += 1
        self._send(json.dumps({
            'id': self.sequence, 'method': method, 'params': params,
        }).encode())
        for reply in self._messages():
            if reply.get('id') == self.sequence:
                if 'error' in reply or 'exceptionDetails' in reply.get('result', {}):
                    raise AssertionError(reply)
                return reply['result']

    def evaluate(self, expression):
        result = self.call('Runtime.evaluate', {
            'expression': expression, 'awaitPromise': True, 'returnByValue': True,
        })
        return result['result'].get('value')

    def press_enter(self):
        # Use real browser key input, including its default action, rather than
        # dispatchEvent(), which cannot activate native form/button behavior.
        key = {'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13}
        self.call('Input.dispatchKeyEvent', {**key, 'type': 'keyDown', 'text': '\r'})
        self.call('Input.dispatchKeyEvent', {**key, 'type': 'keyUp'})


@contextmanager
def open_browser(executable, profile, url):
    profile = Path(profile)
    opener = build_opener(ProxyHandler({}))
    process = subprocess.Popen([
        executable, '--headless=new', '--remote-debugging-port=0',
        '--no-first-run', '--disable-background-networking', f'--user-data-dir={profile}', url,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    browser = None
    try:
        endpoint = profile / 'DevToolsActivePort'
        def find_page():
            if process.poll() is not None:
                raise RuntimeError(f'Chromium exited with status {process.returncode}')
            if not endpoint.is_file():
                return None
            try:
                port = int(endpoint.read_text().splitlines()[0])
                with opener.open(f'http://127.0.0.1:{port}/json/list', timeout=2) as response:
                    return next((page['webSocketDebuggerUrl'] for page in json.load(response)
                                 if page.get('url') == url), None)
            except (OSError, IndexError, ValueError):
                return None

        browser = Browser(eventually(find_page, 'Chromium did not open the viewer'))
        yield browser
    finally:
        if browser is not None:
            # Let Chromium close its network and cache processes before the
            # owner removes the profile. TerminateProcess can leave locked files.
            if process.poll() is None:
                # The page connection may close before the reply arrives.
                with suppress(EOFError, OSError, AssertionError):
                    browser.socket.settimeout(2)
                    browser.call('Browser.close', {})
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=3)
            browser.close()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
