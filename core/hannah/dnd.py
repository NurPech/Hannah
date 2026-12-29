"""Which satellites a DND change applies to (#589).

DND lives in Core. A change must also reach satellites that are not connected right
now, otherwise they keep the old value once they come back.
"""


def dnd_control_targets(device_id: str, resolved: list[str]) -> list[str]:
    """Targets of an adapter DND command: an explicit device ID counts even while offline."""
    return [device_id] if device_id else resolved


def global_dnd_targets(active: bool, connected: list[str], stored: dict[str, bool]) -> list[str]:
    """Targets of global DND: switching it off also clears satellites that are offline."""
    if active:
        return list(connected)
    offline = [d for d, on in stored.items() if on and d not in connected]
    return list(connected) + offline
