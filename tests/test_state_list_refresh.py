#! /usr/bin/env python
# -*- coding: utf-8 -*-
# Filename:    test_state_list_refresh.py
# Description: 1.26 - Indigo keeps each device's own copy of its state list and
#              does not re-read Devices.xml for it. A streamState option added in
#              a later release (noRule 1.20, loginRefused 1.22) was therefore
#              refused with "invalid enumeration value" on older devices: on
#              01-12-2026 the Drive camera's two devices could not show
#              loginRefused. deviceStartComm must ask Indigo for the list again
#              before it writes any state.
# Author:      CliveS & Claude Opus 5.5
# Date:        01-12-2026
# Version:     1.0

import plugin as plugin_module
from test_stuck_on import FakeDevice, FakeDevices


def _start(dev):
    p = plugin_module.Plugin(plugin_module.PLUGIN_ID, "DahuaEvents", "1.26",
                             {"holdSeconds": "20", "maxDetectionMinutes": "10"})
    p._start_settle = lambda *a, **k: None
    p._ensure_worker = lambda address: None
    plugin_module.indigo.devices = FakeDevices({dev.id: dev})
    p.deviceStartComm(dev)
    return p


def _device():
    dev = FakeDevice(7, "Drive Person", address="192.168.1.68")
    dev.pluginProps["SupportsOnState"] = True
    return dev


def test_the_state_list_is_refreshed_on_start():
    dev = _device()
    _start(dev)
    assert ("stateListOrDisplayStateIdChanged", None) in dev.calls


def test_the_refresh_comes_before_any_state_write():
    dev = _device()
    _start(dev)
    names = [c[0] for c in dev.calls]
    assert "updateStateOnServer" in names, "deviceStartComm wrote nothing, so the test proves nothing"
    assert names.index("stateListOrDisplayStateIdChanged") < names.index("updateStateOnServer")


def test_an_unconfigured_device_is_refreshed_before_its_error_write():
    """_mark_error writes streamState too, so the refresh must come first even
    for a device that stops at once."""
    dev = _device()
    dev.pluginProps["address"] = ""
    _start(dev)
    assert dev.errorState
    assert [c[0] for c in dev.calls] == ["stateListOrDisplayStateIdChanged",
                                         "updateStateOnServer"]


def test_a_failed_refresh_still_starts_the_device():
    dev = _device()

    def boom():
        raise RuntimeError("server said no")
    dev.stateListOrDisplayStateIdChanged = boom
    p = _start(dev)
    assert dev.id in p._timers, "the device did not start after a failed refresh"
