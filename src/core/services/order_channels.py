"""Operator-controlled visibility of additional seller order channels."""

import json
import os
import re

from ..repositories.connector_jobs import MARKETPLACE_CHANNELS
from .seller_memberships import seller_error


BUILTIN_ORDER_CHANNELS = ("web", "agent", *MARKETPLACE_CHANNELS)
_CHANNEL_ID = re.compile(r"[a-z][a-z0-9-]{0,31}")


def _unique_mapping(pairs):
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("Duplicate shop in the order channel profile")
    return mapping


def additional_order_read_channels(tenant_id: str) -> list[str]:
    # Read the operator profile afresh. A missing or invalid grant never falls back
    # to the manifest, a preceding profile, or the channels found on orders.
    try:
        profile = json.loads(os.getenv("SELLER_ORDER_READ_CHANNELS", "") or "{}", object_pairs_hook=_unique_mapping)
    except (ValueError, RecursionError):
        return []
    if not isinstance(profile, dict):
        return []
    channels = profile.get(tenant_id, [])
    if not isinstance(channels, list) or not all(
        isinstance(channel, str) and _CHANNEL_ID.fullmatch(channel) and channel not in BUILTIN_ORDER_CHANNELS
        for channel in channels
    ):
        return []
    return sorted(set(channels))


def allowed_order_read_channels(tenant_id: str, selected: str | None = None) -> list[str]:
    channels = [*BUILTIN_ORDER_CHANNELS, *additional_order_read_channels(tenant_id)]
    if selected is not None and selected not in channels:
        raise seller_error(403, "seller_order_channel_forbidden")
    return channels
