#!/usr/bin/python

DOCUMENTATION = r"""
module: fritzbox_routes
short_description: Reconcile static IPv4 routes on an AVM FRITZ!Box via TR-064
description:
  - Uses the TR-064 service C(Layer3Forwarding:1) (C(AddForwardingEntry), C(DeleteForwardingEntry), C(GetGenericForwardingEntry)).
  - FRITZ!OS 8.25 on a 7590 stores every IPv4 route as C(NewType=Host) on C(NewInterface=LanHostConfigManagement1); other values give UPnP error 402.
  - Declared routes are created or re-created when the gateway differs, and enabled afterwards (new entries start disabled); undeclared ones stay unless C(purge).
  - The user needs the FRITZ!Box right "FRITZ!Box Einstellungen".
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
  routes:
    description: List of C({dest: a.b.c.d/len, gateway: a.b.c.d}).
    type: list
    elements: dict
    default: []
  purge:
    description: Delete routes that are not in C(routes).
    type: bool
    default: false
  timeout:
    description: Per-request timeout in seconds.
    type: float
    default: 10
"""

EXAMPLES = r"""
- name: Route a switch-routed subnet back through the L3 switch
  fritzbox_routes:
    host: 192.168.178.1
    user: "{{ fritzbox_user }}"
    password: "{{ fritzbox_password }}"
    routes:
      - {dest: 192.168.50.0/24, gateway: 192.168.178.2}
"""

from dataclasses import asdict

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    from fritzconnection.core.exceptions import FritzConnectionException
    from networkmgmt.fritzbox.facts import connect
    from networkmgmt.fritzbox.routes import RouteReconcileError, reconcile_routes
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
            host=dict(type="str", required=True),
            user=dict(type="str", required=True),
            password=dict(type="str", required=True, no_log=True),
            routes=dict(type="list", elements="dict", default=[]),
            purge=dict(type="bool", default=False),
            timeout=dict(type="float", default=10),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    try:
        fc = connect(p["host"], p["user"], p["password"], p["timeout"])
        res = reconcile_routes(fc, p["routes"], p["purge"], dry_run=module.check_mode)
    except ValueError as e:
        module.fail_json(msg=str(e))
    except RouteReconcileError as e:
        module.fail_json(msg=str(e), **_result(e.result))
    except FritzConnectionException as e:
        module.fail_json(msg="TR-064 on %s: %s" % (p["host"], e))
    module.exit_json(**_result(res))


if __name__ == "__main__":
    main()
