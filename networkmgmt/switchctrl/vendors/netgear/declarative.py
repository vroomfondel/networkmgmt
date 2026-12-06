"""Declarative helpers for Netgear Smart Managed Pro switches: facts and VLAN reconciliation.

These are the library counterparts of the Ansible modules ``netgear_pro_facts`` and ``netgear_pro_vlan``:
read the whole state at once, compute the difference to a desired state, write only what differs and
read it back.
"""

import collections
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from networkmgmt.snmp import SnmpError, SnmpSettleTimeoutError, integer, octets, poll_until, to_switch_error, unsigned
from networkmgmt.snmp.portlist import portlist_patch, ports_to_portlist
from networkmgmt.switchctrl.exceptions import APIError, VLANError
from networkmgmt.switchctrl.vendors.netgear import oids
from networkmgmt.switchctrl.vendors.netgear.backend import NetgearBackend, VlanTable

_STACK_MODES = {oids.STACK_MODE_STACK: "stack", oids.STACK_MODE_ETHERNET: "ethernet"}
_PORT_KEYS = {"pvid", "untagged", "tagged", "description", "patchpanel", "device"}


def read_facts(backend: NetgearBackend) -> dict[str, Any]:
    """Read system, stack, port, VLAN, LLDP and routing state as plain, JSON-ready data.

    Ports are keyed by ifName; ``vlan*`` and ``cpu`` interfaces are left out. ``alias`` is the port
    description (ifAlias) decoded as UTF-8.

    Raises:
        APIError: If an SNMP request fails.
    """
    from networkmgmt.switchctrl.vendors.netgear.routing import NetgearRoutingManager

    s = backend.session
    try:
        ifname = backend.ifnames()
        alias = {int(k): v.decode("utf-8", "replace") for k, v in s.walk_octets(oids.IF_ALIAS).items()}
        speed = {int(k): v for k, v in s.walk_int(oids.IF_HIGH_SPEED).items()}
        admin = {int(k): v for k, v in s.walk_int(oids.IF_ADMIN_STATUS).items()}
        oper = {int(k): v for k, v in s.walk_int(oids.IF_OPER_STATUS).items()}
        pvid = backend.read_pvids()
        lag = {int(k): v for k, v in s.walk_int(oids.LAG_ATTACHED_AGG_ID).items()}
        lldp_name = s.walk(oids.LLDP_REM_SYS_NAME)
        lldp_port = s.walk(oids.LLDP_REM_PORT_DESC)
        classes = s.walk_int(oids.ENT_CLASS)
        ent_name, ent_model, ent_sw = s.walk(oids.ENT_NAME), s.walk(oids.ENT_MODEL), s.walk(oids.ENT_SOFTWARE_REV)
        stack_unit = s.walk_int(oids.STACK_PORT_UNIT)
        stack_tag = s.walk(oids.STACK_PORT_TAG)
        stack_cfg = s.walk_int(oids.STACK_PORT_CONFIGURED_MODE)
        stack_run = s.walk_int(oids.STACK_PORT_RUNNING_MODE)
        stack_link = s.walk_int(oids.STACK_PORT_LINK)
        stack_speed = s.walk_int(oids.STACK_PORT_SPEED)
        stack_err = s.walk_int(oids.STACK_PORT_ERRORS)
        table = backend.read_vlans()
        sysname, sysdescr = s.get(oids.SYS_NAME), s.get(oids.SYS_DESCR)
    except SnmpError as exc:
        raise to_switch_error(exc, APIError) from exc
    routing = NetgearRoutingManager(backend).get_routing()

    membership: dict[int, dict[int, bool]] = collections.defaultdict(dict)
    for vid, v in table.vlans.items():
        for idx in v.egress:
            membership[idx][vid] = idx not in v.untagged
    neighbors: dict[int, list[dict[str, str]]] = collections.defaultdict(list)
    for suffix, name in lldp_name.items():
        _, local_port, _ = suffix.split(".")
        neighbors[int(local_port)].append({"sysname": name, "port": lldp_port.get(suffix, "")})

    ports = {}
    for idx, name in sorted(ifname.items()):
        if name.lower().startswith(("vlan", "cpu")):
            continue
        mem = membership.get(idx, {})
        agg = lag.get(idx, 0)
        ports[name] = {
            "ifindex": idx,
            "alias": alias.get(idx, ""),
            "admin_up": admin.get(idx) == 1,
            "link": oper.get(idx) == oids.OPER_UP,
            "speed_mbps": speed.get(idx, 0),
            "pvid": pvid.get(idx),
            "untagged": sorted(v for v, tagged in mem.items() if not tagged),
            "tagged": sorted(v for v, tagged in mem.items() if tagged),
            "lag": ifname.get(agg) if agg and agg != idx else None,
            "lldp": neighbors.get(idx, []),
        }

    by_unit_port = {}
    for name in ifname.values():
        unit, _, rest = name.partition("/")
        num = rest.lstrip("abcdefghijklmnopqrstuvwxyz")
        if unit.isdigit() and num.isdigit():
            by_unit_port[(unit, num)] = name
    stack_ports = {}
    for key, unit_no in stack_unit.items():
        num = stack_tag.get(key, "").rpartition("/")[2]
        stack_ports[by_unit_port.get((str(unit_no), num), f"{unit_no}/{num}")] = {
            "unit": unit_no,
            "configured_mode": _STACK_MODES.get(stack_cfg.get(key, 0), "unknown"),
            "running_mode": _STACK_MODES.get(stack_run.get(key, 0), "unknown"),
            "link": stack_link.get(key) == 1,
            "speed_gbps": stack_speed.get(key, 0),
            "errors": stack_err.get(key, 0),
        }

    units = [
        {"name": ent_name.get(k, ""), "model": ent_model.get(k, ""), "firmware": ent_sw.get(k, "")}
        for k, cls in classes.items()
        if cls == oids.ENT_CLASS_CHASSIS
    ]
    interfaces = {}
    for vid, iface in routing.interfaces.items():
        d = asdict(iface)
        d.pop("vlan_id")
        interfaces[vid] = d
    return {
        "sysname": sysname,
        "sysdescr": sysdescr,
        "units": units,
        "vlans": {vid: table.vlans[vid].name for vid in sorted(table.vlans)},
        "ports": ports,
        "routing": {
            "enabled": routing.enabled,
            "interfaces": interfaces,
            "routes": [asdict(r) for r in routing.routes],
        },
        "stack_ports": stack_ports,
    }


