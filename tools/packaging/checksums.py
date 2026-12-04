"""Generate checksums after every release asset has been assembled."""
import hashlib
from pathlib import Path
import sys


def write_checksums(directory):
    directory = Path(directory)
    rows = []
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.name == 'SHA256SUMS.txt':
            continue
        digest = hashlib.sha256()
        with path.open('rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        rows.append(f'{digest.hexdigest()}  {path.name}\n')
    if not rows:
        raise ValueError('No release assets to checksum')
    (directory / 'SHA256SUMS.txt').write_text(''.join(rows), encoding='utf-8')


if __name__ == '__main__':
    write_checksums(sys.argv[1])
