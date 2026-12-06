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
  - fritzconnection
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

import hashlib
import ipaddress
import json
import re
import urllib.parse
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

try:
    from fritzconnection import FritzConnection

    HAS_FRITZCONNECTION = True
except ImportError:
    HAS_FRITZCONNECTION = False

Subset = Literal["device", "wan", "lan", "port_mappings", "routes", "wlan", "hosts", "static_leases", "dyndns", "telephony"]
SUBSETS: list[Subset] = ["device", "wan", "lan", "port_mappings", "routes", "wlan", "hosts", "static_leases", "dyndns", "telephony"]
WEB_SUBSETS: set[Subset] = {"static_leases", "telephony"}
MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")
SECRET_RE = re.compile(r"(pass|secret|token|cred|user|auth|key)", re.I)
LEASE_QUERY = "network=landevice:settings/landevice/list(name,ip,mac,UID,static_dhcp)"
DEVICE_TYPES = {"fon": "FON-Analog", "dect": "DECT", "ipphone": "IP-Telefon", "tam": "Anrufbeantworter", "isdn": "ISDN", "fax": "Fax", "door": "Tuersprechanlage"}

Scalar = str | int | bool | None
Row = dict[str, Scalar]
Tr064Answer = dict[str, str | int | bool]


class Route(TypedDict):
    """One TR-064 forwarding entry, disabled duplicates included."""

    dest: str
    gateway: str
    enabled: bool


class StaticLease(TypedDict):
    """A device with "always assign the same IPv4 address"; the box keeps some without MAC."""

    mac: str | None
    ip: str
    name: str


class Number(TypedDict):
    """A telephone number configured on the box."""

    number: str | None
    msn: str | None
    type: str | None
    provider: str | None
    registered: bool | None
    active: bool | None
    name: str | None


class PhoneDevice(TypedDict):
    """A telephony end device and its number assignment."""

    name: str | None
    type: str | None
    port: str | None
    intern: str | None
    model: str | None
    active: bool | None
    outgoing_number: str | None
    incoming_numbers: list[str]
    ring_all: bool


class Telephony(TypedDict):
    """Numbers, devices and the TR-064-only telephony lists."""

    country_code: str | None
    area_code: str | None
    numbers: list[Number]
    devices: list[PhoneDevice]
    dect: list[Row]
    answering_machines: list[Row]
    phonebooks: list[Row]


class FritzError(Exception):
    """Unexpected answer from the FRITZ!Box web UI."""


class Web:
    """Session on the FRITZ!Box web UI (login_sid.lua, query.lua, data.lua)."""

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

    def query(self, query: str) -> dict[str, list[dict[str, str]]]:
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
            raise FritzError("unexpected query.lua answer: %s" % e)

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


def _call(fc: "FritzConnection", unavailable: dict[str, str], service: str, action: str, **kwargs: str | int) -> Tr064Answer | None:
    """Call a TR-064 action and record a failure instead of raising.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects ``service.action`` -> error.
        service: Service name, e.g. ``DeviceInfo1``.
        action: Action name.
        **kwargs: Input arguments of the action.

    Returns:
        The answer, or None if the service is missing or the call failed.
    """
    if service not in fc.services:
        return None
    try:
        return fc.call_action(service, action, **kwargs)
    except Exception as e:
        unavailable["%s.%s" % (service, action)] = "%s: %s" % (type(e).__name__, str(e)[:160])
        return None


def _bool(value: str | int | bool | None) -> bool | None:
    """Convert a TR-064/web flag ("0"/"1"/"True"/1/True) to bool.

    Args:
        value: Raw flag.

    Returns:
        The flag, or None if unset.
    """
    if value is None or value == "":
        return None
    return str(value).lower() in ("1", "true", "yes", "on")


def _int(value: str | int | None) -> int | None:
    """Convert a numeric TR-064 value.

    Args:
        value: Raw value.

    Returns:
        The integer, or None if empty or not numeric.
    """
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _pick(answer: Tr064Answer | None, fields: dict[str, str]) -> Row:
    """Copy whitelisted fields of a TR-064 answer under new names.

    Args:
        answer: TR-064 answer or None.
        fields: Fact name -> TR-064 argument name.

    Returns:
        The renamed fields; missing ones are None.
    """
    answer = answer or {}
    return {name: answer.get(arg) for name, arg in fields.items()}


