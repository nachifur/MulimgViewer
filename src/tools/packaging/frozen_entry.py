"""Entry point for the PyInstaller desktop package."""
import os
import sys
import multiprocessing
from pathlib import Path

from src.mulimgviewer.__main__ import main
from self_check import main as check


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if sys.stdout is None or sys.stderr is None:
        log_directory = Path(os.environ.get('MULIMGVIEWER_PROFILE_DIR') or Path.home() / '.mulimgviewer')
        log_directory.mkdir(parents=True, exist_ok=True)
        # Keep startup failures inspectable when the GUI executable has no console.
        stream = (log_directory / 'application.log').open('w', encoding='utf-8', buffering=1)
        sys.stdout = sys.stderr = stream
    resources = Path(sys._MEIPASS)
    for variable in ('REQUESTS_CA_BUNDLE', 'SSL_CERT_FILE'):
        os.environ.setdefault(variable, str(resources / 'ssl/cacert.pem'))
    video_tools = resources if os.name == "nt" else resources / "video-tools"
    suffix = ".exe" if os.name == "nt" else ""
    for name in ("ffmpeg", "ffprobe"):
        os.environ.setdefault(name.upper() + "_BINARY", str(video_tools / (name + suffix)))
    if "--self-check" in sys.argv[1:]:
        try:
            check(runtime_root=Path(sys.executable).parents[2] if sys.platform == 'darwin' else Path(sys.executable).parent)
        except Exception:
            import traceback
            traceback.print_exc()
            raise SystemExit(1)
    else:
        if Path(sys.executable).stem.endswith('-Web') and '--web' not in sys.argv:
            sys.argv.insert(1, '--web')
        main()