def port_description(cfg: Mapping[str, Any]) -> str | None:
    """Return the port description a port spec asks for, or None to leave it as is.

    ``description`` is taken as is; otherwise ``patchpanel`` and ``device`` are joined with a space.

    Raises:
        VLANError: If ``description`` is combined with ``patchpanel``/``device`` or exceeds 64 bytes.
    """
    description = cfg.get("description")
    parts = [str(cfg[k]).strip() for k in ("patchpanel", "device") if cfg.get(k) not in (None, "")]
    if parts and description is not None:
        raise VLANError("description and patchpanel/device are mutually exclusive")
    if parts:
        description = " ".join(parts)
    if description is None:
        return None
    description = str(description)
    if len(description.encode("utf-8")) > oids.IF_ALIAS_MAX:
        raise VLANError(f"description longer than {oids.IF_ALIAS_MAX} bytes")
    return description


@dataclass
class VlanReconcileResult:
    """Outcome of :func:`reconcile_vlans`; ``before``/``after`` are text renderings for a diff."""

    changed: bool = False
    created: list[int] = field(default_factory=list)
    deleted: list[int] = field(default_factory=list)
    renamed: list[int] = field(default_factory=list)
    edited: list[int] = field(default_factory=list)
    pvids: dict[str, int] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)
    unmanaged_vlans: list[int] = field(default_factory=list)
    before: str = ""
    after: str = ""


class VlanReconcileError(VLANError):
    """The switch did not reach the desired state; ``result`` holds wanted (``before``) vs. read back (``after``)."""

    def __init__(self, message: str, result: VlanReconcileResult):
        super().__init__(message)
        self.result = result


