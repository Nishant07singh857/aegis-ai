# backend/app/env_utils.py
"""Shared env-var parsing (Phase 44 Batch C).

One definition for the "positive float or None" knob pattern that was
copied per-service. Lives at app top level: ``app.core``/``app.utils``
package __init__ modules drag heavy imports, this module must stay
importable anywhere with zero side effects.

Semantics (preserved exactly from the copies): unset/blank/invalid/
non-positive -> None. Callers decide their own fallback; nothing here
invents a default.
"""

from __future__ import annotations

import math
import os
from typing import Optional


def env_positive_float(name: str) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 and math.isfinite(value) else None


__all__ = ["env_positive_float"]
