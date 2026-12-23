"""Provider construction that honours config.hedge (extra racing providers)."""

from __future__ import annotations

from ..providers import get_provider
from .hedge import HedgedProvider


def make_provider(cfg):
    """Return the configured provider, wrapped in HedgedProvider when hedge is set."""
    primary = get_provider(cfg.provider, cfg)
    extras: list[str] = []
    for spec in getattr(cfg, "hedge", []) or []:
        spec = str(spec).strip()
        if spec and spec != cfg.provider and spec not in extras:
            extras.append(spec)
    if not extras:
        return primary
    return HedgedProvider([primary, *(get_provider(spec, cfg) for spec in extras)])
