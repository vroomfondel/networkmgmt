#!/usr/bin/python

DOCUMENTATION = r"""
module: netgear_pro_mgmt
short_description: Set the management interface address of a Netgear Smart Managed Pro switch via SNMP
description:
  - Static management IP, mask and default gateway via NETGEAR-SWITCHING-MIB C(agentNetworkConfigGroup); the management VLAN stays as it is.
  - Three PDUs, gateway cleared first: the agent rejects a new address while the old gateway lies outside its subnet (commitFailed).
  - Refuses to run when C(host) is the current or the new management address, the change would cut the session; use a routing interface address.
  - The firmware rejects a VLAN routing interface in the management subnet, so moving the management IP away frees that subnet for routing.
  - Writes only the running config. Playbooks persist it with a C(netgear_pro_save) handler.
requirements:
  - networkmgmt[snmp] >= 0.0.5
options:
  host:
    description: Switch IP or hostname; must not be the management address itself.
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
  address:
    description: Management address as a.b.c.d/len.
    required: true
    type: str
  gateway:
    description: Default gateway of the management interface; 0.0.0.0 for none.
    type: str
    default: 0.0.0.0
  settle_wait:
    description: Seconds to poll until the read-back state matches.
    type: float
    default: 30
"""

EXAMPLES = r"""
- name: Management address
  netgear_pro_mgmt:
    host: 192.0.2.38
    snmp_user: "{{ netgear_snmp_user }}"
    auth_key: "{{ netgear_snmp_auth_key }}"
    priv_key: "{{ netgear_snmp_priv_key }}"
    address: 198.51.100.38/24
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import (
    CONNECTION_ARGS,
    CONNECTION_CONSTRAINTS,
    check_requirements,
    netgear_backend,
)

try:
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.netgear.routing import NetgearRoutingManager
except ImportError:
    pass


def _render(address, gateway):
    return "address %s\ngateway %s\n" % (address, gateway)


def main():
    module = AnsibleModule(
        argument_spec=dict(
            CONNECTION_ARGS,
            address=dict(type="str", required=True),
            gateway=dict(type="str", default="0.0.0.0"),
            settle_wait=dict(type="float", default=30),
        ),
        supports_check_mode=True,
        **CONNECTION_CONSTRAINTS,
    )
    check_requirements(module)
    p = module.params
    backend = netgear_backend(p, settle_timeout=p["settle_wait"])
    manager = NetgearRoutingManager(backend)
    result = dict(changed=False)
    try:
        cur = manager.get_management()
        result.update(management_vlan=cur.vlan, before=dict(address=cur.address, gateway=cur.gateway))
        changed = manager.set_management(p["address"], p["gateway"], dry_run=module.check_mode)
        if changed:
            want = manager.get_management() if not module.check_mode else None
            result.update(
                changed=True,
                diff=dict(
                    before=_render(cur.address, cur.gateway),
                    after=_render(want.address, want.gateway) if want else _render(p["address"], p["gateway"]),
                ),
            )
    except SwitchError as e:
        module.fail_json(msg=str(e), **result)
    finally:
        backend.session.close()
    module.exit_json(**result)


if __name__ == "__main__":
    main()
