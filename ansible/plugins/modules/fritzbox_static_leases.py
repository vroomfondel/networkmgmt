#!/usr/bin/python

DOCUMENTATION = r"""
module: fritzbox_static_leases
short_description: Reconcile "always assign this device the same IPv4 address" (static DHCP leases) on an AVM FRITZ!Box
description:
  - TR-064 has no action for static leases or for creating devices; this module uses the web UI REST endpoints (undocumented, verified on FRITZ!OS 8.25).
  - Reads C(query.lua) C(network=landevice:settings/landevice/list) and writes C(/api/v0/generic/landevice/landevice) with header C(AUTHORIZATION: AVM-SID <sid>).
  - Existing devices get C(PUT .../<UID>) with C({"static_dhcp":"1","ip":...}); a differing C(name) is corrected with C(PUT .../<UID>) C({"name":...,"friendly_name":...}).
  - The box keeps two names: C(name) (DNS) and C(friendly_name) (web UI), which it replaces with the name the device announces; both are compared and written, since C(friendly_name) alone leaves C(name) as it is when the UI name already matches. A MAC the box has never seen is created with C(POST) (C(friendly_name), C(mac), C(ip), C(static_dhcp)), unless C(create_missing=false).
  - C(state=absent) deletes the device (C(DELETE .../<UID>)); the box forgets its name and all per-device settings.
  - Devices are matched by MAC. HTTP 200 is not trusted; the list is read back and compared.
  - Undeclared static leases stay unless C(purge); C(purge_mode=disable) switches C(static_dhcp) off, C(purge_mode=delete) deletes those devices.
  - C(cleanup_unused) runs "Alle ungenutzten Verbindungen entfernen" of the web UI (C(PUT /api/v0/generic/landevice) C({"cleanup_landevices":"1"})) before reconciling; devices with individual settings (static lease, own name) stay. The box may re-create removed entries from its Mesh data.
  - The user needs the FRITZ!Box right "FRITZ!Box Einstellungen"; an account that requires extra confirmation makes writes fail silently, which the readback reports.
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
  leases:
    description:
      - 'List of C({mac: aa:bb:cc:dd:ee:ff, ip: a.b.c.d, name: label, state: present|absent}).'
      - C(name) is compared with the device name on the box and corrected; without C(name) the box keeps its name (new devices get the MAC).
      - Without C(ip) the entry only names a device the box already knows; its lease state is left alone, also by C(purge). If the box does not know the MAC, the entry is skipped with a warning.
    type: list
    elements: dict
    default: []
  create_missing:
    description: Create devices whose MAC the box does not know; C(false) fails for them instead.
    type: bool
    default: true
  purge:
    description: Handle static leases that are not in C(leases) according to C(purge_mode).
    type: bool
    default: false
  purge_mode:
    description: C(disable) switches the static lease off and keeps the device, C(delete) deletes the device.
    type: str
    choices: [disable, delete]
    default: disable
  cleanup_unused:
    description: Remove all unused (inactive) devices without individual settings first, like the web UI button; skipped in check mode.
    type: bool
    default: false
  timeout:
    description: Per-request timeout in seconds.
    type: float
    default: 15
"""

EXAMPLES = r"""
- name: Pin the printer, create the new camera, forget the old one
  fritzbox_static_leases:
    host: 192.168.178.1
    user: "{{ fritzbox_user }}"
    password: "{{ fritzbox_password }}"
    leases:
      - {mac: 02:00:00:00:00:10, ip: 192.168.178.20, name: printer}
      - {mac: 02:00:00:00:00:11, ip: 192.168.178.21, name: camera-garden}
      - {mac: 02:00:00:00:00:12, state: absent}
      - {mac: 02:00:00:00:00:13, name: server1-br0}
"""

RETURN = r"""
created:
  description: MACs of devices created with a static lease.
  type: list
  returned: always
added:
  description: MACs of existing devices that became static leases.
  type: list
  returned: always
changed_leases:
  description: MACs whose IP was changed.
  type: list
  returned: always
cleaned:
  description: MACs removed by C(cleanup_unused).
  type: list
  returned: always
renamed:
  description: MACs of existing devices whose name was changed.
  type: list
  returned: always
skipped_names:
  description: MACs of entries without C(ip) that the box does not know.
  type: list
  returned: always
removed:
  description: MACs whose static lease was switched off (purge, purge_mode=disable).
  type: list
  returned: always
deleted:
  description: MACs of deleted devices (state=absent, or purge with purge_mode=delete).
  type: list
  returned: always
leases:
  description: 'Static leases on the box after the run, C({mac: ip}).'
  type: dict
  returned: always
"""

import xml.etree.ElementTree as ET
from dataclasses import asdict

from ansible.module_utils.basic import AnsibleModule
from ansible_collections.vroomfondel.networkmgmt.plugins.module_utils.networkmgmt_common import check_requirements

try:
    import requests
    from networkmgmt.fritzbox.leases import LeaseReconcileError, reconcile_leases
    from networkmgmt.fritzbox.web import FritzError, FritzWeb
except ImportError:
    pass


def _result(res):
    out = asdict(res)
    before, after = out.pop("before"), out.pop("after")
    out.pop("warnings")
    if before or after:
        out["diff"] = dict(before=before, after=after)
    return out


def main():
    module = AnsibleModule(
        argument_spec=dict(
            host=dict(type="str", required=True),
            user=dict(type="str", required=True),
            password=dict(type="str", required=True, no_log=True),
            leases=dict(type="list", elements="dict", default=[]),
            create_missing=dict(type="bool", default=True),
            purge=dict(type="bool", default=False),
            purge_mode=dict(type="str", choices=["disable", "delete"], default="disable"),
            cleanup_unused=dict(type="bool", default=False),
            timeout=dict(type="float", default=15),
        ),
        supports_check_mode=True,
    )
    check_requirements(module, snmp=False)
    p = module.params
    web = FritzWeb(p["host"], p["user"], p["password"], p["timeout"])
    try:
        web.login()
        res = reconcile_leases(
            web,
            p["leases"],
            create_missing=p["create_missing"],
            purge=p["purge"],
            purge_mode=p["purge_mode"],
            cleanup_unused=p["cleanup_unused"],
            dry_run=module.check_mode,
        )
    except ValueError as e:
        module.fail_json(msg=str(e))
    except LeaseReconcileError as e:
        for w in e.result.warnings:
            module.warn(w)
        module.fail_json(msg=str(e), **_result(e.result))
    except (FritzError, requests.RequestException, ET.ParseError) as e:
        module.fail_json(msg="web UI on %s: %s" % (p["host"], e))
    finally:
        web.logout()
    for w in res.warnings:
        module.warn(w)
    module.exit_json(**_result(res))


if __name__ == "__main__":
    main()
