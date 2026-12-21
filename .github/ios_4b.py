"""Exercise both CrashPilot mobile verification paths against the hosted iOS sample."""

import os
from pathlib import Path

from app.constrained_runner.models import RuntimeVerifierConfig
from app.constrained_runner.runtime_verifier import run_runtime_verifier


def main() -> None:
    sample = Path(os.environ["RUNNER_TEMP"]) / "sample_app"
    output = Path("ios-evidence").resolve()
    output.mkdir(exist_ok=True)
    device = os.environ["IOS_SIMULATOR_ID"]
    integration = "integration_test/counter_test.dart"
    if not (sample / integration).is_file():
        raise SystemExit("Missing Flutter integration test")

    # A missing target selects the simulator build, launch, PID and screenshot path.
    for phase, target in (("smoke", "no_integration_tests"), ("integration", integration)):
        config = RuntimeVerifierConfig(
            enabled=True, mode="flutter_mobile", device_id=device, test_target=target, timeout_sec=900
        )
        print(f"Starting CrashPilot 4B {phase}", flush=True)
        result = run_runtime_verifier(sample, config, output, live=True)
        (output / f"{phase}.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")
        print(result.mobile_output or result.skipped_reason, flush=True)
        if not result.executed or not result.passed or result.mode != "flutter_mobile":
            raise SystemExit(f"CrashPilot 4B {phase} did not pass")
        if phase == "smoke":
            screenshot = output / "runtime_4b_ios_simulator.png"
            if result.screenshot_path != str(screenshot) or not screenshot.stat().st_size:
                raise SystemExit("Missing simulator screenshot")
        elif f"[flutter test {integration}]" not in result.mobile_output:
            raise SystemExit("Flutter integration test did not run")


if __name__ == "__main__":
    main()
