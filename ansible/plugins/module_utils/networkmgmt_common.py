MIN_NETWORKMGMT = (0, 0, 6)
REQUIREMENT = "networkmgmt[snmp,fritzbox] >= 0.0.6 is required on the controller (pip install 'networkmgmt[snmp,fritzbox]>=0.0.6')"

try:
    import networkmgmt
    from networkmgmt.snmp import HAS_PYSNMP, SnmpCredentials, SnmpError, SnmpSession
    from networkmgmt.switchctrl.exceptions import SwitchError
    from networkmgmt.switchctrl.vendors.netgear.backend import NetgearBackend

    HAS_NETWORKMGMT = tuple(int(x) for x in networkmgmt.__version__.split(".")[:3]) >= MIN_NETWORKMGMT
except ImportError:
    HAS_NETWORKMGMT = HAS_PYSNMP = False

CONNECTION_ARGS = dict(
    host=dict(type="str", required=True),
    port=dict(type="int", default=161),
    timeout=dict(type="float", default=5.0),
    retries=dict(type="int", default=1),
    community=dict(type="str", no_log=True),
    snmp_user=dict(type="str"),
    auth_key=dict(type="str", no_log=True),
    auth_protocol=dict(type="str", default="sha512", choices=["md5", "sha", "sha256", "sha512"]),
    priv_key=dict(type="str", no_log=True),
    priv_protocol=dict(type="str", default="aes128", choices=["des", "aes128"]),
)
CONNECTION_CONSTRAINTS = dict(
    required_one_of=[["community", "snmp_user"]],
    required_by={"snmp_user": "auth_key"},
)


def check_requirements(module, snmp=True):
    if not HAS_NETWORKMGMT:
        module.fail_json(msg=REQUIREMENT)
    if snmp and not HAS_PYSNMP:
        module.fail_json(msg="pysnmp >= 7 is required on the controller (pip install 'networkmgmt[snmp]')")


def netgear_backend(params, settle_timeout=30.0):
    if params["snmp_user"]:
        creds = SnmpCredentials.v3(
            params["snmp_user"], params["auth_key"], params["auth_protocol"], params["priv_key"], params["priv_protocol"]
        )
    else:
        creds = SnmpCredentials.v2c(params["community"])
    session = SnmpSession(params["host"], creds, port=params["port"], timeout=params["timeout"], retries=params["retries"])
    return NetgearBackend(session, settle_timeout=settle_timeout, settle_interval=1.0)
