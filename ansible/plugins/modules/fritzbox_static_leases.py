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
  - requests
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

import hashlib
import ipaddress
import re
import time
import xml.etree.ElementTree as ET
from typing import Literal, TypedDict

from ansible.module_utils.basic import AnsibleModule

try:
    import requests
    import urllib3

    urllib3.disable_warnings()
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")
QUERY = "network=landevice:settings/landevice/list(name,friendly_name,ip,mac,UID,static_dhcp)"
API = "/api/v0/generic/landevice/landevice"
CLEANUP_API = "/api/v0/generic/landevice"

Leases = dict[str, str]


class Device(TypedDict):
    """A device from the box's device list."""

    uid: str
    name: str
    friendly: str
    ip: str
    static: bool


class Wanted(TypedDict):
    """A declared device: static lease if ``ip``, name if ``name``."""

    ip: str | None
    name: str | None


class FritzError(Exception):
    """Unexpected answer from the FRITZ!Box web UI."""


class Web:
    """Session on the FRITZ!Box web UI (login_sid.lua, query.lua, landevice REST API)."""

    def __init__(self, host: str, user: str, password: str, timeout: float) -> None:
        """Prepare an unauthenticated session.

        Args:
            host: FRITZ!Box IP or hostname.
            user: Web UI user name.
            password: Password of ``user``.
            timeout: Per-request timeout in seconds.
        """
        self.base = "https://%s" % host
        self.user, self.password, self.timeout = user, password, timeout
        self.sid: str | None = None
        self.http = requests.Session()
        self.http.verify = False

    def login(self) -> None:
        """Log in with the PBKDF2 challenge (MD5 on old firmware) and keep the SID.

        Raises:
            FritzError: No challenge or the login was refused.
        """
        url = self.base + "/login_sid.lua?version=2"
        challenge = ET.fromstring(self.http.get(url, timeout=self.timeout).content).findtext("Challenge")
        if not challenge:
            raise FritzError("no login challenge")
        if challenge.startswith("2$"):
            _, i1, s1, i2, s2 = challenge.split("$")
            h1 = hashlib.pbkdf2_hmac("sha256", self.password.encode(), bytes.fromhex(s1), int(i1))
            response = "%s$%s" % (s2, hashlib.pbkdf2_hmac("sha256", h1, bytes.fromhex(s2), int(i2)).hex())
        else:
            response = challenge + "-" + hashlib.md5((challenge + "-" + self.password).encode("utf-16le")).hexdigest()
        answer = ET.fromstring(self.http.post(url, data={"username": self.user, "response": response}, timeout=self.timeout).content)
        sid = answer.findtext("SID")
        if not sid or set(sid) == {"0"}:
            raise FritzError("login failed (BlockTime=%s)" % answer.findtext("BlockTime"))
        self.sid = sid

    def logout(self) -> None:
        """End the session; errors are ignored."""
        if self.sid:
            try:
                self.http.get(self.base + "/login_sid.lua?logout=1&sid=%s" % self.sid, timeout=self.timeout)
            except requests.RequestException:
                pass
            self.sid = None

    def devices(self) -> dict[str, Device]:
        """Read all devices that have a MAC.

        Returns:
            MAC (lower case) -> device.

        Raises:
            FritzError: The answer is not the expected JSON.
        """
        r = self.http.get("%s/query.lua?sid=%s&%s" % (self.base, self.sid, QUERY), timeout=self.timeout)
        r.raise_for_status()
        try:
            rows = r.json()["network"]
        except (ValueError, KeyError) as e:
            raise FritzError("unexpected query.lua answer: %s" % e)
        devices: dict[str, Device] = {}
        for d in rows:
            mac = (d.get("mac") or "").lower()
            if MAC_RE.match(mac):
                devices[mac] = Device(uid=d["UID"], name=d.get("name") or "", friendly=d.get("friendly_name") or "", ip=d.get("ip") or "", static=str(d.get("static_dhcp")) == "1")
        return devices

    def _request(self, method: Literal["PUT", "POST", "DELETE"], path: str, body: dict[str, str] | None) -> requests.Response:
        """Send an authenticated REST request.

        Args:
            method: HTTP method.
            path: Path below the landevice collection, empty for the collection itself.
            body: JSON body or None.

        Returns:
            The response.

        Raises:
            FritzError: HTTP status 300 or above.
        """
        r = self.http.request(
            method,
            self.base + API + path,
            json=body,
            headers={"AUTHORIZATION": "AVM-SID %s" % self.sid},
            timeout=self.timeout,
        )
        if r.status_code >= 300:
            raise FritzError("%s %s%s -> HTTP %s" % (method, API, path, r.status_code))
        return r

    def put(self, uid: str, body: dict[str, str]) -> None:
        """Change an existing device.

        Args:
            uid: Device UID (``landeviceNNN``).
            body: Fields to set.
        """
        self._request("PUT", "/" + uid, body)

    def create(self, mac: str, ip: str, name: str) -> None:
        """Create a device with a static lease.

        Args:
            mac: MAC address.
            ip: IPv4 address.
            name: Friendly name shown in the UI.
        """
        self._request("POST", "", {"friendly_name": name, "ip": ip, "static_dhcp": "1", "mac": mac.upper()})

    def cleanup(self) -> list[str]:
        """Remove all unused devices without individual settings ("Alle ungenutzten Verbindungen entfernen").

        Returns:
            MACs that are gone after the call.

        Raises:
            FritzError: HTTP status 300 or above.
        """
        before = self.devices()
        r = self.http.put(self.base + CLEANUP_API, json={"cleanup_landevices": "1"}, headers={"AUTHORIZATION": "AVM-SID %s" % self.sid}, timeout=self.timeout)
        if r.status_code >= 300:
            raise FritzError("PUT %s -> HTTP %s" % (CLEANUP_API, r.status_code))
        after = self.devices()
        return sorted(m for m in before if m not in after)

    def delete(self, uid: str) -> None:
        """Delete a device and all its settings.

        Args:
            uid: Device UID (``landeviceNNN``).
        """
        self._request("DELETE", "/" + uid, None)


