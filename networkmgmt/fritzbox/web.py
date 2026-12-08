"""Session on the AVM FRITZ!Box web UI: login (PBKDF2 or MD5 challenge), query.lua, data.lua and the
landevice REST API (``/api/v0/generic/landevice``), which TR-064 lacks for static leases and device names.
"""

import hashlib
import re
import xml.etree.ElementTree as ET
from typing import Any, Literal, TypedDict

import requests
import urllib3

MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")
DEVICE_QUERY = "network=landevice:settings/landevice/list(name,friendly_name,ip,mac,UID,static_dhcp)"
STATE_QUERY = "network=landevice:settings/landevice/list(UID,name,mac,active,deleteable)"
API = "/api/v0/generic/landevice/landevice"
CLEANUP_API = "/api/v0/generic/landevice"


class Device(TypedDict):
    """A device from the box's device list."""

    uid: str
    name: str
    friendly: str
    ip: str
    static: bool


class DeviceState(TypedDict):
    """Activity and deletability of a device, also readable on repeaters."""

    uid: str
    name: str
    active: bool
    deleteable: bool


class FritzError(Exception):
    """Unexpected answer from the FRITZ!Box."""


class FritzWeb:
    """Session on the FRITZ!Box web UI (login_sid.lua, query.lua, data.lua, landevice REST API)."""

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
        self._rest: bool | None = None
        self.http = requests.Session()
        self.http.verify = False
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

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
        answer = ET.fromstring(
            self.http.post(url, data={"username": self.user, "response": response}, timeout=self.timeout).content
        )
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

    def query(self, query: str) -> Any:
        """Run a query.lua request.

        Args:
            query: Query string after the SID, e.g. ``network=landevice:...``.

        Returns:
            The decoded JSON answer.

        Raises:
            FritzError: The answer is not JSON.
        """
        r = self.http.get("%s/query.lua?sid=%s&%s" % (self.base, self.sid, query), timeout=self.timeout)
        r.raise_for_status()
        try:
            return r.json()
        except ValueError as e:
            raise FritzError("unexpected query.lua answer: %s" % e) from e

    def page(self, name: str) -> str:
        """Fetch a data.lua page.

        Args:
            name: Page name, e.g. ``numLi``.

        Returns:
            The raw page body (HTML with embedded JS).
        """
        data = {"sid": self.sid, "page": name, "xhr": 1, "lang": "de", "no_sidrenew": ""}
        r = self.http.post(self.base + "/data.lua", data=data, timeout=self.timeout)
        r.raise_for_status()
        return r.text

    def devices(self) -> dict[str, Device]:
        """Read all devices that have a MAC.

        Returns:
            MAC (lower case) -> device.

        Raises:
            FritzError: The answer is not the expected JSON.
        """
        r = self.http.get("%s/query.lua?sid=%s&%s" % (self.base, self.sid, DEVICE_QUERY), timeout=self.timeout)
        r.raise_for_status()
        try:
            rows = r.json()["network"]
        except (ValueError, KeyError) as e:
            raise FritzError("unexpected query.lua answer: %s" % e) from e
        devices: dict[str, Device] = {}
        for d in rows:
            mac = (d.get("mac") or "").lower()
            if MAC_RE.match(mac):
                devices[mac] = Device(
                    uid=d["UID"],
                    name=d.get("name") or "",
                    friendly=d.get("friendly_name") or "",
                    ip=d.get("ip") or "",
                    static=str(d.get("static_dhcp")) == "1",
                )
        return devices

    def _request(
        self, method: Literal["PUT", "POST", "DELETE"], path: str, body: dict[str, str] | None
    ) -> requests.Response:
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
        r = self.http.put(
            self.base + CLEANUP_API,
            json={"cleanup_landevices": "1"},
            headers={"AUTHORIZATION": "AVM-SID %s" % self.sid},
            timeout=self.timeout,
        )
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

    def device_states(self) -> dict[str, DeviceState]:
        """Read activity and deletability of all devices that have a MAC (works on repeaters, too).

        Returns:
            MAC (lower case) -> state.

        Raises:
            FritzError: The answer is not the expected JSON.
        """
        try:
            rows = self.query(STATE_QUERY)["network"]
        except (KeyError, TypeError) as e:
            raise FritzError("unexpected query.lua answer: %s" % e) from e
        states: dict[str, DeviceState] = {}
        for d in rows:
            mac = (d.get("mac") or "").lower()
            if MAC_RE.match(mac):
                states[mac] = DeviceState(
                    uid=d["UID"],
                    name=d.get("name") or "",
                    active=str(d.get("active")) == "1",
                    deleteable=str(d.get("deleteable") or "0") != "0",
                )
        return states

    def rest_available(self) -> bool:
        """Probe the landevice REST API once per session.

        FRITZ!OS 7.x has no ``/api/``; the Repeater 3000 on 8.25 answers every ``/api/`` path with
        503 ``ERR_CONNECT_FAIL``.

        Returns:
            True if a GET on the landevice collection answers 200.
        """
        if self._rest is None:
            try:
                r = self.http.get(
                    self.base + API, headers={"AUTHORIZATION": "AVM-SID %s" % self.sid}, timeout=self.timeout
                )
                self._rest = r.status_code == 200
            except requests.RequestException:
                self._rest = False
        return self._rest

    def delete_netdev(self, uid: str, name: str) -> None:
        """Delete a device through the data.lua ``netDev`` page, for boxes and repeaters without REST.

        Args:
            uid: Device UID (``landeviceNNN``).
            name: Device name as the box shows it.

        Raises:
            FritzError: The box did not confirm the deletion.
        """
        data = {
            "xhr": "1",
            "sid": self.sid,
            "lang": "de",
            "page": "netDev",
            "delete": uid,
            "deleteable": "true",
            "devname": name,
            "devtype": "unknown",
        }
        self.http.post(self.base + "/data.lua", data=data, timeout=self.timeout).raise_for_status()
        r = self.http.post(self.base + "/data.lua", data={**data, "confirmed": ""}, timeout=self.timeout)
        r.raise_for_status()
        try:
            ok = r.json().get("data", {}).get("delete") == "ok"
        except ValueError:
            ok = False
        if not ok:
            raise FritzError("data.lua netDev delete %s not confirmed" % uid)

    def remove(self, uid: str, name: str) -> None:
        """Delete a device over REST if the box offers it, otherwise over data.lua.

        Args:
            uid: Device UID (``landeviceNNN``).
            name: Device name as the box shows it.
        """
        if self.rest_available():
            self.delete(uid)
        else:
            self.delete_netdev(uid, name)

    def prune(self, keep: set[str], dry_run: bool = False) -> list[str]:
        """Delete every inactive, deletable device whose MAC is not in ``keep``.

        Meant for repeaters, which keep devices their mesh master has long forgotten: pass the master's
        MACs as ``keep``. Devices the master still knows come back from its mesh data after deletion.

        Args:
            keep: MACs (lower case) to leave alone.
            dry_run: Only report what would be deleted.

        Returns:
            MACs deleted (or due for deletion with ``dry_run``), sorted.

        Raises:
            FritzError: A deletion failed; earlier deletions stay done.
        """
        todo = {m: s for m, s in self.device_states().items() if m not in keep and not s["active"] and s["deleteable"]}
        if not dry_run:
            for s in todo.values():
                self.remove(s["uid"], s["name"])
        return sorted(todo)