def _items(xml: str) -> list[dict[str, str]]:
    """Parse an AVM ``<List><Item>...`` document.

    Args:
        xml: The XML text.

    Returns:
        One dict per Item, child tag -> text.
    """
    try:
        return [{c.tag: c.text or "" for c in it} for it in ET.fromstring(xml).iter("Item")]
    except ET.ParseError:
        return []


def _wan_service(fc: "FritzConnection", unavailable: dict[str, str]) -> str | None:
    """Pick the WAN connection service that is up, preferring IP over PPP.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        ``WANIPConnection1``, ``WANPPPConnection1`` or None (repeaters).
    """
    present = [s for s in ("WANIPConnection1", "WANPPPConnection1") if s in fc.services]
    for service in present:
        info = _call(fc, unavailable, service, "GetInfo") or {}
        if info.get("NewConnectionStatus") == "Connected":
            return service
    return present[0] if present else None


def gather_device(fc: "FritzConnection", unavailable: dict[str, str]) -> Row:
    """Model, firmware, uptime, update state, NTP and remote access flags.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        The device facts.
    """
    info = _call(fc, unavailable, "DeviceInfo1", "GetInfo")
    device = _pick(info, {"model": "NewModelName", "firmware": "NewSoftwareVersion", "hardware": "NewHardwareVersion", "serial": "NewSerialNumber", "product_class": "NewProductClass"})
    device["uptime"] = _int((info or {}).get("NewUpTime"))
    ui = _call(fc, unavailable, "UserInterface1", "GetInfo") or {}
    device["update_available"] = _bool(ui.get("NewUpgradeAvailable"))
    device["update_state"] = ui.get("NewX_AVM-DE_UpdateState")
    time = _call(fc, unavailable, "Time1", "GetInfo") or {}
    device["ntp_servers"] = ",".join(s for s in (time.get("NewNTPServer1"), time.get("NewNTPServer2")) if s) or None
    remote = _call(fc, unavailable, "X_AVM-DE_RemoteAccess1", "GetInfo") or {}
    device["remote_access_enabled"] = _bool(remote.get("NewEnabled"))
    device["remote_access_port"] = _int(remote.get("NewPort"))
    device["letsencrypt_state"] = remote.get("NewLetsEncryptState")
    device["myfritz_enabled"] = _bool((_call(fc, unavailable, "X_AVM-DE_MyFritz1", "GetInfo") or {}).get("NewEnabled"))
    device["upnp_enabled"] = _bool((_call(fc, unavailable, "X_AVM-DE_UPnP1", "GetInfo") or {}).get("NewEnable"))
    return device


def gather_wan(fc: "FritzConnection", unavailable: dict[str, str]) -> Row:
    """Access type, connection state and external addresses.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        The WAN facts; connection fields are None on repeaters.
    """
    link = _call(fc, unavailable, "WANCommonIFC1", "GetCommonLinkProperties")
    wan = _pick(link, {"access_type": "NewWANAccessType", "physical_link_status": "NewPhysicalLinkStatus"})
    service = _wan_service(fc, unavailable)
    wan["service"] = service
    info = _call(fc, unavailable, service, "GetInfo") if service else None
    wan.update(_pick(info, {"connection_type": "NewConnectionType", "status": "NewConnectionStatus", "external_ipv4": "NewExternalIPAddress", "dns_servers": "NewDNSServers"}))
    wan["nat"] = _bool((info or {}).get("NewNATEnabled"))
    wan["uptime"] = _int((info or {}).get("NewUptime"))
    v6 = _call(fc, unavailable, "WANIPConn1", "X_AVM_DE_GetExternalIPv6Address") if service else None
    wan["external_ipv6"] = (v6 or {}).get("NewExternalIPv6Address") or None
    prefix = _call(fc, unavailable, "WANIPConn1", "X_AVM_DE_GetIPv6Prefix") if service else None
    wan["ipv6_prefix"] = "%s/%s" % (prefix["NewIPv6Prefix"], prefix["NewPrefixLength"]) if prefix and _int(prefix.get("NewPrefixLength")) else None
    return wan


