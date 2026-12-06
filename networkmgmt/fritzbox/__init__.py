"""AVM FRITZ!Box: read-only facts (TR-064 and web UI), static IPv4 routes (TR-064) and static DHCP leases
and device names (web UI). Library counterpart of the Ansible modules ``fritzbox_facts``,
``fritzbox_routes`` and ``fritzbox_static_leases``.

TR-064 needs the optional dependency ``fritzconnection`` (``pip install 'networkmgmt[fritzbox]'``); the
web UI parts need only ``requests``.
"""
