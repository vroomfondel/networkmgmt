"""Facts of Netgear Smart Managed Plus switches: everything netgear-tool can read, as plain data.

Library counterpart of the Ansible module ``netgear_plus_facts``.
"""

import dataclasses
import enum
from typing import Any

from networkmgmt.switchctrl.vendors.netgear_plus.sdk import TAGGED, UNTAGGED, NetgearPlusSession

FACT_GETTERS = (
    ("system", "get_system_info"),
    ("config", "get_switch_config"),
    ("ports", "get_port_settings"),
    ("port_stats", "get_port_stats"),
    ("rate_limits", "get_rate_limits"),
    ("mirror", "get_mirror_config"),
    ("igmp", "get_igmp_config"),
    ("loop_detection", "get_loop_detection"),
    ("broadcast_filter", "get_broadcast_filter"),
    ("qos_mode", "get_qos_mode"),
)


def plain(value: Any) -> Any:
    """Convert SDK dataclasses, enums and containers into JSON-ready data."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return str(value)
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    return value


def read_facts(session: NetgearPlusSession) -> dict[str, Any]:
    """Read every netgear-tool getter plus the 802.1Q VLAN table.

    A getter the model or firmware does not support lands in ``unavailable`` (name to error text)
    instead of failing the whole read.

    Raises:
        SwitchError: If the 802.1Q state or VLAN table cannot be read.
    """
    raw = session._raw
    facts: dict[str, Any] = {}
    unavailable: dict[str, str] = {}
    for key, getter in FACT_GETTERS:
        try:
            facts[key] = plain(getattr(raw, getter)())
        except Exception as exc:  # noqa: BLE001 - per-getter failures are reported, not raised
            unavailable[key] = str(exc)
    vlan: dict[str, Any] = {"dot1q_enabled": session.dot1q_enabled(), "vlans": [], "pvids": {}}
    if vlan["dot1q_enabled"]:
        memberships, pvids = session.read_vlans()
        for vid in sorted(memberships):
            mem = memberships[vid]
            vlan["vlans"].append(
                {
                    "vid": vid,
                    "membership": mem,
                    "untagged_ports": [i + 1 for i, c in enumerate(mem) if c == UNTAGGED],
                    "tagged_ports": [i + 1 for i, c in enumerate(mem) if c == TAGGED],
                }
            )
        vlan["pvids"] = {str(k): v for k, v in pvids.items()}
    facts["vlan"] = vlan
    facts["unavailable"] = unavailable
    return facts


__all__ = ["FACT_GETTERS", "plain", "read_facts"]
