"""Tests for networkmgmt.fritzbox (TR-064 and web UI fully mocked)."""

import ipaddress

import pytest

from networkmgmt.fritzbox import facts as fb_facts
from networkmgmt.fritzbox.leases import LeaseReconcileError, parse_leases, reconcile_leases
from networkmgmt.fritzbox.routes import SERVICE, RouteReconcileError, read_routes, reconcile_routes
from networkmgmt.fritzbox.web import Device, DeviceState, FritzError, FritzWeb


class FakeFC:
    """Layer3Forwarding1 with entries as dicts; new entries start disabled like on the box."""

    def __init__(self, entries, apply=True):
        self.entries = [dict(e) for e in entries]
        self.apply = apply
        self.calls = []

    def call_action(self, service, action, **kw):
        assert service == SERVICE
        self.calls.append(action)
        if action == "GetForwardNumberOfEntries":
            return {"NewForwardNumberOfEntries": len(self.entries)}
        if action == "GetGenericForwardingEntry":
            e = self.entries[kw["NewForwardingIndex"]]
            net = ipaddress.IPv4Network(e["dest"])
            return {
                "NewDestIPAddress": str(net.network_address),
                "NewDestSubnetMask": str(net.netmask),
                "NewGatewayIPAddress": e["gateway"],
                "NewEnable": int(e["enabled"]),
            }
        if not self.apply:
            return {}
        dest = str(ipaddress.IPv4Network(f"{kw['NewDestIPAddress']}/{kw['NewDestSubnetMask']}"))
        if action == "DeleteForwardingEntry":
            self.entries = [e for e in self.entries if e["dest"] != dest]
        elif action == "AddForwardingEntry":
            self.entries.append({"dest": dest, "gateway": kw["NewGatewayIPAddress"], "enabled": False})
        elif action == "SetForwardingEntryEnable":
            for e in self.entries:
                if e["dest"] == dest:
                    e["enabled"] = True
        return {}


class TestRoutes:
    def test_read_prefers_enabled_duplicate(self):
        fc = FakeFC(
            [
                {"dest": "10.1.0.0/16", "gateway": "192.168.178.9", "enabled": False},
                {"dest": "10.1.0.0/16", "gateway": "192.168.178.2", "enabled": True},
            ]
        )
        assert read_routes(fc) == {"10.1.0.0/16": {"gateway": "192.168.178.2", "enabled": True}}

    def test_add_enable_and_idempotent(self):
        fc = FakeFC([{"dest": "10.2.0.0/16", "gateway": "192.168.178.2", "enabled": False}])
        want = [
            {"dest": "10.1.0.0/16", "gateway": "192.168.178.2"},
            {"dest": "10.2.0.0/16", "gateway": "192.168.178.2"},
        ]
        res = reconcile_routes(fc, want)
        assert res.routes_added == ["10.1.0.0/16"] and res.routes_enabled == ["10.2.0.0/16"]
        assert all(e["enabled"] for e in fc.entries)
        assert not reconcile_routes(fc, want).changed

    def test_purge_and_dry_run(self):
        fc = FakeFC([{"dest": "10.9.0.0/16", "gateway": "192.168.178.2", "enabled": True}])
        res = reconcile_routes(fc, [], purge=True, dry_run=True)
        assert res.routes_deleted == ["10.9.0.0/16"] and "10.9.0.0/16" in res.before and fc.entries
        reconcile_routes(fc, [], purge=True)
        assert fc.entries == []

    def test_readback_mismatch(self):
        with pytest.raises(RouteReconcileError) as err:
            reconcile_routes(FakeFC([], apply=False), [{"dest": "10.1.0.0/16", "gateway": "192.168.178.2"}])
        assert "10.1.0.0/16" in err.value.result.before

    @pytest.mark.parametrize(
        "route",
        [
            {"dest": "10.1.0.0/16"},
            {"dest": "x", "gateway": "1.2.3.4"},
            {"dest": "10.0.0.0/8", "gateway": "1.1.1.1", "metric": 1},
        ],
    )
    def test_invalid(self, route):
        with pytest.raises(ValueError):
            reconcile_routes(FakeFC([]), [route])


