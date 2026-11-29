"""Which TallyPay this is: the version in pyproject.toml and, on Vercel, the commit."""

import os
import tomllib
from pathlib import Path
from typing import Any

from django.http import HttpRequest


def _version() -> str:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    try:
        return str(tomllib.loads(pyproject.read_text())["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "dev"


VERSION = _version()
COMMIT = os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7]


def version(request: HttpRequest) -> dict[str, Any]:
    return {"version": VERSION, "commit": COMMIT}
