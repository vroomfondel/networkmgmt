#!/usr/bin/python

DOCUMENTATION = r"""
module: fritzbox_facts
short_description: Read device, WAN, LAN, port forwarding, route, WLAN, host, static lease, DynDNS and telephony state from an AVM FRITZ!Box
description:
  - Read-only. Returns C(fritzbox) facts; a subset the box cannot deliver lands in C(fritzbox.unavailable) instead of failing.
  - TR-064 (fritzconnection) for everything except static leases and the telephony number/device mapping, which come from the web UI (C(query.lua), C(data.lua) pages C(numLi)/C(telDev)).
  - Only whitelisted fields are returned; passwords, WLAN keys, SIP registrars and user names never reach the facts.
  - Verified on FRITZ!OS 7.x/8.x (7590, 6591 Cable, 7530 AX, 7510).
requirements:
  - networkmgmt[fritzbox] >= 0.0.6
options:
  host:
    description: FRITZ!Box IP or hostname.
    required: true
    type: str
  user:
    description: FRITZ!Box user name.
    required: true
    type: str
  password:
    description: Password of C(user).
    required: true
    type: str
  gather_subset:
    description: Subsets to read.
    type: list
    elements: str
    choices: [device, wan, lan, port_mappings, routes, wlan, hosts, static_leases, dyndns, telephony]
    default: [device, wan, lan, port_mappings, routes, wlan, hosts, static_leases, dyndns, telephony]
  timeout:
    description: Per-request timeout in seconds.
    type: float
    default: 15
"""

EXAMPLES = r"""
- name: Gather FRITZ!Box facts
  fritzbox_facts:
    host: "{{ ansible_host }}"
    user: "{{ fritzbox_user }}"
    password: "{{ fritzbox_password }}"
    gather_subset: [device, routes, static_leases]
"""

RETURN = r"""
ansible_facts:
  description: C(fritzbox) with one key per gathered subset plus C(unavailable) ({subset or call: error}).
  type: dict
  returned: always
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    from networkmgmt.fritzbox.facts import SUBSETS, read_facts
except ImportError:
    SUBSETS = ["device", "wan", "lan", "port_mappings", "routes", "wlan", "hosts", "static_leases", "dyndns", "telephony"]


def main():
    module = AnsibleModule(
        argument_spec=dict(
            host=dict(type="str", required=True),
            user=dict(type="str", required=True),
            password=dict(type="str", required=True, no_log=True),
            gather_subset=dict(type="list", elements="str", choices=SUBSETS, default=SUBSETS),
            timeout=dict(type="float", default=15),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    try:
        facts = read_facts(p["host"], p["user"], p["password"], p["gather_subset"], p["timeout"])
    except ImportError as e:
        module.fail_json(msg=str(e))
    except Exception as e:
        module.fail_json(msg="TR-064 on %s: %s" % (p["host"], e))
    module.exit_json(changed=False, ansible_facts={"fritzbox": facts})


if __name__ == "__main__":
    main()
