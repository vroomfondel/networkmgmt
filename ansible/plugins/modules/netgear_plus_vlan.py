#!/usr/bin/python

DOCUMENTATION = r"""
module: netgear_plus_vlan
short_description: Reconcile 802.1Q VLAN membership and PVIDs on Netgear Smart Managed Plus switches
description:
  - Same per-port schema as C(qnap_qsw_vlan). A declared port is owned completely, undeclared ports stay untouched.
  - C(untagged) sets the untagged membership and the PVID. Without it the PVID comes from C(pvid) or stays as is.
  - Writes go through the C(netgear_tool) SDK (web scraping).
  - Order is create, widened membership, PVIDs, final membership, delete; the firmware rejects a PVID outside the port's VLANs.
requirements:
  - networkmgmt >= 0.0.6
  - netgear-tool
options:
  host:
    description: Switch IP or hostname.
    required: true
    type: str
  password:
    description: Login password.
    required: true
    type: str
  timeout:
    description: HTTP timeout in seconds.
    type: float
    default: 10.0
  vlans:
    description: VLAN IDs that must exist.
    required: true
    type: list
    elements: int
  ports:
    description: Port number to C({untagged, tagged, pvid}).
    type: dict
    default: {}
  purge_vlans:
    description: Delete VLANs present on the switch but not in C(vlans). VLAN 1 is never deleted.
    type: bool
    default: false
"""

EXAMPLES = r"""
- name: Reconcile VLANs
  netgear_plus_vlan:
    host: "{{ ansible_host }}"
    password: "{{ netgear_password }}"
    vlans: [1, 101]
    ports:
      1: {untagged: 1, tagged: [101]}
      2: {untagged: 101}
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.netgear_plus.managers import NetgearPlusVLANManager, PortVlanSpec
    from networkmgmt.switchctrl.vendors.netgear_plus.sdk import open_session
except ImportError:
    pass


def _specs(module, ports):
    out = {}
    for port, cfg in (ports or {}).items():
        cfg = cfg or {}
        unknown = set(cfg) - {"untagged", "tagged", "pvid"}
        if unknown:
            module.fail_json(msg="port %s: unknown keys %s" % (port, sorted(unknown)))
        out[int(port)] = PortVlanSpec(
            untagged=None if cfg.get("untagged") is None else int(cfg["untagged"]),
            tagged=[int(v) for v in cfg.get("tagged") or []],
            pvid=None if cfg.get("pvid") is None else int(cfg["pvid"]),
        )
    return out


def main():
    module = AnsibleModule(
        argument_spec=dict(
            host=dict(type="str", required=True),
            password=dict(type="str", required=True, no_log=True),
            timeout=dict(type="float", default=10.0),
            vlans=dict(type="list", elements="int", required=True),
            ports=dict(type="dict", default={}),
            purge_vlans=dict(type="bool", default=False),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    vlans = set(p["vlans"])
    specs = _specs(module, p["ports"])
    try:
        session = open_session(p["host"], p["password"], p["timeout"])
    except SwitchError as e:
        module.fail_json(msg="switch operation failed: %s" % e)
    try:
        plan = NetgearPlusVLANManager(session).reconcile(vlans, specs, p["purge_vlans"], dry_run=module.check_mode)
    except SwitchError as e:
        module.fail_json(msg=str(e))
    finally:
        session.logout()
    result = dict(
        changed=plan.changed,
        created=plan.created,
        edited=plan.edited,
        deleted=plan.deleted,
        pvids=plan.pvid_changes,
        unmanaged_vlans=sorted(v for v in plan.current_membership if v not in vlans and v in plan.want_membership),
    )
    if plan.changed:
        result["diff"] = dict(before=plan.render(), after=plan.render(desired=True))
    module.exit_json(**result)


if __name__ == "__main__":
    main()