def _static(devices: dict[str, Device]) -> Leases:
    """Extract the static leases.

    Args:
        devices: Device list from the box.

    Returns:
        MAC -> IP for devices with ``static_dhcp``.
    """
    return {m: d["ip"] for m, d in devices.items() if d["static"]}


def _shown(d: Device | None) -> str:
    """Name of a device for comparison and diff.

    Args:
        d: Device from the box, or None.

    Returns:
        The name, plus the web UI name when that differs.
    """
    if d is None:
        return ""
    return d["name"] if d["name"] == d["friendly"] else "%s (UI %s)" % (d["name"], d["friendly"])


def _render(leases: Leases, names: dict[str, str], deleted: list[str]) -> str:
    """Render leases, declared names and deleted devices for the diff.

    Args:
        leases: MAC -> IP.
        names: MAC -> name, only the declared ones.
        deleted: MACs of devices that are gone.

    Returns:
        One line per lease, sorted by IP, then one per name, then one per deleted device.
    """
    lines = ["lease %s %s\n" % (m, i) for m, i in sorted(leases.items(), key=lambda kv: ipaddress.IPv4Address(kv[1]) if kv[1] else ipaddress.IPv4Address(0))]
    lines += ["name %s %s\n" % (m, n) for m, n in sorted(names.items())]
    return "".join(lines + ["device %s deleted\n" % m for m in deleted])


def _parse(module: AnsibleModule, leases: list[dict[str, str]]) -> tuple[dict[str, Wanted], set[str]]:
    """Validate the declared leases.

    Args:
        module: For fail_json.
        leases: The ``leases`` option.

    Returns:
        Present MACs -> wanted lease, and the MACs to delete.
    """
    want: dict[str, Wanted] = {}
    absent: set[str] = set()
    for lease in leases:
        unknown = set(lease) - {"mac", "ip", "name", "state"}
        if unknown:
            module.fail_json(msg="lease %s: unknown keys %s" % (lease, sorted(unknown)))
        mac = str(lease.get("mac", "")).lower()
        if not MAC_RE.match(mac):
            module.fail_json(msg="lease %s: invalid MAC" % lease)
        if mac in want or mac in absent:
            module.fail_json(msg="MAC %s declared twice" % mac)
        state = lease.get("state", "present")
        if state == "absent":
            absent.add(mac)
            continue
        if state != "present":
            module.fail_json(msg="lease %s: state must be present or absent" % lease)
        ip: str | None = None
        if lease.get("ip"):
            try:
                ip = str(ipaddress.IPv4Address(lease["ip"]))
            except ValueError as e:
                module.fail_json(msg="lease %s: %s" % (lease, e))
        name = str(lease["name"]) if lease.get("name") else None
        if ip is None and name is None:
            module.fail_json(msg="lease %s: needs ip, name or state=absent" % lease)
        want[mac] = Wanted(ip=ip, name=name)
    ips = [w["ip"] for w in want.values() if w["ip"]]
    dup = sorted({ip for ip in ips if ips.count(ip) > 1})
    if dup:
        module.fail_json(msg="IPs declared for more than one MAC: %s" % dup)
    return want, absent


