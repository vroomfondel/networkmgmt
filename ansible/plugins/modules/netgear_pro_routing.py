#!/usr/bin/python

DOCUMENTATION = r"""
module: netgear_pro_routing
short_description: Reconcile IPv4 VLAN routing and static routes on Netgear Smart Managed Pro switches
description:
  - Global routing mode, VLAN routing interfaces and per-interface address/routing/MTU via NETGEAR-ROUTING-MIB.
  - Static routes via the web UI (Route Configuration page), because inetCidrRouteTable writes fail with commitFailed on the S3300.
  - Routes of type Static and Default (C(dest: 0.0.0.0/0)) are managed; the web UI is not touched unless C(static_routes) or C(purge_static_routes) is set.
  - Declared VLAN interfaces are owned completely; undeclared ones stay unless C(purge_interfaces).
  - The interface carrying C(host) is protected; changing or removing it would cut the management session.
  - Writes only the running config. Playbooks persist it with a C(netgear_pro_save) handler.
requirements:
  - networkmgmt[snmp] >= 0.0.5
options:
  host:
    description: Switch IP or hostname. Its routing interface is never changed.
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
  password:
    description: Web UI password, required for static routes. The switch allows only 4 web sessions; the module logs out again.
    type: str
  enabled:
    description: Global IPv4 routing mode.
    type: bool
    default: true
  interfaces:
    description: VLAN ID to C({address: a.b.c.d/len, routing: bool (default true), mtu: int (default 1500)}).
    type: dict
    default: {}
  static_routes:
    description: List of C({dest: a.b.c.d/len, next_hop: a.b.c.d, preference: 1-255 (default 1), description: str (default "")}).
    type: list
    elements: dict
    default: []
  purge_interfaces:
    description: Remove VLAN routing interfaces not in C(interfaces).
    type: bool
    default: false
  purge_static_routes:
    description: Remove static routes not in C(static_routes).
    type: bool
    default: false
  settle_wait:
    description: Seconds to poll until the read-back state matches.
    type: float
    default: 30
  web_wait:
    description:
      - Seconds to wait for a free web session slot before the web login, polling agentLoginSessionTable every 10 seconds.
      - Sessions are only counted, never disconnected. On expiry the module fails and names the sessions holding the slots.
    type: int
    default: 120
  web_soft_timeout:
    description:
      - Web session idle timeout in minutes (agentHTTPSoftTimeout), 1-60.
      - Unset leaves the switch value alone. Applied via SNMP before the web part, independent of C(static_routes).
    type: int
"""

EXAMPLES = r"""
- name: Reconcile stack routing
  netgear_pro_routing:
    host: "{{ ansible_host }}"
    snmp_user: "{{ netgear_snmp_user }}"
    auth_key: "{{ netgear_snmp_auth_key }}"
    priv_key: "{{ netgear_snmp_priv_key }}"
    password: "{{ netgear_password }}"
    interfaces:
      101: {address: 192.0.2.38/24}
    static_routes:
      - {dest: 203.0.113.0/24, next_hop: 192.0.2.1, description: lab}
    web_wait: 300
    web_soft_timeout: 2
"""

RETURN = r"""
web_soft_timeout:
  description: Web session idle timeout in minutes after the run (only when C(web_soft_timeout) is set).
  type: int
  returned: when web_soft_timeout is set
web_sessions:
  description: Web (http/https) sessions of C({user, address, type}) seen when the module waited for a free slot.
  type: list
  elements: dict
  returned: when the module had to wait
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
    from networkmgmt.switchctrl.vendors.netgear.routing import NetgearRoutingManager, RoutingReconcileError
    from networkmgmt.switchctrl.vendors.netgear.web import NetgearWeb
except ImportError:
    pass


def _result(res):
    out = asdict(res)
    before, after = out.pop("before"), out.pop("after")
    for key in ("static_routes", "web_soft_timeout", "web_sessions"):
        if out[key] is None:
            del out[key]
    if before or after:
        out["diff"] = dict(before=before, after=after)
    return out


def main():
    module = AnsibleModule(
        argument_spec=dict(
            CONNECTION_ARGS,
            password=dict(type="str", no_log=True),
            enabled=dict(type="bool", default=True),
            interfaces=dict(type="dict", default={}),
            static_routes=dict(type="list", elements="dict", default=[]),
            purge_interfaces=dict(type="bool", default=False),
            purge_static_routes=dict(type="bool", default=False),
            settle_wait=dict(type="float", default=30),
            web_wait=dict(type="int", default=120),
            web_soft_timeout=dict(type="int"),
        ),
        supports_check_mode=True,
        **CONNECTION_CONSTRAINTS,
    )
    check_requirements(module)
    p = module.params
    if (p["static_routes"] or p["purge_static_routes"]) and not p["password"]:
        module.fail_json(msg="static routes need the web UI password (password)")
    backend = netgear_backend(p, settle_timeout=p["settle_wait"])
    manager = NetgearRoutingManager(
        backend,
        web_factory=(lambda: NetgearWeb(p["host"], p["password"])) if p["password"] else None,
        web_wait=p["web_wait"],
    )
    try:
        res = manager.reconcile(
            enabled=p["enabled"],
            interfaces={int(k): v for k, v in p["interfaces"].items()},
            static_routes=p["static_routes"],
            purge_interfaces=p["purge_interfaces"],
            purge_static_routes=p["purge_static_routes"],
            web_soft_timeout=p["web_soft_timeout"],
            dry_run=module.check_mode,
        )
    except RoutingReconcileError as e:
        module.fail_json(msg=str(e), **_result(e.result))
    except SwitchError as e:
        module.fail_json(msg=str(e))
    finally:
        backend.session.close()
    module.exit_json(**_result(res))


if __name__ == "__main__":
    main()