def dev(uid, name, ip="", static=False, friendly=None):
    return Device(uid=uid, name=name, friendly=friendly or name, ip=ip, static=static)


class FakeWeb:
    def __init__(self, devices, apply=True):
        self.devs = dict(devices)
        self.apply = apply
        self.calls = []
        self.next_uid = 900

    def devices(self):
        return {m: dict(d) for m, d in self.devs.items()}

    def _by_uid(self, uid):
        return next(m for m, d in self.devs.items() if d["uid"] == uid)

    def put(self, uid, body):
        self.calls.append(("put", uid, body))
        if not self.apply:
            return
        d = self.devs[self._by_uid(uid)]
        if "static_dhcp" in body:
            d["static"] = body["static_dhcp"] == "1"
        if "ip" in body:
            d["ip"] = body["ip"]
        if "name" in body:
            d["name"], d["friendly"] = body["name"], body["friendly_name"]

    def create(self, mac, ip, name):
        self.calls.append(("create", mac))
        self.next_uid += 1
        self.devs[mac] = dev(f"landevice{self.next_uid}", name, ip, True)

    def delete(self, uid):
        self.calls.append(("delete", uid))
        del self.devs[self._by_uid(uid)]

    def cleanup(self):
        self.calls.append(("cleanup",))
        return []


A, B, C, D = "02:00:00:00:00:0a", "02:00:00:00:00:0b", "02:00:00:00:00:0c", "02:00:00:00:00:0d"


@pytest.fixture
def web():
    return FakeWeb(
        {
            A: dev("landevice1", "printer", "192.168.178.20", True),
            B: dev("landevice2", "Android-4", "192.168.178.30"),
            C: dev("landevice3", "old", "192.168.178.40", True),
        }
    )


class TestLeases:
    def test_parse_errors(self):
        for leases, match in [
            ([{"mac": "nope", "ip": "1.2.3.4"}], "invalid MAC"),
            ([{"mac": A, "ip": "1.2.3.4"}, {"mac": A, "name": "x"}], "twice"),
            ([{"mac": A}], "needs ip"),
            ([{"mac": A, "ip": "1.2.3.4"}, {"mac": B, "ip": "1.2.3.4"}], "more than one MAC"),
            ([{"mac": A, "state": "gone"}], "present or absent"),
            ([{"mac": A, "vlan": 1}], "unknown keys"),
        ]:
            with pytest.raises(ValueError, match=match):
                parse_leases(leases)
        want, absent = parse_leases([{"mac": A.upper(), "ip": "192.168.178.20"}, {"mac": B, "state": "absent"}])
        assert want == {A: {"ip": "192.168.178.20", "name": None}} and absent == {B}

    def test_add_rename_create(self, web):
        leases = [
            {"mac": A, "ip": "192.168.178.20", "name": "printer"},
            {"mac": B, "ip": "192.168.178.31", "name": "pixel"},
            {"mac": D, "ip": "192.168.178.50", "name": "camera"},
        ]
        res = reconcile_leases(web, leases)
        assert res.added == [B] and res.renamed == [B] and res.created == [D]
        assert res.leases == {A: "192.168.178.20", B: "192.168.178.31", C: "192.168.178.40", D: "192.168.178.50"}
        assert not reconcile_leases(web, leases).changed

    def test_name_only_skips_unknown(self, web):
        res = reconcile_leases(web, [{"mac": D, "name": "ghost"}, {"mac": B, "name": "pixel"}])
        assert res.skipped_names == [D] and res.renamed == [B] and res.warnings

    def test_purge_disable_and_delete(self, web):
        res = reconcile_leases(web, [{"mac": A, "ip": "192.168.178.20"}], purge=True)
        assert res.removed == [C] and not web.devs[C]["static"] and C in web.devs
        web.devs[C]["static"] = True
        res = reconcile_leases(web, [{"mac": A, "ip": "192.168.178.20"}], purge=True, purge_mode="delete")
        assert res.deleted == [C] and C not in web.devs

    def test_absent_and_dry_run(self, web):
        res = reconcile_leases(web, [{"mac": C, "state": "absent"}], cleanup_unused=True, dry_run=True)
        assert res.deleted == [C] and res.warnings and web.calls == []

    def test_create_missing_false(self, web):
        with pytest.raises(ValueError, match="create_missing"):
            reconcile_leases(web, [{"mac": D, "ip": "192.168.178.50"}], create_missing=False)

    def test_readback_mismatch(self, web, monkeypatch):
        monkeypatch.setattr("networkmgmt.fritzbox.leases.time.sleep", lambda s: None)
        web.apply = False
        with pytest.raises(LeaseReconcileError) as err:
            reconcile_leases(web, [{"mac": B, "ip": "192.168.178.31"}])
        assert "192.168.178.31" in err.value.result.before


