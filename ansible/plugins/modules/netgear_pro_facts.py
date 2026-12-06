#!/usr/bin/python

DOCUMENTATION = r"""
module: netgear_pro_facts
short_description: Read stack, port, VLAN and LLDP state from Netgear Smart Managed Pro switches via SNMP
description:
  - Walks standard MIBs (IF-MIB, Q-BRIDGE-MIB, LLDP-MIB, ENTITY-MIB) and returns C(netgear_pro) facts keyed by ifName (C(1/g1), C(2/xg27)).
  - C(routing) holds the global routing mode, VLAN routing interfaces (NETGEAR-ROUTING-MIB) and the route table (IP-FORWARD-MIB inetCidrRouteTable).
  - Ports are bridge ports whose index equals the ifIndex, as on the S3300 stack.
  - VLANs missing from dot1qVlanStaticTable (GS108T factory VLANs) are read from dot1qVlanCurrentTable.
  - SNMPv3 when C(snmp_user) is set, otherwise v2c with C(community).
  - No unit serials; FW 6.6.4.28 reports the management unit's serial for every stack member.
  - C(stack_ports) holds the 10G ports from agentInventoryStackPortTable (mode, link, speed, errors since boot); empty on standalone switches.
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
    description: v2c community, used when C(snmp_user) is unset.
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
"""

EXAMPLES = r"""
- name: Gather stack facts
  netgear_pro_facts:
    host: "{{ ansible_host }}"
    snmp_user: "{{ netgear_snmp_user }}"
    auth_key: "{{ netgear_snmp_auth_key }}"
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
    from networkmgmt.switchctrl.vendors.netgear.declarative import read_facts
except ImportError:
    pass


def main():
    module = AnsibleModule(argument_spec=CONNECTION_ARGS, supports_check_mode=True, **CONNECTION_CONSTRAINTS)
    check_requirements(module)
    backend = netgear_backend(module.params)
    try:
        facts = read_facts(backend)
    except SwitchError as e:
        module.fail_json(msg="SNMP walk of %s failed: %s" % (module.params["host"], e))
    finally:
        backend.session.close()
    module.exit_json(changed=False, ansible_facts={"netgear_pro": facts})


if __name__ == "__main__":
    main()
