#!/usr/bin/python

DOCUMENTATION = r"""
module: netgear_plus_facts
short_description: Read system, port and VLAN state from Netgear Smart Managed Plus switches
description:
  - Returns C(netgear) facts via the C(netgear_tool) SDK. A getter the model lacks lands in C(netgear.unavailable).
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
"""

EXAMPLES = r"""
- name: Gather switch facts
  netgear_plus_facts:
    host: "{{ ansible_host }}"
    password: "{{ netgear_password }}"
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.netgear_plus.facts import read_facts
    from networkmgmt.switchctrl.vendors.netgear_plus.sdk import open_session
except ImportError:
    pass


def main():
    module = AnsibleModule(
        argument_spec=dict(
            host=dict(type="str", required=True),
            password=dict(type="str", required=True, no_log=True),
            timeout=dict(type="float", default=10.0),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    try:
        session = open_session(p["host"], p["password"], p["timeout"])
    except SwitchError as e:
        module.fail_json(msg="switch operation failed: %s" % e)
    try:
        facts = read_facts(session)
    except SwitchError as e:
        module.fail_json(msg="switch operation failed: %s" % e)
    finally:
        session.logout()
    module.exit_json(changed=False, ansible_facts={"netgear": facts})


if __name__ == "__main__":
    main()
