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
  - fritzconnection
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

import ipaddress

from ansible.module_utils.basic import AnsibleModule

try:
    from fritzconnection import FritzConnection
    from fritzconnection.core.exceptions import FritzConnectionException

    HAS_FRITZCONNECTION = True
except ImportError:
    HAS_FRITZCONNECTION = False

SERVICE = "Layer3Forwarding1"
ANY = "0.0.0.0"


def _read(fc):
    routes = {}
    for idx in range(int(fc.call_action(SERVICE, "GetForwardNumberOfEntries")["NewForwardNumberOfEntries"])):
        e = fc.call_action(SERVICE, "GetGenericForwardingEntry", NewForwardingIndex=idx)
        net = ipaddress.IPv4Network("%s/%s" % (e["NewDestIPAddress"], e["NewDestSubnetMask"]))
        row = dict(gateway=e["NewGatewayIPAddress"], enabled=bool(int(e["NewEnable"])))
        # the box keeps disabled duplicates of a destination; the enabled one is the route that counts
        if row["enabled"] or str(net) not in routes:
            routes[str(net)] = row
    return routes


def _render(routes):
    return "".join("route %-18s via %-15s%s\n" % (d, r["gateway"], "" if r["enabled"] else " (disabled)") for d, r in sorted(routes.items()))


def _key(dest):
    net = ipaddress.IPv4Network(dest)
    return dict(NewDestIPAddress=str(net.network_address), NewDestSubnetMask=str(net.netmask), NewSourceIPAddress=ANY, NewSourceSubnetMask=ANY)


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
    p = module.params
    if not HAS_FRITZCONNECTION:
        module.fail_json(msg="fritzconnection is required on the controller")

    want = {}
    for r in p["routes"]:
        unknown = set(r) - {"dest", "gateway"}
        if unknown:
            module.fail_json(msg="route %s: unknown keys %s" % (r, sorted(unknown)))
        try:
            want[str(ipaddress.IPv4Network(r["dest"]))] = dict(gateway=str(ipaddress.IPv4Address(r["gateway"])), enabled=True)
        except (KeyError, ValueError) as e:
            module.fail_json(msg="route %s: %s" % (r, e))

    try:
        fc = FritzConnection(address=p["host"], user=p["user"], password=p["password"], timeout=p["timeout"])
        current = _read(fc)
        target = dict(current) if not p["purge"] else {}
        target.update(want)
        enable = sorted(d for d in want if d in current and not current[d]["enabled"] and current[d]["gateway"] == target[d]["gateway"])
        delete = sorted(d for d in current if current[d] != target.get(d) and d not in enable)
        add = sorted(d for d in target if current.get(d) != target[d] and d not in enable)
        result = dict(changed=bool(delete or add or enable), routes_added=add, routes_deleted=delete, routes_enabled=enable, routes=current)
        if not result["changed"]:
            module.exit_json(**result)
        result["diff"] = dict(before=_render(current), after=_render(target))
        if module.check_mode:
            module.exit_json(**result)
        for d in delete:
            fc.call_action(SERVICE, "DeleteForwardingEntry", **_key(d))
        for d in add:
            fc.call_action(
                SERVICE,
                "AddForwardingEntry",
                NewType="Host",
                NewGatewayIPAddress=target[d]["gateway"],
                NewInterface="LanHostConfigManagement1",
                NewForwardingMetric=0,
                **_key(d)
            )
        # the box creates every entry disabled
        for d in add + enable:
            fc.call_action(SERVICE, "SetForwardingEntryEnable", NewEnable=1, **_key(d))
        got = _read(fc)
        if {d: got.get(d) for d in target} != target:
            result["diff"] = dict(before=_render(target), after=_render(got))
            module.fail_json(msg="FRITZ!Box did not apply the routes (diff: wanted -> read back)", **result)
        result["routes"] = got
    except FritzConnectionException as e:
        module.fail_json(msg="TR-064 on %s: %s" % (p["host"], e))
    module.exit_json(**result)


if __name__ == "__main__":
    main()
