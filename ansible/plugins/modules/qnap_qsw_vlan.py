#!/usr/bin/python

DOCUMENTATION = r"""
module: qnap_qsw_vlan
short_description: Reconcile VLAN membership on QNAP QSW switches (QSS firmware, REST API v1)
description:
  - Declarative per-port VLAN membership. A declared port is owned completely, memberships it does not list are removed.
  - Undeclared ports are left untouched in every VLAN.
  - QSS has no PVID setting; the untagged membership is the port's native/access VLAN, so a port gets at most one.
  - One write per changed VLAN, serialised with C(delay); the result is read back and compared.
requirements:
  - networkmgmt >= 0.0.5
options:
  host:
    description: Switch IP or hostname.
    required: true
    type: str
  username:
    description: Login user.
    type: str
    default: admin
  password:
    description: Login password.
    required: true
    type: str
  port:
    description: HTTPS port.
    type: int
    default: 443
  validate_certs:
    description: Verify the TLS certificate.
    type: bool
    default: false
  timeout:
    description: Per-request timeout in seconds.
    type: float
    default: 10.0
  delay:
    description: Pause between write requests in seconds (the backend forks per request).
    type: float
    default: 0.3
  vlans:
    description: VLAN IDs that must exist.
    required: true
    type: list
    elements: int
  ports:
    description:
      - Port name (as the switch reports it, e.g. C("3")) to C({untagged, tagged}).
      - C(untagged) is one VLAN ID or omitted, C(tagged) a list of VLAN IDs.
    type: dict
    default: {}
  purge_vlans:
    description: Delete VLANs present on the switch but not in C(vlans). VLAN 1 is never deleted.
    type: bool
    default: false
  mgmt_vlan:
    description: VLAN carrying the management IP.
    type: int
    default: 1
  protect_ports:
    description: Ports whose membership in C(mgmt_vlan) must not change (the path the controller reaches the switch on).
    type: list
    elements: str
    default: []
  save:
    description: Persist running to startup config after a change (C(PUT /system/save)).
    type: bool
    default: true
"""

EXAMPLES = r"""
- name: Reconcile VLANs
  qnap_qsw_vlan:
    host: "{{ ansible_host }}"
    password: "{{ qnap_password }}"
    vlans: [1, 101, 188]
    ports:
      "3": {untagged: 1, tagged: [101, 188]}
      "12": {untagged: 188, tagged: [101]}
    protect_ports: ["11"]
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.qnap.rest import QNAPRESTTransport
    from networkmgmt.switchctrl.vendors.qnap.vlan_rest import PortMembership, QNAPRESTVLANManager
except ImportError:
    pass


def _normalize_ports(module, ports, vlans):
    out = {}
    for port, cfg in (ports or {}).items():
        cfg = cfg or {}
        unknown = set(cfg) - {"untagged", "tagged"}
        if unknown:
            module.fail_json(msg="port %s: unknown keys %s" % (port, sorted(unknown)))
        untagged = None if cfg.get("untagged") is None else int(cfg["untagged"])
        tagged = [int(v) for v in cfg.get("tagged") or []]
        for vid in tagged + ([untagged] if untagged is not None else []):
            if vid not in vlans:
                module.fail_json(msg="port %s references VLAN %s, which is not in vlans" % (port, vid))
        if untagged in tagged:
            module.fail_json(msg="port %s: VLAN %s is both tagged and untagged" % (port, untagged))
        out[str(port)] = PortMembership(untagged=untagged, tagged=tagged)
    return out


def main():
    module = AnsibleModule(
        argument_spec=dict(
            host=dict(type="str", required=True),
            username=dict(type="str", default="admin"),
            password=dict(type="str", required=True, no_log=True),
            port=dict(type="int", default=443),
            validate_certs=dict(type="bool", default=False),
            timeout=dict(type="float", default=10.0),
            delay=dict(type="float", default=0.3),
            vlans=dict(type="list", elements="int", required=True),
            ports=dict(type="dict", default={}),
            purge_vlans=dict(type="bool", default=False),
            mgmt_vlan=dict(type="int", default=1),
            protect_ports=dict(type="list", elements="str", default=[]),
            save=dict(type="bool", default=True),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    ports = _normalize_ports(module, p["ports"], p["vlans"])
    transport = QNAPRESTTransport(
        p["host"], p["password"], p["username"], p["port"], p["validate_certs"], p["delay"], p["timeout"]
    )
    try:
        transport.connect()
    except SwitchError as e:
        module.fail_json(msg="login to %s failed: %s" % (p["host"], e))
    try:
        res = QNAPRESTVLANManager(transport).apply_port_membership(
            p["vlans"],
            ports,
            purge_vlans=p["purge_vlans"],
            mgmt_vlan=p["mgmt_vlan"],
            protect_ports=[str(x) for x in p["protect_ports"]],
            save=p["save"],
            check_mode=module.check_mode,
        )
    except SwitchError as e:
        module.fail_json(msg=str(e))
    finally:
        transport.disconnect()
    result = dict(
        changed=res.changed,
        created=res.created,
        edited=res.edited,
        deleted=res.deleted,
        unmanaged_vlans=res.unmanaged_vlans,
    )
    if res.changed:
        result["diff"] = dict(before=res.diff_before, after=res.diff_after)
    if res.saved:
        result["saved"] = True
    module.exit_json(**result)


if __name__ == "__main__":
    main()
