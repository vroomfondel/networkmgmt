"""Vendor implementations for switch management.

Vendors register themselves via ``@register_vendor`` when imported; ``networkmgmt.switchctrl.factory``
imports them on first use of ``create_switch`` or ``list_vendors``. Importing one vendor does not load
the others (and their dependencies such as paramiko).
"""