@dataclass
class _Want:
    vlans: dict[int, dict[str, Any]]
    pvid: dict[int, int]
    alias: dict[int, str]


def _fmt_ports(ifindexes: set[int], names: dict[int, str]) -> str:
    groups: dict[str, list[int | None]] = {}
    for idx in sorted(ifindexes):
        m = re.match(r"^(\d+/[a-z]+)(\d+)$", names.get(idx, ""))
        key, num = (m.group(1), int(m.group(2))) if m else (names.get(idx, str(idx)), None)
        groups.setdefault(key, []).append(num)
    out = []
    for key, nums in groups.items():
        if nums == [None]:
            out.append(key)
            continue
        runs: list[list[int]] = []
        for n in nums:
            assert n is not None
            if runs and runs[-1][1] == n - 1:
                runs[-1][1] = n
            else:
                runs.append([n, n])
        out += [f"{key}{a}" if a == b else f"{key}{a}-{b}" for a, b in runs]
    return ",".join(out) or "-"


def _render(state: _Want, names: dict[int, str], pvid_ports: set[int], alias_ports: set[int]) -> str:
    lines = []
    for vid in sorted(state.vlans):
        v = state.vlans[vid]
        tagged = v["egress"] - v["untagged"]
        lines.append(
            "VLAN %4d %-14s tagged %s  untagged %s"
            % (vid, v["name"], _fmt_ports(tagged, names), _fmt_ports(v["untagged"], names))
        )
    lines.append("PVID " + " ".join(f"{names[i]}:{state.pvid.get(i)}" for i in sorted(pvid_ports)))
    lines += ["ALIAS %s %r" % (names[i], state.alias.get(i, "")) for i in sorted(alias_ports)]
    return "\n".join(lines) + "\n"


def _read_state(backend: NetgearBackend) -> tuple[VlanTable, _Want]:
    table = backend.read_vlans()
    alias = {int(k): v.decode("utf-8", "replace") for k, v in backend.session.walk_octets(oids.IF_ALIAS).items()}
    vlans = {
        vid: {"name": v.name, "egress": set(v.egress), "untagged": set(v.untagged), "static": v.static}
        for vid, v in table.vlans.items()
    }
    return table, _Want(vlans=vlans, pvid=backend.read_pvids(), alias=alias)


def reconcile_vlans(
    backend: NetgearBackend,
    vlans: Mapping[int, str],
    ports: Mapping[str, Mapping[str, Any] | None] | None = None,
    purge_vlans: bool = False,
    dry_run: bool = False,
) -> VlanReconcileResult:
    """Bring VLANs, per-port membership, PVIDs and port descriptions to a desired state.

    A declared port is owned completely (its memberships are exactly ``untagged`` + ``tagged``); undeclared
    ports stay untouched. ``pvid`` and the description are left as they are when omitted. Every write is a
    single-varbind PDU; order is create, widened membership, PVIDs, final membership, delete, descriptions,
    then a polled read-back.

    Args:
        backend: SNMP backend of the switch.
        vlans: VLAN ID to name; every listed VLAN must exist with that name.
        ports: ifName to ``{pvid, untagged: [..], tagged: [..], description}`` or with ``patchpanel`` and
            ``device`` instead of ``description``.
        purge_vlans: Delete VLANs not in ``vlans`` (never VLAN 1).
        dry_run: Compute the result without writing.

    Raises:
        VLANError: For invalid input, ports that are not bridge ports in switchport mode general, or if the
            switch does not apply the change in time.
    """
    try:
        return _reconcile_vlans(backend, vlans, ports or {}, purge_vlans, dry_run)
    except SnmpError as exc:
        raise to_switch_error(exc, VLANError) from exc


