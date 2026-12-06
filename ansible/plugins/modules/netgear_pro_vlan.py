#!/usr/bin/python

DOCUMENTATION = r"""
module: netgear_pro_vlan
short_description: Reconcile 802.1Q VLANs, port membership, PVIDs and port descriptions on Netgear Smart Managed Pro switches via SNMP
description:
  - Writes Q-BRIDGE-MIB (dot1qVlanStaticTable, dot1qPvid) into the running config; C(save) or C(netgear_pro_save) persists it.
  - Every write is a single-varbind PDU (GS108T rejects or silently drops combined ones); VLANs missing from the static table are read from dot1qVlanCurrentTable.
  - Ports are keyed by ifName (C(1/g1), C(2/xg27)). A declared port is owned completely; undeclared ports stay untouched.
  - C(untagged) is a list; FASTPATH allows several untagged VLANs per port. C(pvid) is independent and left as is when omitted.
  - C(description) sets the port description (IF-MIB ifAlias, at most 64 bytes); omitted leaves it as is, C("") clears it.
  - Without C(description), C(patchpanel) and C(device) build it as C("<patchpanel> <device>"); combining them with C(description) is an error.
  - Every declared port must be a bridge port (stack links are not) in switchport mode general, the only mode where Q-BRIDGE membership is free-form.
  - Order is create, widened membership, PVIDs, final membership, delete, polled readback (writes land with a delay), optional save.
requirements:
  - networkmgmt[snmp] >= 0.0.5
options:
  host:
    description: Switch IP or hostname.
    required: true
    type: str
  port:
    description: SNMP UDP port.
    type: int
    default: 161
  timeout:
    description: Per-request timeout in seconds.
    type: float
    default: 5.0
  retries:
    description: Retries per request.
    type: int
    default: 1
  community:
    description: v2c community, used when C(snmp_user) is unset (needs a read-write community).
    type: str
  snmp_user:
    description: SNMPv3 user name.
    type: str
  auth_key:
    description: SNMPv3 authentication key.
    type: str
  auth_protocol:
    description: SNMPv3 authentication protocol.
    type: str
    choices: [md5, sha, sha256, sha512]
    default: sha512
  priv_key:
    description: SNMPv3 privacy key; unset means authNoPriv.
    type: str
  priv_protocol:
    description: SNMPv3 privacy protocol.
    type: str
    choices: [des, aes128]
    default: aes128
  vlans:
    description: VLAN ID to name. Every listed VLAN must exist with that name.
    required: true
    type: dict
  ports:
    description: ifName to C({pvid, untagged, tagged, description}) or C({..., patchpanel, device}).
    type: dict
    default: {}
  purge_vlans:
    description: Delete VLANs present on the switch but not in C(vlans). VLAN 1 is never deleted.
    type: bool
    default: false
  save:
    description: Persist running to startup config after a change. Playbooks notify a C(netgear_pro_save) handler instead.
    type: bool
    default: false
  settle_wait:
    description: Seconds to poll until the read-back table matches; FASTPATH applies sets and destroys with a delay.
    type: float
    default: 30
"""

EXAMPLES = r"""
- name: Reconcile stack VLANs
  netgear_pro_vlan:
    host: "{{ ansible_host }}"
    snmp_user: "{{ netgear_snmp_user }}"
    auth_key: "{{ netgear_snmp_auth_key }}"
    priv_key: "{{ netgear_snmp_priv_key }}"
    vlans: {1: Default, 101: lab}
    ports:
      "1/g22": {pvid: 101, untagged: [101], patchpanel: "A12", device: "server1"}
      "2/xg27": {pvid: 1, untagged: [1], tagged: [101]}
"""

from dataclasses import asdict

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import (
    CONNECTION_ARGS,
    CONNECTION_CONSTRAINTS,
    check_requirements,
    netgear_backend,
)

try:
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.netgear.declarative import VlanReconcileError, reconcile_vlans
except ImportError:
    pass


def _result(res):
    out = asdict(res)
    before, after = out.pop("before"), out.pop("after")
    if before or after:
        out["diff"] = dict(before=before, after=after)
    return out


def main():
    module = AnsibleModule(
        argument_spec=dict(
            CONNECTION_ARGS,
            vlans=dict(type="dict", required=True),
            ports=dict(type="dict", default={}),
            purge_vlans=dict(type="bool", default=False),
            save=dict(type="bool", default=False),
            settle_wait=dict(type="float", default=30),
        ),
        supports_check_mode=True,
        **CONNECTION_CONSTRAINTS,
    )
    check_requirements(module)
    p = module.params
    backend = netgear_backend(p, settle_timeout=p["settle_wait"])
    try:
        res = reconcile_vlans(backend, p["vlans"], p["ports"], p["purge_vlans"], dry_run=module.check_mode)
        result = _result(res)
        if res.changed and p["save"] and not module.check_mode:
            backend.save_config()
            result["saved"] = True
    except VlanReconcileError as e:
        module.fail_json(msg=str(e), **_result(e.result))
    except SwitchError as e:
        module.fail_json(msg=str(e))
    finally:
        backend.session.close()
    module.exit_json(**result)


if __name__ == "__main__":
    main()