def main() -> None:
    """Ansible entry point."""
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
    p = module.params
    if not HAS_REQUESTS:
        module.fail_json(msg="requests is required on the controller")
    want, absent = _parse(module, p["leases"])

    web = Web(p["host"], p["user"], p["password"], p["timeout"])
    try:
        web.login()
        cleaned: list[str] = []
        if p["cleanup_unused"]:
            if module.check_mode:
                module.warn("cleanup_unused is skipped in check mode")
            else:
                cleaned = web.cleanup()
        devices = web.devices()
        current = _static(devices)
        leases = {m: w["ip"] for m, w in want.items() if w["ip"]}
        skipped = sorted(m for m in want if m not in devices and m not in leases)
        if skipped:
            module.warn("devices unknown to the box, names not set: %s" % skipped)
        names = {m: w["name"] for m, w in want.items() if w["name"] and m not in skipped}
        missing = sorted(m for m in want if m not in devices and m in leases)
        if missing and not p["create_missing"]:
            module.fail_json(msg="devices unknown to the box (create_missing=false): %s" % missing)
        target = {m: ip for m, ip in current.items() if (not p["purge"] or (m in want and m not in leases)) and m not in absent}
        target.update(leases)
        created = missing
        added = sorted(m for m in leases if m in devices and m not in current)
        changed = sorted(m for m in leases if m in current and current[m] != leases[m])
        renamed = sorted(m for m in names if m in devices and _shown(devices[m]) != names[m])
        purged = sorted(m for m in current if m not in target and m not in absent)
        before_names = {m: _shown(devices.get(m)) for m in names}
        deleted = sorted(m for m in absent if m in devices)
        removed: list[str] = []
        if p["purge_mode"] == "delete":
            deleted = sorted(set(deleted) | set(purged))
        else:
            removed = purged
        result = dict(
            changed=bool(cleaned or created or added or changed or renamed or removed or deleted),
            cleaned=cleaned,
            created=created,
            added=added,
            changed_leases=changed,
            renamed=renamed,
            skipped_names=skipped,
            removed=removed,
            deleted=deleted,
            leases=current,
        )
        if not result["changed"]:
            module.exit_json(**result)
        result["diff"] = dict(before=_render(current, before_names, []), after=_render(target, names, deleted))
        if module.check_mode or not (created or added or changed or renamed or removed or deleted):
            module.exit_json(**result)
        for m in deleted:
            web.delete(devices[m]["uid"])
        for m in removed:
            web.put(devices[m]["uid"], {"static_dhcp": "0"})
        for m in added + changed:
            web.put(devices[m]["uid"], {"static_dhcp": "1", "ip": leases[m]})
        for m in renamed:
            web.put(devices[m]["uid"], {"name": names[m], "friendly_name": names[m]})
        for m in created:
            web.create(m, leases[m], names.get(m, m))
        got: dict[str, Device] = {}
        got_names: dict[str, str] = {}
        for _ in range(5):
            got = web.devices()
            got_names = {m: _shown(got.get(m)) for m in names}
            if _static(got) == target and got_names == names and not set(deleted) & set(got):
                break
            time.sleep(1)
        result["leases"] = _static(got)
        leftover = sorted(set(deleted) & set(got))
        if result["leases"] != target or got_names != names or leftover:
            result["diff"] = dict(before=_render(target, names, []), after=_render(result["leases"], got_names, []))
            module.fail_json(msg="FRITZ!Box did not apply the leases or names (diff: wanted -> read back; devices not deleted: %s)" % leftover, **result)
    except (FritzError, requests.RequestException, ET.ParseError) as e:
        module.fail_json(msg="web UI on %s: %s" % (p["host"], e))
    finally:
        web.logout()
    module.exit_json(**result)


if __name__ == "__main__":
    main()
