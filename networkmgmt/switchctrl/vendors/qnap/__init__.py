"""QNAP QSW switch vendor implementation.

The client (REST and SSH) is loaded on first access, so the REST helpers can be used without paramiko.
"""

from typing import Any

__all__ = ["QNAPSwitch"]


def __getattr__(name: str) -> Any:
    if name == "QNAPSwitch":
        from networkmgmt.switchctrl.vendors.qnap.client import QNAPSwitch

        return QNAPSwitch
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