def gather_lan(fc: "FritzConnection", unavailable: dict[str, str]) -> Row:
    """DHCP server and LAN parameters.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        The LAN facts.
    """
    info = _call(fc, unavailable, "LANHostConfigManagement1", "GetInfo")
    lan = _pick(
        info,
        {
            "dhcp_min_address": "NewMinAddress",
            "dhcp_max_address": "NewMaxAddress",
            "subnet_mask": "NewSubnetMask",
            "dns_servers": "NewDNSServers",
            "routers": "NewIPRouters",
            "domain_name": "NewDomainName",
        },
    )
    lan["dhcp_server_enabled"] = _bool((info or {}).get("NewDHCPServerEnable"))
    return lan


def gather_port_mappings(fc: "FritzConnection", unavailable: dict[str, str]) -> list[Row]:
    """IPv4 port forwardings of the active WAN connection.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        One row per forwarding.
    """
    service = _wan_service(fc, unavailable)
    if not service:
        return []
    count = _int((_call(fc, unavailable, service, "GetPortMappingNumberOfEntries") or {}).get("NewPortMappingNumberOfEntries")) or 0
    rows: list[Row] = []
    for idx in range(count):
        e = _call(fc, unavailable, service, "GetGenericPortMappingEntry", NewPortMappingIndex=idx)
        if not e:
            continue
        row = _pick(e, {"description": "NewPortMappingDescription", "protocol": "NewProtocol", "internal_client": "NewInternalClient", "remote_host": "NewRemoteHost"})
        row["external_port"] = _int(e.get("NewExternalPort"))
        row["internal_port"] = _int(e.get("NewInternalPort"))
        row["enabled"] = _bool(e.get("NewEnabled"))
        rows.append(row)
    return rows


def gather_routes(fc: "FritzConnection", unavailable: dict[str, str]) -> list[Route]:
    """Static IPv4 routes, disabled duplicates included.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        The routes in box order.
    """
    count = _int((_call(fc, unavailable, "Layer3Forwarding1", "GetForwardNumberOfEntries") or {}).get("NewForwardNumberOfEntries")) or 0
    routes: list[Route] = []
    for idx in range(count):
        e = _call(fc, unavailable, "Layer3Forwarding1", "GetGenericForwardingEntry", NewForwardingIndex=idx)
        if e:
            net = ipaddress.IPv4Network("%s/%s" % (e["NewDestIPAddress"], e["NewDestSubnetMask"]), strict=False)
            routes.append(Route(dest=str(net), gateway=str(e["NewGatewayIPAddress"]), enabled=bool(_bool(e["NewEnable"]))))
    return routes


def gather_wlan(fc: "FritzConnection", unavailable: dict[str, str]) -> list[Row]:
    """WLAN interfaces without keys.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        One row per WLANConfiguration service.
    """
    rows: list[Row] = []
    for service in sorted((s for s in fc.services if re.fullmatch(r"WLANConfiguration\d+", s)), key=lambda s: int(s[17:])):
        info = _call(fc, unavailable, service, "GetInfo")
        if not info:
            continue
        row: Row = {"interface": service}
        row.update(_pick(info, {"ssid": "NewSSID", "bssid": "NewBSSID", "standard": "NewStandard", "status": "NewStatus", "beacon_type": "NewBeaconType"}))
        row["enabled"] = _bool(info.get("NewEnable"))
        row["channel"] = _int(info.get("NewChannel"))
        ext = _call(fc, unavailable, service, "X_AVM-DE_GetWLANExtInfo") or {}
        row["band_mhz"] = _int(ext.get("NewX_AVM-DE_FrequencyBand"))
        row["ap_type"] = ext.get("NewX_AVM-DE_APType")
        row["clients"] = _int((_call(fc, unavailable, service, "GetTotalAssociations") or {}).get("NewTotalAssociations"))
        rows.append(row)
    return rows


