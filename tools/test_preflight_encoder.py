import importlib.util
import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("preflight_first_setup", ROOT / "tools" / "preflight_first_setup.py")
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class WebPEncoderPreflightTests(unittest.TestCase):
    def setUp(self):
        preflight.failures.clear()
        preflight.warnings.clear()

    def run_check(self):
        out = io.StringIO()
        with redirect_stdout(out):
            preflight.check_webp_encoder()
        return out.getvalue()

    def run_with_encoders(self, *, ffmpeg="/usr/bin/ffmpeg", cwebp=None, output="", env=None, error=None):
        env_values = {"FFMPEG_PATH": "", "CWEBP_PATH": ""}
        if env:
            env_values.update(env)
        if error is not None:
            run = patch.object(preflight.subprocess, "run", side_effect=error)
        else:
            done = subprocess.CompletedProcess([], 0, output, "")
            run = patch.object(preflight.subprocess, "run", return_value=done)

        def which(name):
            if name == "ffmpeg":
                return ffmpeg
            if name == "cwebp":
                return cwebp
            return None

        with patch.dict(preflight.os.environ, env_values, clear=False), \
             patch.object(preflight, "BIN_DIRS", ()), \
             patch.object(preflight.shutil, "which", side_effect=which), \
             run:
            return self.run_check()

    def write_cwebp(self, directory):
        cwebp = Path(directory) / "cwebp"
        cwebp.write_text("#!/bin/sh\n")
        cwebp.chmod(0o755)
        return cwebp

    def test_ffmpeg_libwebp_is_ok(self):
        output = self.run_with_encoders(output=" V....D libwebp  WebP\n")
        self.assertIn("PASS  webp encoder", output)
        self.assertIn("libwebp", output)
        self.assertEqual(preflight.warnings, [])
        self.assertEqual(preflight.failures, [])

    def test_both_libwebp_and_cwebp_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            cwebp = self.write_cwebp(directory)
            output = self.run_with_encoders(cwebp=str(cwebp), output=" V....D libwebp  WebP\n")
        self.assertIn("PASS  webp encoder", output)
        self.assertIn("cwebp also available", output)
        self.assertEqual(preflight.warnings, [])

    def test_libwebp_anim_does_not_count_and_warns_for_jpeg_fallback(self):
        output = self.run_with_encoders(output=" V....D libwebp_anim  Animated WebP\n")
        self.assertIn("WARN  webp encoder", output)
        self.assertIn("JPEG", output)
        self.assertIn("brew install webp", output)
        self.assertIn("apt-get install webp", output)
        self.assertNotIn("PASS  webp encoder", output)
        self.assertEqual(preflight.failures, [])
        self.assertEqual(len(preflight.warnings), 1)

    def test_cwebp_is_detected_when_ffmpeg_lacks_libwebp(self):
        with tempfile.TemporaryDirectory() as directory:
            cwebp = self.write_cwebp(directory)
            output = self.run_with_encoders(cwebp=str(cwebp), output=" V....D mjpeg  MJPEG\n")
        self.assertIn("PASS  webp encoder", output)
        self.assertIn("cwebp", output)
        self.assertEqual(preflight.warnings, [])
        self.assertEqual(preflight.failures, [])

    def test_cwebp_env_override_is_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            cwebp = self.write_cwebp(directory)
            output = self.run_with_encoders(
                cwebp=None,
                env={"CWEBP_PATH": str(cwebp)},
                output=" V....D mjpeg  MJPEG\n",
            )
        self.assertIn("PASS  webp encoder", output)
        self.assertIn(str(cwebp), output)
        self.assertEqual(preflight.warnings, [])

    def test_invalid_cwebp_env_override_warns_for_jpeg_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            cwebp = self.write_cwebp(directory)
            output = self.run_with_encoders(
                cwebp=str(cwebp),
                env={"CWEBP_PATH": str(Path(directory) / "missing-cwebp")},
                output=" V....D mjpeg  MJPEG\n",
            )
        self.assertIn("WARN  webp encoder", output)
        self.assertIn("JPEG", output)
        self.assertEqual(preflight.failures, [])

    def test_missing_ffmpeg_warns_about_jpeg_fallback(self):
        output = self.run_with_encoders(ffmpeg=None, output="")
        self.assertIn("WARN  webp encoder", output)
        self.assertIn("ffmpeg not found", output)
        self.assertIn("JPEG", output)
        self.assertEqual(preflight.failures, [])

    def test_probe_failure_still_detects_cwebp(self):
        with tempfile.TemporaryDirectory() as directory:
            cwebp = self.write_cwebp(directory)
            output = self.run_with_encoders(
                cwebp=str(cwebp),
                env={},
                error=OSError("probe failed"),
            )
        self.assertIn("PASS  webp encoder", output)
        self.assertIn("cwebp", output)
        self.assertEqual(preflight.warnings, [])

    def test_probe_failure_without_cwebp_warns_about_jpeg_fallback(self):
        output = self.run_with_encoders(error=OSError("probe failed"))
        self.assertIn("WARN  webp encoder", output)
        self.assertIn("could not probe ffmpeg encoders", output)
        self.assertIn("JPEG", output)
        self.assertEqual(preflight.failures, [])

    def test_missing_encoders_does_not_fail_preflight_main(self):
        def noop():
            return None

        out = io.StringIO()
        with patch.object(preflight, "BIN_DIRS", ()), \
             patch.dict(preflight.os.environ, {"FFMPEG_PATH": "", "CWEBP_PATH": ""}, clear=False), \
             patch.object(preflight.shutil, "which", side_effect=lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None), \
             patch.object(preflight.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, " V....D mjpeg  MJPEG\n", "")), \
             patch.object(preflight, "check_binary", side_effect=noop), \
             patch.object(preflight, "check_tools", side_effect=noop), \
             patch.object(preflight, "check_permissions_and_templates", side_effect=noop), \
             patch.object(preflight, "check_static", side_effect=noop), \
             patch.object(preflight, "check_local_state", side_effect=noop), \
             patch.object(preflight, "check_ports", side_effect=noop), \
             redirect_stdout(out):
            code = preflight.main()
        output = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("WARN  webp encoder", output)
        self.assertIn("RESULT: PASSED", output)
        self.assertIn("1 warning(s)", output)
        self.assertEqual(preflight.failures, [])


if __name__ == "__main__":
    unittest.main()
