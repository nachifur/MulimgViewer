"""Version of the desktop application, Python distribution and manual."""

import re

__version__ = "4.0.0b1"


def version_key(value):
    """Order our canonical release numbers: a < b < rc < final (PEP 440)."""
    match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:(a|b|rc)(0|[1-9]\d*))?", value)
    if match is None:
        raise ValueError(f"Invalid release version: {value!r}; use 4.0.0 or 4.0.0b1")
    major, minor, patch, stage, number = match.groups()
    return (int(major), int(minor), int(patch), {"a": 0, "b": 1, "rc": 2, None: 3}[stage], int(number or 0))


def is_prerelease(value):
    return version_key(value)[3] < 3
