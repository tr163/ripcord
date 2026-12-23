"""Provider construction that honours config.hedge (extra racing providers)."""

from __future__ import annotations

import copy

from ..providers import get_provider
from .hedge import HedgedProvider
from .pool import PRIORITY_HEDGE, PRIORITY_USER, PooledProvider, RequestPool


def make_provider(cfg, *, get_provider_func=None):
    """Return the configured provider, pooled and optionally wrapped for hedging.

    Every provider shares one RequestPool sized by `cfg.max_inflight`; hedge
    extras run at lower priority than user turns. The pool is attached as
    `ripcord_pool` so background observers share the same limit.
    `get_provider_func` lets a caller pass its own module-level lookup (e.g.
    the server session's monkeypatchable `get_provider`).
    """
    factory_get = get_provider_func or get_provider
    pool = RequestPool(max_inflight=getattr(cfg, "max_inflight", 4))
    primary = PooledProvider(factory_get(cfg.provider, cfg), pool, PRIORITY_USER)
    extras: list[str] = []
    for spec in getattr(cfg, "hedge", []) or []:
        spec = str(spec).strip()
        if spec and spec != cfg.provider and spec not in extras:
            extras.append(spec)
    if extras:
        result = HedgedProvider(
            [primary, *(PooledProvider(factory_get(spec, cfg), pool, PRIORITY_HEDGE) for spec in extras)]
        )
    else:
        result = primary
    result.ripcord_pool = pool
    return result


def make_reflector(cfg, board=None, *, base_provider=None, get_provider_func=None):
    """Build the low-thinking Reflector provider (reasoning_effort='low').

    When the main provider is OpenCode Go, the reflector reuses its
    `x-opencode-session` header so both modes share the cached prompt prefix.
    """
    from .reflector import PostActionReflector

    lookup = get_provider_func or get_provider
    low_cfg = copy.copy(cfg)
    low_cfg.reasoning_effort = "low"
    low = lookup(cfg.provider, low_cfg)
    base = base_provider
    hops = 0
    while base is not None and not hasattr(base, "session_id") and hops < 5:
        base = base.providers[0] if getattr(base, "providers", None) else getattr(base, "provider", None)
        hops += 1
    if base is not None and hasattr(base, "session_id") and hasattr(low, "session_id"):
        low.session_id = base.session_id
    return PostActionReflector(low, board)
