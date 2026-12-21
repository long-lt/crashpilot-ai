"""Deterministic coverage for slow CoreSimulator responses on hosted macOS."""
import json
import subprocess
from unittest.mock import Mock, call

import pytest

from app.constrained_runner import runtime_verifier as rv

COMMAND = ["/usr/bin/xcrun", "simctl", "list", "devices", "booted", "-j"]


@pytest.fixture
def simulator(monkeypatch):
    command = Mock()
    sleep = Mock()
    monkeypatch.setattr(rv.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(rv, "_run_mobile_command", command)
    monkeypatch.setattr(rv.time, "sleep", sleep)
    return command, sleep


@pytest.mark.parametrize("timeouts", [0, 1, 2])
def test_simctl_recovers_and_selects_requested_device(simulator, tmp_path, timeouts):
    command, sleep = simulator
    payload = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-26-0": [
        {"state": "Booted", "udid": "other"},
        {"state": "Booted", "udid": "requested"},
    ]}}
    command.side_effect = [
        *[subprocess.TimeoutExpired(COMMAND, 45) for _ in range(timeouts)],
        subprocess.CompletedProcess(COMMAND, 0, json.dumps(payload)),
    ]
    assert rv._detect_flutter_device("flutter", tmp_path, "requested") == ("requested", "ios", True)
    assert command.call_args_list == [call(COMMAND, tmp_path, timeout=45)] * (timeouts + 1)
    assert sleep.call_args_list == [call(2), call(4)][:timeouts]


def test_simctl_exhaustion_fails_verification_without_launching(simulator, tmp_path):
    command, sleep = simulator
    command.side_effect = subprocess.TimeoutExpired(COMMAND, 45)
    cfg = rv.RuntimeVerifierConfig(enabled=True, mode="flutter_mobile", device_id="requested")
    result = rv.run_runtime_verifier(tmp_path, cfg, tmp_path, live=True)
    assert not result.executed and not result.passed
    assert "simctl" in result.mobile_output and "3" in result.mobile_output
    assert command.call_args_list == [call(COMMAND, tmp_path.resolve(), timeout=45)] * 3
    assert sleep.call_args_list == [call(2), call(4)]


def test_no_booted_simulator_falls_back_without_delay(simulator, tmp_path):
    command, sleep = simulator
    command.side_effect = [
        subprocess.CompletedProcess(COMMAND, 0, '{"devices": {}}'),
        subprocess.CompletedProcess(["flutter"], 0, '[{"id":"phone","targetPlatform":"android-arm64"}]'),
    ]
    assert rv._detect_flutter_device("flutter", tmp_path)[0] == "phone"
    assert command.call_count == 2
    sleep.assert_not_called()
