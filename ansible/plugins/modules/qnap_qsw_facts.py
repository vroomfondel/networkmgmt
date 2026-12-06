#!/usr/bin/python
# Shebang /usr/bin/python: Ansible only rewrites this form via interpreter discovery.

DOCUMENTATION = r"""
---
module: qnap_qsw_facts
short_description: Reads QNAP QSW (QSS firmware) switch state via the private REST API
description:
  - Logs in to C(/api/v1/users/login), GETs a list of endpoints and returns each C(result) unchanged.
  - Endpoints the model does not offer are reported in C(qnap.unavailable) instead of failing the task.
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
    description: Login password (plaintext, base64-encoded by the module as the web UI does).
    required: true
    type: str
  port:
    description: HTTPS port.
    type: int
    default: 443
  validate_certs:
    description: Verify the TLS certificate (QSS ships a self-signed one).
    type: bool
    default: false
  timeout:
    description: Per-request timeout in seconds.
    type: float
    default: 10.0
  endpoints:
    description: Endpoints relative to C(/api/v1), each returned under its path with C(/) replaced by C(_).
    type: list
    elements: str
  delay:
    description:
      - Pause between endpoint requests in seconds, serialising the polling.
      - The backend forks C(/bin/ubus) per request; bursts drive the switch into fork ENOMEM.
    type: float
    default: 0.3
"""

EXAMPLES = r"""
- name: Gather QSW facts
  qnap_qsw_facts:
    host: "{{ ansible_host }}"
    password: "{{ qnap_password }}"
"""

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.qnap.rest import QNAPMonitoringManager, QNAPRESTTransport
except ImportError:
    pass

DEFAULT_ENDPOINTS = [
    "system/board",
    "system/info",
    "system/sensor",
    "system/time",
    "firmware/info",
    "firmware/condition",
    "ports/status",
    "ports/statistics",
    "ports/config",
    "ports/transceiver",
    "vlan",
    "lacp/info",
    "lacp/group",
    "rstp",
    "igmp",
    "mirror",
    "loopProtect/state",
    "ip/ipv4/config",
    "qos/mode",
    "snmp/service",
]


def main():
    module = AnsibleModule(
        argument_spec=dict(
            host=dict(type="str", required=True),
            username=dict(type="str", default="admin"),
            password=dict(type="str", required=True, no_log=True),
            port=dict(type="int", default=443),
            validate_certs=dict(type="bool", default=False),
            timeout=dict(type="float", default=10.0),
            endpoints=dict(type="list", elements="str"),
            delay=dict(type="float", default=0.3),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    transport = QNAPRESTTransport(
        p["host"], p["password"], p["username"], p["port"], p["validate_certs"], p["delay"], p["timeout"]
    )
    try:
        transport.connect()
    except SwitchError as e:
        module.fail_json(msg="login to %s failed: %s" % (p["host"], e))
    try:
        got = QNAPMonitoringManager(transport).get_facts(p["endpoints"] or DEFAULT_ENDPOINTS)
    finally:
        transport.disconnect()
    facts = dict(got["facts"])
    facts["unavailable"] = got["unavailable"]
    module.exit_json(changed=False, ansible_facts={"qnap": facts})


if __name__ == "__main__":
    main()
