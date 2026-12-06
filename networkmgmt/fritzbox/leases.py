"""Static DHCP leases ("always assign this device the same IPv4 address") and device names of an AVM
FRITZ!Box via the web UI. Library counterpart of the Ansible module ``fritzbox_static_leases``.
"""

import ipaddress
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypedDict

from networkmgmt.fritzbox.web import MAC_RE, Device, FritzWeb

Leases = dict[str, str]


class Wanted(TypedDict):
    """A declared device: static lease if ``ip``, name if ``name``."""

    ip: str | None
    name: str | None


@dataclass
class LeaseReconcileResult:
    """Outcome of :func:`reconcile_leases`; ``leases`` is MAC -> IP as read from the box."""

    changed: bool = False
    cleaned: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    changed_leases: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    skipped_names: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    leases: Leases = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    before: str = ""
    after: str = ""


class LeaseReconcileError(Exception):
    """The box did not apply the leases or names; ``result`` holds wanted vs. read back."""

    def __init__(self, message: str, result: LeaseReconcileResult):
        super().__init__(message)
        self.result = result


def _static(devices: dict[str, Device]) -> Leases:
    """Extract the static leases.

    Args:
        devices: Device list from the box.

    Returns:
        MAC -> IP for devices with ``static_dhcp``.
    """
    return {m: d["ip"] for m, d in devices.items() if d["static"]}


def _shown(d: Device | None) -> str:
    """Name of a device for comparison and diff.

    Args:
        d: Device from the box, or None.

    Returns:
        The name, plus the web UI name when that differs.
    """
    if d is None:
        return ""
    return d["name"] if d["name"] == d["friendly"] else "%s (UI %s)" % (d["name"], d["friendly"])


def render_leases(leases: Leases, names: dict[str, str], deleted: list[str]) -> str:
    """Render leases, declared names and deleted devices for the diff.

    Args:
        leases: MAC -> IP.
        names: MAC -> name, only the declared ones.
        deleted: MACs of devices that are gone.

    Returns:
        One line per lease, sorted by IP, then one per name, then one per deleted device.
    """
    lines = [
        "lease %s %s\n" % (m, i)
        for m, i in sorted(
            leases.items(), key=lambda kv: ipaddress.IPv4Address(kv[1]) if kv[1] else ipaddress.IPv4Address(0)
        )
    ]
    lines += ["name %s %s\n" % (m, n) for m, n in sorted(names.items())]
    return "".join(lines + ["device %s deleted\n" % m for m in deleted])


def parse_leases(leases: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Wanted], set[str]]:
    """Validate declared leases: ``{mac, ip, name, state: present|absent}``.

    Returns:
        Present MACs -> wanted lease, and the MACs to delete.

    Raises:
        ValueError: For an invalid entry, a duplicate MAC or an IP declared for more than one MAC.
    """
    want: dict[str, Wanted] = {}
    absent: set[str] = set()
    for lease in leases:
        unknown = set(lease) - {"mac", "ip", "name", "state"}
        if unknown:
            raise ValueError(f"lease {dict(lease)}: unknown keys {sorted(unknown)}")
        mac = str(lease.get("mac", "")).lower()
        if not MAC_RE.match(mac):
            raise ValueError(f"lease {dict(lease)}: invalid MAC")
        if mac in want or mac in absent:
            raise ValueError(f"MAC {mac} declared twice")
        state = lease.get("state", "present")
        if state == "absent":
            absent.add(mac)
            continue
        if state != "present":
            raise ValueError(f"lease {dict(lease)}: state must be present or absent")
        ip: str | None = None
        if lease.get("ip"):
            try:
                ip = str(ipaddress.IPv4Address(lease["ip"]))
            except ValueError as e:
                raise ValueError(f"lease {dict(lease)}: {e}") from e
        name = str(lease["name"]) if lease.get("name") else None
        if ip is None and name is None:
            raise ValueError(f"lease {dict(lease)}: needs ip, name or state=absent")
        want[mac] = Wanted(ip=ip, name=name)
    ips = [w["ip"] for w in want.values() if w["ip"]]
    dup = sorted({ip for ip in ips if ips.count(ip) > 1})
    if dup:
        raise ValueError(f"IPs declared for more than one MAC: {dup}")
    return want, absent