def gather_hosts(fc: "FritzConnection", unavailable: dict[str, str], timeout: float) -> list[Row]:
    """All hosts the box knows, from the host list XML.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.
        timeout: HTTP timeout for the XML download.

    Returns:
        One row per host, sorted by IP; hosts without IP come last.
    """
    path = (_call(fc, unavailable, "Hosts1", "X_AVM-DE_GetHostListPath") or {}).get("NewX_AVM-DE_HostListPath")
    if not path:
        return []
    r = fc.session.get("%s:%s%s" % (fc.address, fc.port, path), timeout=timeout)
    r.raise_for_status()
    rows: list[Row] = []
    for h in _items(r.text):
        rows.append(
            {
                "ip": h.get("IPAddress") or None,
                "mac": (h.get("MACAddress") or "").lower() or None,
                "name": h.get("HostName") or None,
                "active": _bool(h.get("Active")),
                "interface": h.get("InterfaceType") or None,
                "guest": _bool(h.get("X_AVM-DE_Guest")),
            }
        )

    def key(row: Row) -> tuple[bool, int]:
        try:
            return (False, int(ipaddress.IPv4Address(str(row["ip"]))))
        except ValueError:
            return (True, 0)

    return sorted(rows, key=key)


def gather_static_leases(web: Web) -> list[StaticLease]:
    """Devices with a fixed IPv4 address (not exposed by TR-064).

    Args:
        web: Logged-in web session.

    Returns:
        The static leases sorted by IP.
    """
    leases: list[StaticLease] = []
    for d in web.query(LEASE_QUERY).get("network", []):
        mac = (d.get("mac") or "").lower()
        if str(d.get("static_dhcp")) == "1":
            leases.append(StaticLease(mac=mac if MAC_RE.match(mac) else None, ip=d.get("ip") or "", name=d.get("name") or ""))
    return sorted(leases, key=lambda lease: int(ipaddress.IPv4Address(lease["ip"])) if lease["ip"] else 0)


def _strip_url(url: str | None) -> str | None:
    """Remove userinfo and secret-looking query values from a DynDNS update URL.

    Args:
        url: Update URL as stored on the box.

    Returns:
        The URL safe for facts and logs.
    """
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    query = [(k, "<redacted>" if SECRET_RE.search(k) and not v.startswith("<") else v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, urllib.parse.urlencode(query, safe="<>"), parts.fragment))


def gather_dyndns(fc: "FritzConnection", unavailable: dict[str, str]) -> Row:
    """DynDNS configuration without the account.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.

    Returns:
        The DynDNS facts.
    """
    info = _call(fc, unavailable, "X_AVM-DE_RemoteAccess1", "GetDDNSInfo")
    dyndns = _pick(info, {"domain": "NewDomain", "mode": "NewMode", "provider": "NewProviderName", "status_ipv4": "NewStatusIPv4", "status_ipv6": "NewStatusIPv6"})
    dyndns["enabled"] = _bool((info or {}).get("NewEnabled"))
    dyndns["update_url"] = _strip_url((info or {}).get("NewUpdateURL"))
    return dyndns


def _js_value(html: str, marker: str) -> list[dict[str, str | bool | list[str]]] | None:
    """Decode the JSON literal after ``marker`` in a data.lua page.

    Args:
        html: Page body.
        marker: Text right before the literal, e.g. ``gFonNums =``.

    Returns:
        The decoded value, or None if absent or not JSON.
    """
    i = html.find(marker)
    if i < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(html[i + len(marker) :].lstrip())[0]
    except ValueError:
        return None


