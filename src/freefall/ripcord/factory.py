"""Provider construction that honours config.hedge (extra racing providers)."""

from __future__ import annotations

from ..providers import get_provider
from .hedge import HedgedProvider
from .pool import PRIORITY_HEDGE, PRIORITY_USER, PooledProvider, RequestPool


def make_provider(cfg):
    """Return the configured provider, pooled and optionally wrapped for hedging.

    Every provider shares one RequestPool sized by `cfg.max_inflight`; hedge
    extras run at lower priority than user turns. The pool is attached as
    `ripcord_pool` so background observers share the same limit.
    """
    pool = RequestPool(max_inflight=getattr(cfg, "max_inflight", 4))
    primary = PooledProvider(get_provider(cfg.provider, cfg), pool, PRIORITY_USER)
    extras: list[str] = []
    for spec in getattr(cfg, "hedge", []) or []:
        spec = str(spec).strip()
        if spec and spec != cfg.provider and spec not in extras:
            extras.append(spec)
    if extras:
        result = HedgedProvider(
            [primary, *(PooledProvider(get_provider(spec, cfg), pool, PRIORITY_HEDGE) for spec in extras)]
        )
    else:
        result = primary
    result.ripcord_pool = pool
    return result
