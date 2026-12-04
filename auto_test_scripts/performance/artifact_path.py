"""Keep generated benchmark artifacts outside Git workspaces."""

from argparse import ArgumentTypeError
from pathlib import Path


CHECKOUT = Path(__file__).resolve().parents[2]


def external_output(value):
    path = Path(value).expanduser().resolve()
    if path.is_relative_to(CHECKOUT) or any((parent / '.git').exists() for parent in (path, *path.parents)):
        raise ArgumentTypeError(f'Choose an output path outside the repository: {path}')
    return path