def gather_telephony(fc: "FritzConnection", unavailable: dict[str, str], web: Web | None) -> Telephony:
    """Numbers, end devices and their assignment; no SIP data.

    The number/device mapping comes from data.lua; without a web session the TR-064 lists are used instead.

    Args:
        fc: Open TR-064 connection.
        unavailable: Collects call failures.
        web: Logged-in web session, or None.

    Returns:
        The telephony facts.
    """
    voip = "X_VoIP1"
    tr_numbers = _items(str((_call(fc, unavailable, voip, "X_AVM-DE_GetNumbers") or {}).get("NewNumberList", "")))
    country = (_call(fc, unavailable, voip, "X_AVM-DE_GetVoIPCommonCountryCode") or {}).get("NewX_AVM-DE_LKZ")
    area = (_call(fc, unavailable, voip, "X_AVM-DE_GetVoIPCommonAreaCode") or {}).get("NewX_AVM-DE_OKZ")

    web_numbers: list[dict[str, str | bool | list[str]]] = []
    web_devices: list[dict[str, str | bool | list[str]]] = []
    if web:
        for page, marker in (("numLi", "gFonNums ="), ("telDev", "fonDevices:")):
            try:
                value = _js_value(web.page(page), marker)
            except requests.RequestException as e:
                unavailable["data.lua %s" % page] = str(e)[:160]
                continue
            if value is None:
                unavailable["data.lua %s" % page] = "no %s" % marker.rstrip(" =:")
            elif page == "numLi":
                web_numbers = value
            else:
                web_devices = value

    numbers: list[Number] = [
        Number(
            number=str(n.get("number") or "") or None,
            msn=str(n.get("msnnum") or "") or None,
            type=str(n.get("type") or "") or None,
            provider=str(n.get("providername") or n.get("provider_id") or "") or None,
            registered=_bool(n.get("registered")),
            active=_bool(n.get("active")),
            name=str(n.get("name") or "") or None,
        )
        for n in web_numbers
    ]
    if not numbers:
        numbers = [Number(number=n.get("Number"), msn=None, type=n.get("Type"), provider=None, registered=None, active=None, name=n.get("Name") or None) for n in tr_numbers]

    sip2num = {str(n.get("id") or "").upper(): str(n.get("number")) for n in web_numbers if n.get("id")}
    msn2num = {str(n.get("msnnum")): str(n.get("number")) for n in web_numbers if n.get("msnnum")}
    devices: list[PhoneDevice] = []
    for d in web_devices:
        if d.get("noDevice"):
            continue
        incoming = [sip2num.get(str(x), msn2num.get(str(x), str(x))) for x in d.get("incoming") or []]
        devices.append(
            PhoneDevice(
                name=str(d.get("name") or "") or None,
                type=DEVICE_TYPES.get(str(d.get("type")), str(d.get("type") or "") or None),
                port=str(d.get("portname") or "") or None,
                intern=str(d.get("intern") or "") or None,
                model=str(d.get("model") or d.get("manufacturer") or "") or None,
                active=_bool(d.get("active")),
                outgoing_number=str(d.get("outgoing") or "") or None,
                incoming_numbers=[x for x in incoming if x],
                ring_all=bool(d.get("allin")),
            )
        )

    dect: list[Row] = []
    for idx in range(_int((_call(fc, unavailable, "X_AVM-DE_Dect1", "GetNumberOfDectEntries") or {}).get("NewNumberOfEntries")) or 0):
        e = _call(fc, unavailable, "X_AVM-DE_Dect1", "GetGenericDectEntry", NewIndex=idx)
        if e:
            row = _pick(e, {"id": "NewID", "name": "NewName", "model": "NewModel"})
            row["active"] = _bool(e.get("NewActive"))
            row["update_available"] = _bool(e.get("NewUpdateAvailable"))
            dect.append(row)
    if not devices:
        clients = _int((_call(fc, unavailable, voip, "X_AVM-DE_GetNumberOfClients") or {}).get("NewX_AVM-DE_NumberOfClients")) or 0
        for idx in range(clients):
            c = _call(fc, unavailable, voip, "X_AVM-DE_GetClient3", **{"NewX_AVM-DE_ClientIndex": idx})
            if c:
                inc = [x for x in str(c.get("NewX_AVM-DE_InComingNumbers") or "").split(",") if x]
                devices.append(PhoneDevice(name=c.get("NewX_AVM-DE_PhoneName"), type="IP-Telefon", port="LAN/WLAN", intern=str(c.get("NewX_AVM-DE_InternalNumber") or "") or None,
                                           model=None, active=None, outgoing_number=c.get("NewX_AVM-DE_OutGoingNumber") or None, incoming_numbers=inc, ring_all=False))
        for x in dect:
            devices.append(PhoneDevice(name=x["name"], type="DECT", port=None, intern=None, model=x["model"], active=x["active"], outgoing_number=None, incoming_numbers=[], ring_all=False))

    tams: list[Row] = []
    for it in _items(str((_call(fc, unavailable, "X_AVM-DE_TAM1", "GetList") or {}).get("NewTAMList", ""))):
        idx = _int(it.get("Index")) or 0
        t = _call(fc, unavailable, "X_AVM-DE_TAM1", "GetInfo", NewIndex=idx) or {}
        name = it.get("DisplayName") or t.get("NewName")
        enabled = _bool(it.get("Enable") or t.get("NewEnable"))
        if name or enabled:
            tams.append({"index": idx, "name": name, "enabled": enabled, "phone_numbers": t.get("NewPhoneNumbers") or None})

    books: list[Row] = []
    ids = str((_call(fc, unavailable, "X_AVM-DE_OnTel1", "GetPhonebookList") or {}).get("NewPhonebookList", ""))
    for pid in (x for x in ids.split(",") if x):
        pb = _call(fc, unavailable, "X_AVM-DE_OnTel1", "GetPhonebook", NewPhonebookID=int(pid)) or {}
        books.append({"id": int(pid), "name": pb.get("NewPhonebookName")})

    return Telephony(country_code=country, area_code=area, numbers=numbers, devices=devices, dect=dect, answering_machines=tams, phonebooks=books)


