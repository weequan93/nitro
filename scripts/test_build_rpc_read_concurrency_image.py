"""Verify the read-concurrency image recipe without Docker or service access."""

import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


HERE = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("subsecond_verification_cases", HERE / "test_build_rpc_subsecond_image.py")
base = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(base)
SCRIPT = HERE / "build-rpc-read-concurrency-image.sh"


class ReadConcurrencyImageVerificationTests(base.ImageVerificationTests):
    def setUp(self):
        change = patch.object(base, "SCRIPT", SCRIPT)
        change.start()
        self.addCleanup(change.stop)
        super().setUp()
        source = SCRIPT.read_text()
        start = source.index("status() {")
        self.functions = source[start:source.index("if [[ $VERIFY_ONLY == 1 ]]; then", start)]
        self.docker = base.FAKE_DOCKER.replace("rpc-subsecond-b7df6d1a1", "rpc-read-nitro")
        self.write_cli("docker", self.docker.replace(
            "--rpc.stage-diagnostics-threshold",
            "--rpc.stage-diagnostics-threshold\\n--execution.block-diagnostics.enable",
        ))
        (self.root / "payload/checks.txt").write_text("RPC shared-read and diagnostics checks: PASS\n")
        self.block_checks = self.root / "payload/block-diagnostics-checks.txt"
        self.block_checks.write_text("Sequencer block diagnostics checks: PASS\n")

    def test_missing_block_diagnostics_checks_fail_verification(self):
        self.block_checks.unlink()
        self.assertNotEqual(self.verify().returncode, 0)
        self.assertEqual(self.state(), "failed")

    def test_missing_block_diagnostics_flag_fails_verification(self):
        self.write_cli("docker", self.docker)
        self.assertNotEqual(self.verify().returncode, 0)
        self.assertEqual(self.state(), "failed")

    def test_help_works_without_root_or_docker(self):
        result = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SOURCE_REV", result.stdout)


if __name__ == "__main__":
    unittest.main()
