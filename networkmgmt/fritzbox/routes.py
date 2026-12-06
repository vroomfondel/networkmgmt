"""Static IPv4 routes of an AVM FRITZ!Box via TR-064 ``Layer3Forwarding:1``.

Library counterpart of the Ansible module ``fritzbox_routes``. FRITZ!OS stores every IPv4 route as
``NewType=Host`` on ``LanHostConfigManagement1``, creates entries disabled and keeps disabled duplicates.
"""

import ipaddress
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SERVICE = "Layer3Forwarding1"
ANY = "0.0.0.0"

RouteTable = dict[str, dict[str, Any]]


@dataclass
class RouteReconcileResult:
    """Outcome of :func:`reconcile_routes`; ``routes`` is the table read from the box."""

    changed: bool = False
    routes_added: list[str] = field(default_factory=list)
    routes_deleted: list[str] = field(default_factory=list)
    routes_enabled: list[str] = field(default_factory=list)
    routes: RouteTable = field(default_factory=dict)
    before: str = ""
    after: str = ""


class RouteReconcileError(Exception):
    """The box did not apply the routes; ``result`` holds wanted (``before``) vs. read back (``after``)."""

    def __init__(self, message: str, result: RouteReconcileResult):
        super().__init__(message)
        self.result = result


def read_routes(fc: Any) -> RouteTable:
    """Read the forwarding table as ``{dest/len: {gateway, enabled}}``; an enabled duplicate wins."""
    routes: RouteTable = {}
    for idx in range(int(fc.call_action(SERVICE, "GetForwardNumberOfEntries")["NewForwardNumberOfEntries"])):
        e = fc.call_action(SERVICE, "GetGenericForwardingEntry", NewForwardingIndex=idx)
        net = ipaddress.IPv4Network("%s/%s" % (e["NewDestIPAddress"], e["NewDestSubnetMask"]))
        row = {"gateway": e["NewGatewayIPAddress"], "enabled": bool(int(e["NewEnable"]))}
        if row["enabled"] or str(net) not in routes:
            routes[str(net)] = row
    return routes


def render_routes(routes: Mapping[str, Mapping[str, Any]]) -> str:
    """One line per route, sorted by destination."""
    return "".join(
        "route %-18s via %-15s%s\n" % (d, r["gateway"], "" if r["enabled"] else " (disabled)")
        for d, r in sorted(routes.items())
    )


def _key(dest: str) -> dict[str, str]:
    net = ipaddress.IPv4Network(dest)
    return {
        "NewDestIPAddress": str(net.network_address),
        "NewDestSubnetMask": str(net.netmask),
        "NewSourceIPAddress": ANY,
        "NewSourceSubnetMask": ANY,
    }


def reconcile_routes(
    fc: Any, routes: Sequence[Mapping[str, Any]], purge: bool = False, dry_run: bool = False
) -> RouteReconcileResult:
    """Bring the static routes to the desired state and read them back.

    Args:
        fc: A ``FritzConnection``.
        routes: ``{dest: a.b.c.d/len, gateway: a.b.c.d}`` entries.
        purge: Delete routes not listed.
        dry_run: Compute the result without writing.

    Raises:
        ValueError: For invalid route entries.
        RouteReconcileError: If the read-back differs.
        fritzconnection.core.exceptions.FritzConnectionException: On TR-064 errors.
    """
    want: RouteTable = {}
    for r in routes:
        unknown = set(r) - {"dest", "gateway"}
        if unknown:
            raise ValueError(f"route {dict(r)}: unknown keys {sorted(unknown)}")
        try:
            want[str(ipaddress.IPv4Network(r["dest"]))] = {
                "gateway": str(ipaddress.IPv4Address(r["gateway"])),
                "enabled": True,
            }
        except (KeyError, ValueError) as e:
            raise ValueError(f"route {dict(r)}: {e}") from e

    current = read_routes(fc)
    target = dict(current) if not purge else {}
    target.update(want)
    enable = sorted(
        d for d in want if d in current and not current[d]["enabled"] and current[d]["gateway"] == target[d]["gateway"]
    )
    delete = sorted(d for d in current if current[d] != target.get(d) and d not in enable)
    add = sorted(d for d in target if current.get(d) != target[d] and d not in enable)
    result = RouteReconcileResult(
        changed=bool(delete or add or enable),
        routes_added=add,
        routes_deleted=delete,
        routes_enabled=enable,
        routes=current,
    )
    if not result.changed:
        return result
    result.before, result.after = render_routes(current), render_routes(target)
    if dry_run:
        return result
    for d in delete:
        fc.call_action(SERVICE, "DeleteForwardingEntry", **_key(d))
    for d in add:
        fc.call_action(
            SERVICE,
            "AddForwardingEntry",
            NewType="Host",
            NewGatewayIPAddress=target[d]["gateway"],
            NewInterface="LanHostConfigManagement1",
            NewForwardingMetric=0,
            **_key(d),
        )
    # the box creates every entry disabled
    for d in add + enable:
        fc.call_action(SERVICE, "SetForwardingEntryEnable", NewEnable=1, **_key(d))
    got = read_routes(fc)
    result.routes = got
    if {d: got.get(d) for d in target} != target:
        result.before, result.after = render_routes(target), render_routes(got)
        raise RouteReconcileError("FRITZ!Box did not apply the routes (wanted vs. read back in the result)", result)
    return result