def reconcile_leases(
    web: FritzWeb,
    leases: Sequence[Mapping[str, Any]],
    create_missing: bool = True,
    purge: bool = False,
    purge_mode: str = "disable",
    cleanup_unused: bool = False,
    dry_run: bool = False,
) -> LeaseReconcileResult:
    """Bring static leases and device names to the desired state over a logged-in web session.

    Entries are matched by MAC. Without ``ip`` an entry only names a device the box knows (unknown MACs are
    skipped with a warning); ``state: absent`` deletes the device. ``purge`` drops leases not listed
    (``purge_mode`` ``disable`` keeps the device, ``delete`` removes it); ``cleanup_unused`` first runs
    "remove unused connections" and is skipped in ``dry_run``. Writes are read back for up to five seconds.

    Raises:
        ValueError: For invalid entries, an unknown ``purge_mode``, or unknown MACs with
            ``create_missing=False``.
        LeaseReconcileError: If the read-back differs.
        FritzError, requests.RequestException: On web UI errors.
    """
    if purge_mode not in ("disable", "delete"):
        raise ValueError("purge_mode must be disable or delete")
    want, absent = parse_leases(leases)
    result = LeaseReconcileResult()
    if cleanup_unused:
        if dry_run:
            result.warnings.append("cleanup_unused is skipped in check mode")
        else:
            result.cleaned = web.cleanup()
    devices = web.devices()
    current = _static(devices)
    wanted_ips = {m: w["ip"] for m, w in want.items() if w["ip"]}
    skipped = sorted(m for m in want if m not in devices and m not in wanted_ips)
    if skipped:
        result.warnings.append(f"devices unknown to the box, names not set: {skipped}")
    names = {m: w["name"] for m, w in want.items() if w["name"] and m not in skipped}
    missing = sorted(m for m in want if m not in devices and m in wanted_ips)
    if missing and not create_missing:
        raise ValueError(f"devices unknown to the box (create_missing=false): {missing}")
    target = {
        m: ip for m, ip in current.items() if (not purge or (m in want and m not in wanted_ips)) and m not in absent
    }
    target.update({m: ip for m, ip in wanted_ips.items() if ip})
    added = sorted(m for m in wanted_ips if m in devices and m not in current)
    changed = sorted(m for m in wanted_ips if m in current and current[m] != wanted_ips[m])
    renamed = sorted(m for m in names if m in devices and _shown(devices[m]) != names[m])
    purged = sorted(m for m in current if m not in target and m not in absent)
    before_names = {m: _shown(devices.get(m)) for m in names}
    deleted = sorted(m for m in absent if m in devices)
    removed: list[str] = []
    if purge_mode == "delete":
        deleted = sorted(set(deleted) | set(purged))
    else:
        removed = purged
    result.created, result.added, result.changed_leases = missing, added, changed
    result.renamed, result.skipped_names, result.removed, result.deleted = renamed, skipped, removed, deleted
    result.leases = current
    result.changed = bool(result.cleaned or missing or added or changed or renamed or removed or deleted)
    if not result.changed:
        return result
    result.before = render_leases(current, before_names, [])
    result.after = render_leases(target, {m: n for m, n in names.items() if n}, deleted)
    if dry_run or not (missing or added or changed or renamed or removed or deleted):
        return result
    for m in deleted:
        web.delete(devices[m]["uid"])
    for m in removed:
        web.put(devices[m]["uid"], {"static_dhcp": "0"})
    for m in added + changed:
        web.put(devices[m]["uid"], {"static_dhcp": "1", "ip": str(wanted_ips[m])})
    for m in renamed:
        web.put(devices[m]["uid"], {"name": str(names[m]), "friendly_name": str(names[m])})
    for m in missing:
        web.create(m, str(wanted_ips[m]), str(names.get(m) or m))
    got: dict[str, Device] = {}
    got_names: dict[str, str] = {}
    for _ in range(5):
        got = web.devices()
        got_names = {m: _shown(got.get(m)) for m in names}
        if _static(got) == target and got_names == names and not set(deleted) & set(got):
            break
        time.sleep(1)
    result.leases = _static(got)
    leftover = sorted(set(deleted) & set(got))
    if result.leases != target or got_names != names or leftover:
        result.before = render_leases(target, {m: n for m, n in names.items() if n}, [])
        result.after = render_leases(result.leases, got_names, [])
        raise LeaseReconcileError(
            f"FRITZ!Box did not apply the leases or names (wanted vs. read back; devices not deleted: {leftover})",
            result,
        )
    return result
