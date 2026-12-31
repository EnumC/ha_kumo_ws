"""Shared helpers for cloud tests."""

import base64
import json
from typing import Any


def make_jwt(**claims: Any) -> str:
    """Unsigned JWT with the given payload claims."""

    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part(claims)}.c2ln"