def _reconcile_vlans(
    backend: NetgearBackend,
    vlans_in: Mapping[int, str],
    ports_in: Mapping[str, Mapping[str, Any] | None],
    purge: bool,
    dry_run: bool,
) -> VlanReconcileResult:
    s = backend.session
    names = backend.ifnames()
    ifindex = {v: k for k, v in names.items()}
    vlans = {int(k): str(v) for k, v in vlans_in.items()}
    ports: dict[int, dict[str, Any]] = {}
    for name, raw in ports_in.items():
        cfg = dict(raw or {})
        unknown = set(cfg) - _PORT_KEYS
        if unknown:
            raise VLANError(f"port {name}: unknown keys {sorted(unknown)}")
        if name not in ifindex:
            raise VLANError(f"port {name} does not exist on the switch")
        untagged = {int(v) for v in cfg.get("untagged") or []}
        tagged = {int(v) for v in cfg.get("tagged") or []}
        pvid = None if cfg.get("pvid") is None else int(cfg["pvid"])
        for vid in untagged | tagged | ({pvid} if pvid else set()):
            if vid not in vlans:
                raise VLANError(f"port {name} references VLAN {vid}, which is not in vlans")
        if untagged & tagged:
            raise VLANError(f"port {name}: VLANs {sorted(untagged & tagged)} are both tagged and untagged")
        try:
            description = port_description(cfg)
        except VLANError as exc:
            raise VLANError(f"port {name}: {exc}") from None
        ports[ifindex[name]] = {
            "name": name,
            "untagged": untagged,
            "tagged": tagged,
            "pvid": pvid,
            "description": description,
        }

    bridged = backend.bridge_ports()
    not_bridged = [ports[i]["name"] for i in sorted(ports) if i not in bridged]
    if not_bridged:
        raise VLANError(f"not bridge ports (stack links?): {', '.join(not_bridged)}")
    modes = backend.switchport_modes()
    wrong = [
        ports[i]["name"]
        for i in sorted(ports)
        if modes.get(i, oids.SWITCHPORT_MODE_GENERAL) != oids.SWITCHPORT_MODE_GENERAL
    ]
    if wrong:
        raise VLANError(f"ports not in switchport mode general: {', '.join(wrong)}")

    table, current = _read_state(backend)
    want_v = {
        vid: {"name": v["name"], "egress": set(v["egress"]), "untagged": set(v["untagged"]), "static": v["static"]}
        for vid, v in current.vlans.items()
    }
    for vid, name in vlans.items():
        entry = want_v.setdefault(vid, {"name": name, "egress": set(), "untagged": set(), "static": True})
        # names of non-static (factory) VLANs are not readable via SNMP
        if entry["static"]:
            entry["name"] = name
    if purge:
        for vid in [v for v in want_v if v not in vlans and v != 1]:
            del want_v[vid]
    want_pvid = dict(current.pvid)
    want_alias = dict(current.alias)
    for idx, cfg in ports.items():
        for v in want_v.values():
            v["egress"].discard(idx)
            v["untagged"].discard(idx)
        for vid in cfg["tagged"]:
            want_v[vid]["egress"].add(idx)
        for vid in cfg["untagged"]:
            want_v[vid]["egress"].add(idx)
            want_v[vid]["untagged"].add(idx)
        if cfg["pvid"] is not None:
            want_pvid[idx] = cfg["pvid"]
        if cfg["description"] is not None:
            want_alias[idx] = cfg["description"]
    want = _Want(vlans=want_v, pvid=want_pvid, alias=want_alias)

    cur_v = current.vlans
    result = VlanReconcileResult(
        created=sorted(v for v in want_v if v not in cur_v),
        deleted=sorted(v for v in cur_v if v not in want_v),
        renamed=sorted(v for v in want_v if v in cur_v and want_v[v]["name"] != cur_v[v]["name"]),
        edited=sorted(
            v
            for v in want_v
            if (want_v[v]["egress"], want_v[v]["untagged"])
            != (cur_v.get(v, {}).get("egress", set()), cur_v.get(v, {}).get("untagged", set()))
        ),
        unmanaged_vlans=sorted(v for v in cur_v if v not in vlans and v in want_v),
    )
    pvid_changes = {i: want_pvid[i] for i in ports if want_pvid.get(i) != current.pvid.get(i)}
    alias_ports = {i for i in ports if ports[i]["description"] is not None}
    alias_changes = {i: want_alias[i] for i in alias_ports if want_alias[i] != current.alias.get(i, "")}
    result.pvids = {names[i]: p for i, p in sorted(pvid_changes.items())}
    result.descriptions = {names[i]: d for i, d in sorted(alias_changes.items())}
    if not (result.created or result.deleted or result.renamed or result.edited or pvid_changes or alias_changes):
        return result

    pvid_ports = set(ports)
    result.changed = True
    result.before = _render(current, names, pvid_ports, alias_ports)
    result.after = _render(want, names, pvid_ports, alias_ports)
    if dry_run:
        return result

    length = table.length
    raw_untagged = {vid: v.untagged_raw for vid, v in table.vlans.items()}

    def set_members(vid: int, egress: set[int], untagged: set[int]) -> None:
        cur = cur_v.get(vid, {"egress": set(), "untagged": set()})
        moved = {
            i
            for i in egress | untagged | cur["egress"] | cur["untagged"]
            if (i in egress, i in untagged) != (i in cur["egress"], i in cur["untagged"])
        }
        s.set((f"{oids.VLAN_STATIC_EGRESS}.{vid}", octets(ports_to_portlist(egress, length))), single_varbind=True)
        # GS108T keeps the CPU port bit set in every untagged mask and refuses untagged edits once it is cleared
        bits = portlist_patch(raw_untagged.get(vid, b""), length, {i: i in untagged for i in moved})
        s.set((f"{oids.VLAN_STATIC_UNTAGGED}.{vid}", octets(bits)), single_varbind=True)

    for vid in result.created:
        # GS108T answers commitFailed to createAndGo + name in one PDU
        s.set((f"{oids.VLAN_STATIC_ROWSTATUS}.{vid}", integer(oids.ROW_CREATE_AND_GO)), single_varbind=True)
        s.set((f"{oids.VLAN_STATIC_NAME}.{vid}", octets(want_v[vid]["name"])), single_varbind=True)
    if result.created:
        fresh = backend.read_vlans()
        raw_untagged.update({vid: fresh.vlans[vid].untagged_raw for vid in result.created if vid in fresh.vlans})
        length = length or fresh.length
    for vid in result.renamed:
        s.set((f"{oids.VLAN_STATIC_NAME}.{vid}", octets(want_v[vid]["name"])), single_varbind=True)
    for vid in result.edited:
        cur = cur_v.get(vid, {"egress": set(), "untagged": set()})
        egress = cur["egress"] | want_v[vid]["egress"]
        untagged = cur["untagged"] | want_v[vid]["untagged"]
        if (egress, untagged) != (cur["egress"], cur["untagged"]):
            set_members(vid, egress, untagged)
    for idx, pvid in sorted(pvid_changes.items()):
        s.set((f"{oids.PVID}.{idx}", unsigned(pvid)), single_varbind=True)
    for vid in result.edited:
        set_members(vid, want_v[vid]["egress"], want_v[vid]["untagged"])
    for vid in result.deleted:
        s.set((f"{oids.VLAN_STATIC_ROWSTATUS}.{vid}", integer(oids.ROW_DESTROY)), single_varbind=True)
    for idx, desc in sorted(alias_changes.items()):
        s.set((f"{oids.IF_ALIAS}.{idx}", octets(desc.encode("utf-8"))), single_varbind=True)

    want_cmp = {v: (d["name"], d["egress"], d["untagged"]) for v, d in want_v.items()}

    def done(got: _Want) -> bool:
        got_cmp = {v: (d["name"], d["egress"], d["untagged"]) for v, d in got.vlans.items()}
        return (
            got_cmp == want_cmp
            and all(got.pvid.get(i) == want_pvid.get(i) for i in ports)
            and all(got.alias.get(i, "") == want_alias[i] for i in alias_ports)
        )

    try:
        poll_until(
            lambda: _read_state(backend)[1],
            done,
            timeout=backend.settle_timeout,
            interval=backend.settle_interval,
            what="the VLAN table",
        )
    except SnmpSettleTimeoutError as exc:
        got = _read_state(backend)[1]
        result.before = _render(want, names, pvid_ports, alias_ports)
        result.after = _render(got, names, pvid_ports, alias_ports)
        raise VlanReconcileError(f"{exc} (wanted vs. read back in the result)", result) from exc
    return result