class TestFacts:
    def test_unknown_subset(self, monkeypatch):
        monkeypatch.setattr(fb_facts, "HAS_FRITZCONNECTION", True)
        with pytest.raises(ValueError, match="unknown subsets"):
            fb_facts.read_facts("192.168.178.1", "u", "p", ["device", "nope"])

    def test_failing_subset_lands_in_unavailable(self, monkeypatch):
        monkeypatch.setattr(fb_facts, "HAS_FRITZCONNECTION", True)
        monkeypatch.setattr(fb_facts, "connect", lambda *a: object())

        def boom(fc, unavailable):
            raise RuntimeError("no WAN service")

        monkeypatch.setattr(fb_facts, "gather_wan", boom)
        monkeypatch.setattr(fb_facts, "gather_device", lambda fc, u: {"model": "FRITZ!Box 7590"})
        got = fb_facts.read_facts("192.168.178.1", "u", "p", ["device", "wan"])
        assert got["device"] == {"model": "FRITZ!Box 7590"} and "no WAN service" in got["unavailable"]["wan"]


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def raise_for_status(self):
        pass

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeHttp:
    def __init__(self, get_status=200, confirm=True):
        self.get_status, self.confirm, self.posts, self.gets = get_status, confirm, [], 0

    def get(self, url, **kw):
        self.gets += 1
        return FakeResponse(self.get_status, {})

    def post(self, url, data=None, **kw):
        self.posts.append(dict(data))
        return FakeResponse(200, {"data": {"delete": "ok"}} if self.confirm and "confirmed" in data else {"data": {}})


class TestRepeaterDelete:
    def make(self, monkeypatch, http, states):
        w = FritzWeb("192.0.2.1", "", "pw", 5)
        w.sid, w.http = "s", http
        monkeypatch.setattr(w, "device_states", lambda: states)
        deleted = []
        monkeypatch.setattr(w, "delete", lambda uid: deleted.append(uid))
        return w, deleted

    def test_prune_uses_netdev_without_rest(self, monkeypatch):
        states = {
            A: DeviceState(uid="landevice1", name="PC-A", active=False, deleteable=True),
            B: DeviceState(uid="landevice2", name="PC-B", active=True, deleteable=True),
            C: DeviceState(uid="landevice3", name="kept", active=False, deleteable=True),
            D: DeviceState(uid="landevice4", name="self", active=False, deleteable=False),
        }
        http = FakeHttp(get_status=503)
        w, deleted = self.make(monkeypatch, http, states)
        assert w.prune({C}, dry_run=True) == [A] and http.posts == []
        assert w.prune({C}) == [A]
        assert deleted == [] and [p["delete"] for p in http.posts] == ["landevice1", "landevice1"]
        assert "confirmed" in http.posts[1] and http.gets == 1

    def test_remove_prefers_rest(self, monkeypatch):
        w, deleted = self.make(monkeypatch, FakeHttp(get_status=200), {})
        w.remove("landevice7", "x")
        assert deleted == ["landevice7"]

    def test_netdev_unconfirmed_raises(self, monkeypatch):
        w, _ = self.make(monkeypatch, FakeHttp(get_status=503, confirm=False), {})
        with pytest.raises(FritzError):
            w.remove("landevice7", "x")
