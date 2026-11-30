import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "quarto-render.py"


def load_quarto_render():
    spec = importlib.util.spec_from_file_location("quarto_render_mod", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class QuartoRenderTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.proj = self.root / "proj"
        self.orig = self.root / "orig"
        self.bin_dir = self.root / "bin"
        self.proj.mkdir()
        self.orig.mkdir()
        self.bin_dir.mkdir()

        self.fake_quarto = self.bin_dir / "quarto"
        self.fake_quarto.write_text("#!/bin/sh\nmkdir -p _site\necho ok > _site/out.html\n")
        self.fake_quarto.chmod(0o755)

        self.env = {
            **os.environ,
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "QUARTO_RENDER_PROJECT_DIR": str(self.proj),
            "QUARTO_RENDER_OUTPUT_DIR": "_site",
        }

    def tearDown(self):
        self._td.cleanup()

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            cwd=self.orig,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_nested_document_and_resources_clean_up_all_created_dirs(self):
        doc = self.orig / "a" / "b" / "doc.qmd"
        res = self.orig / "a" / "b" / "c" / "img.txt"
        doc.parent.mkdir(parents=True)
        res.parent.mkdir(parents=True)
        doc.write_text("# nested\n")
        res.write_text("data\n")

        result = self.run_cli("a/b/doc.qmd", "-r", "a/b/c/img.txt")

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue((self.orig / "_site" / "out.html").is_file())
        self.assertEqual(list(self.proj.iterdir()), [])

    def test_preexisting_empty_directory_is_preserved_after_cleanup(self):
        preexisting = self.proj / "preexisting"
        preexisting.mkdir()
        doc = self.orig / "preexisting" / "doc.qmd"
        doc.parent.mkdir(parents=True)
        doc.write_text("# preexisting\n")

        result = self.run_cli("preexisting/doc.qmd")

        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertTrue(preexisting.is_dir())
        self.assertEqual(list(preexisting.iterdir()), [])

    def test_broken_symlink_in_project_dir_triggers_collision_error(self):
        broken = self.proj / "doc.qmd"
        broken.symlink_to(self.root / "missing-target")
        (self.orig / "doc.qmd").write_text("# source\n")

        result = self.run_cli("doc.qmd")

        self.assertEqual(result.returncode, 1)
        self.assertIn("already exists", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertTrue(broken.is_symlink())
        self.assertEqual(broken.readlink(), self.root / "missing-target")

    def test_mid_copy_failure_cleans_up_already_copied_files_and_dirs(self):
        mod = load_quarto_render()
        doc = self.orig / "nested" / "doc.qmd"
        res = self.orig / "nested" / "sub" / "asset.txt"
        doc.parent.mkdir(parents=True)
        res.parent.mkdir(parents=True)
        doc.write_text("# doc\n")
        res.write_text("asset\n")

        real_copy2 = shutil.copy2
        calls = 0

        def fail_on_second(src, dst, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("disk full")
            return real_copy2(src, dst, *args, **kwargs)

        saved_cwd = Path.cwd()
        stdout = io.StringIO()
        stderr = io.StringIO()
        try:
            os.chdir(self.orig)
            with (
                mock.patch.dict(os.environ, self.env, clear=True),
                mock.patch.object(sys, "argv", ["quarto-render", "nested/doc.qmd", "-r", "nested/sub/asset.txt"]),
                mock.patch.object(mod.shutil, "copy2", side_effect=fail_on_second),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    mod.main()
        finally:
            os.chdir(saved_cwd)

        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("disk full", stderr.getvalue())
        self.assertEqual(list(self.proj.iterdir()), [])
        self.assertEqual(Path.cwd(), saved_cwd)

    def test_document_outside_cwd_exits_cleanly_without_traceback(self):
        outside = self.root / "outside.qmd"
        outside.write_text("# outside\n")

        result = self.run_cli(str(outside))

        self.assertEqual(result.returncode, 1)
        self.assertIn("Error:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
