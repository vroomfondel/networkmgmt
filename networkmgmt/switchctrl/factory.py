"""Vendor registry and factory for switch client creation."""

from __future__ import annotations

import importlib
from typing import Any, Callable

from networkmgmt.switchctrl.base.client import BaseSwitchClient

_VENDOR_REGISTRY: dict[str, type[BaseSwitchClient]] = {}
_VENDOR_MODULES = ("cisco", "mikrotik", "netgear", "netgear_plus", "qnap.client")
_vendors_loaded = False


def _load_vendors() -> None:
    """Import every vendor package once so that its ``@register_vendor`` runs."""
    global _vendors_loaded
    if _vendors_loaded:
        return
    for name in _VENDOR_MODULES:
        importlib.import_module(f"networkmgmt.switchctrl.vendors.{name}")
    _vendors_loaded = True


def register_vendor(name: str) -> Callable[[type[BaseSwitchClient]], type[BaseSwitchClient]]:
    """Decorator to register a vendor switch client class.

    Usage::

        @register_vendor("qnap")
        class QNAPSwitch(BaseSwitchClient):
            ...
    """

    def decorator(cls: type[BaseSwitchClient]) -> type[BaseSwitchClient]:
        _VENDOR_REGISTRY[name.lower()] = cls
        return cls

    return decorator


def create_switch(vendor: str, host: str, **kwargs: Any) -> BaseSwitchClient:
    """Create a switch client for the given vendor.

    Args:
        vendor: Vendor name (e.g. "qnap", "mikrotik", "netgear").
        host: Switch IP address or hostname.
        **kwargs: Vendor-specific keyword arguments.

    Returns:
        An instance of the vendor-specific switch client.

    Raises:
        ValueError: If the vendor is not registered.
    """
    _load_vendors()
    vendor_lower = vendor.lower()
    if vendor_lower not in _VENDOR_REGISTRY:
        available = ", ".join(sorted(_VENDOR_REGISTRY.keys()))
        raise ValueError(f"Unknown vendor '{vendor}'. Available: {available}")

    cls = _VENDOR_REGISTRY[vendor_lower]
    return cls(host=host, **kwargs)


def list_vendors() -> list[str]:
    """Return a sorted list of registered vendor names."""
    _load_vendors()
    return sorted(_VENDOR_REGISTRY.keys())
