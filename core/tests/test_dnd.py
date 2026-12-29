from hannah.dnd import dnd_control_targets, global_dnd_targets


def test_explicit_device_is_targeted_while_offline():
    assert dnd_control_targets("sat-offline", []) == ["sat-offline"]


def test_room_command_uses_resolved_satellites():
    assert dnd_control_targets("", ["sat-1", "sat-2"]) == ["sat-1", "sat-2"]


def test_global_off_clears_offline_satellites():
    stored = {"sat-1": True, "sat-offline": True, "sat-never": False}
    assert global_dnd_targets(False, ["sat-1"], stored) == ["sat-1", "sat-offline"]


def test_global_on_only_targets_connected_satellites():
    assert global_dnd_targets(True, ["sat-1"], {"sat-offline": False}) == ["sat-1"]