def connect(host: str, user: str, password: str, timeout: float) -> "FritzConnection":
    """Open TR-064, TLS first, plain HTTP as fallback.

    Args:
        host: FRITZ!Box IP or hostname.
        user: TR-064 user name.
        password: Password of ``user``.
        timeout: Per-request timeout in seconds.

    Returns:
        The connection.

    Raises:
        Exception: The error of the plain-HTTP attempt if both fail.
    """
    try:
        return FritzConnection(address=host, user=user, password=password, use_tls=True, timeout=timeout)
    except Exception:
        return FritzConnection(address=host, user=user, password=password, use_tls=False, timeout=timeout)


def main() -> None:
    """Ansible entry point."""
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
    p = module.params
    if not (HAS_FRITZCONNECTION and HAS_REQUESTS):
        module.fail_json(msg="fritzconnection and requests are required on the controller")
    subsets: list[Subset] = [s for s in SUBSETS if s in p["gather_subset"]]

    try:
        fc = connect(p["host"], p["user"], p["password"], p["timeout"])
    except Exception as e:
        module.fail_json(msg="TR-064 on %s: %s" % (p["host"], e))

    unavailable: dict[str, str] = {}
    web: Web | None = None
    if WEB_SUBSETS & set(subsets):
        web = Web(p["host"], p["user"], p["password"], p["timeout"])
        try:
            web.login()
        except (FritzError, requests.RequestException, ET.ParseError) as e:
            unavailable["web login"] = str(e)[:160]
            web = None

    facts: dict[str, object] = {}
    try:
        for subset in subsets:
            try:
                if subset == "device":
                    facts[subset] = gather_device(fc, unavailable)
                elif subset == "wan":
                    facts[subset] = gather_wan(fc, unavailable)
                elif subset == "lan":
                    facts[subset] = gather_lan(fc, unavailable)
                elif subset == "port_mappings":
                    facts[subset] = gather_port_mappings(fc, unavailable)
                elif subset == "routes":
                    facts[subset] = gather_routes(fc, unavailable)
                elif subset == "wlan":
                    facts[subset] = gather_wlan(fc, unavailable)
                elif subset == "hosts":
                    facts[subset] = gather_hosts(fc, unavailable, p["timeout"])
                elif subset == "static_leases":
                    if web:
                        facts[subset] = gather_static_leases(web)
                    else:
                        unavailable[subset] = "no web session"
                elif subset == "dyndns":
                    facts[subset] = gather_dyndns(fc, unavailable)
                elif subset == "telephony":
                    facts[subset] = gather_telephony(fc, unavailable, web)
            except Exception as e:
                unavailable[subset] = "%s: %s" % (type(e).__name__, str(e)[:160])
    finally:
        if web:
            web.logout()

    facts["unavailable"] = unavailable
    module.exit_json(changed=False, ansible_facts={"fritzbox": facts})


if __name__ == "__main__":
    main()
