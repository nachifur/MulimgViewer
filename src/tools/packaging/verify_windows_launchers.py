"""Local Windows acceptance test of the normal packaged entry points."""
import argparse
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import zipfile
from urllib.request import Request, build_opener, ProxyHandler

from PIL import Image
import psutil

user32 = ctypes.windll.user32
callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.IsWindowVisible.argtypes = [wintypes.HWND]


def windows(pids):
    found = []
    @callback_type
    def collect(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True
    user32.EnumWindows(collect, 0)
    return found


def verify(archive_path):
    with tempfile.TemporaryDirectory(prefix='miv-normal-launch-') as temp:
        root = Path(temp)
        with zipfile.ZipFile(archive_path) as archive:
            archive.extractall(root)
        app = root / 'MulimgViewer'
        sample = root / 'test image.png'
        Image.new('RGB', (64, 48), (200, 20, 30)).save(sample)
        base_env = dict(os.environ)
        for key in ('CONDA_PREFIX', 'PYTHONHOME', 'PYTHONPATH', 'FFMPEG_BINARY', 'FFPROBE_BINARY'):
            base_env.pop(key, None)
        base_env['PATH'] = str(Path(os.environ['SystemRoot']) / 'System32')
        opener = build_opener(ProxyHandler({}))
        for name in ('MulimgViewer.exe', 'MulimgViewer-Web.exe'):
            profile = root / (name + '-profile')
            env = {**base_env, 'MULIMGVIEWER_PROFILE_DIR': str(profile)}
            process = subprocess.Popen([str(app / name), str(sample)], cwd=root, env=env)
            owned = []
            try:
                deadline = time.monotonic() + 80
                ready = False
                while time.monotonic() < deadline:
                    assert process.poll() is None, f'{name} exited early'
                    owned = psutil.Process(process.pid).children(recursive=True)
                    handles = windows({process.pid, *(p.pid for p in owned)})
                    log = profile / 'application.log'
                    text = log.read_text(encoding='utf-8', errors='replace') if log.exists() else ''
                    assert 'Traceback (most recent call last)' not in text, text
                    if name.endswith('-Web.exe'):
                        match = re.search(r'MulimgViewer Web: (http://127\.0\.0\.1:\d+)/', text)
                        if match:
                            base = match[1]
                            with opener.open(Request(base + '/state', headers={'X-Viewer': '1'}), timeout=10) as response:
                                state = json.load(response)
                            revision = state.get('revision')
                            if handles and revision and not state.get('startup_pending') and not state.get('waiting'):
                                with opener.open(Request(base + '/frame/' + str(revision), headers={'X-Viewer': '1'}), timeout=10) as response:
                                    rendered = Image.open(io.BytesIO(response.read()))
                                    rendered.load()
                                    assert min(rendered.size) > 0
                                ready = True
                    else:
                        ready = bool(handles) and time.monotonic() > deadline - 75
                    if ready:
                        break
                    time.sleep(.25)
                assert ready, f'{name} did not present its window and image'
                for handle in handles:
                    user32.PostMessageW(handle, 0x0010, 0, 0)
                assert process.wait(timeout=30) == 0, f'{name} exit failed'
                assert not any(p.is_running() for p in owned), 'Child process remained after closing the window'
                print('PASS: normal launch, image input, clean environment, window close:', name, flush=True)
            finally:
                for child in reversed(owned):
                    try:
                        child.terminate()
                    except psutil.NoSuchProcess:
                        pass
                psutil.wait_procs(owned, timeout=5)
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    verify(parser.parse_args().archive)
