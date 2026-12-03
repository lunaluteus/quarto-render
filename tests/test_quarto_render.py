import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "quarto-render.py"


class QuartoRenderTest(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = workspace / "source"
        self.project = workspace / "template"
        self.source.mkdir()
        self.project.mkdir()
        (self.source / "doc.qmd").write_text("# Document\n", encoding="utf-8")
        (self.project / "_site").mkdir()
        self.template_output = self.project / "_site" / "existing.html"
        self.template_output.write_text("template output", encoding="utf-8")

    def run_renderer(self, *args, render, document="doc.qmd", configure_output=True):
        main = runpy.run_path(str(SCRIPT))["main"]
        with (
            chdir(self.source),
            patch.dict(os.environ, {
                "QUARTO_RENDER_PROJECT_DIR": str(self.project),
                "QUARTO_RENDER_OUTPUT_DIR": "_site",
            }),
            patch.object(sys, "argv", [str(SCRIPT), document, *args]),
            patch("subprocess.run", side_effect=render),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            if not configure_output:
                os.environ.pop("QUARTO_RENDER_OUTPUT_DIR", None)
            try:
                main()
            except SystemExit as error:
                return error.code
        return 0

    def render_output(self, command, cwd, *, status=0):
        self.assertEqual(cwd, self.project.resolve())
        self.assertTrue((cwd / "doc.qmd").is_file())
        output = cwd / command[command.index("--output-dir") + 1]
        self.assertNotEqual(output, cwd / "_site")
        output.mkdir()
        (output / "doc.html").write_text("fresh render", encoding="utf-8")
        return subprocess.CompletedProcess(command, status)

    def assert_template_is_clean(self):
        self.assertEqual(self.template_output.read_text(encoding="utf-8"), "template output")
        self.assertEqual(
            set(self.project.iterdir()), {self.project / "_site", self.project / ".quarto-render.lock"}
        )

    def test_success_preserves_template_output_and_removes_staged_inputs(self):
        def render(command, cwd, **kwargs):
            return self.render_output(command, cwd)

        self.assertEqual(self.run_renderer(render=render), 0)
        self.assertEqual((self.source / "_site" / "doc.html").read_text(encoding="utf-8"), "fresh render")
        self.assert_template_is_clean()

    def test_template_rejects_a_second_render_until_the_first_finishes(self):
        (self.source / "second.qmd").write_text("# Second\n", encoding="utf-8")

        def second_render(command, cwd, **kwargs):
            self.assertTrue((cwd / "second.qmd").is_file())
            return subprocess.CompletedProcess(command, 0)

        def first_render(command, cwd, **kwargs):
            self.assertEqual(self.run_renderer(document="second.qmd", render=second_render), 1)
            self.assertFalse((cwd / "second.qmd").exists())
            self.assertTrue((cwd / "doc.qmd").exists())
            return self.render_output(command, cwd)

        self.assertEqual(self.run_renderer(render=first_render), 0)
        self.assertEqual(self.run_renderer(document="second.qmd", render=second_render), 0)
        self.assert_template_is_clean()

    def test_failure_discards_partial_output_and_removes_staged_inputs(self):
        def render(command, cwd, **kwargs):
            return self.render_output(command, cwd, status=7)

        self.assertEqual(self.run_renderer(render=render), 7)
        self.assertFalse((self.source / "_site").exists())
        self.assert_template_is_clean()

    def test_stdout_render_needs_no_output_directory(self):
        for args in (("--output", "-"), ("-o", "-"), ("--output=-",), ("-o=-",)):
            with self.subTest(args=args):
                def render(command, cwd, **kwargs):
                    self.assertEqual(command[-len(args):], list(args))
                    return self.render_output(command, cwd)

                self.assertEqual(self.run_renderer(*args, render=render, configure_output=False), 0)
                self.assertFalse((self.source / "_site").exists())
                self.assert_template_is_clean()

    def test_final_file_output_requires_an_output_directory(self):
        def render(*args, **kwargs):
            self.fail("Rendering should stop before staging when the output directory is missing")

        for args in (("-o", "-", "--output", "named.html"), ("--output=-", "-o=named.html")):
            with self.subTest(args=args):
                self.assertEqual(self.run_renderer(*args, render=render, configure_output=False), 1)
                self.assertFalse((self.project / "doc.qmd").exists())

    def test_stages_linked_document_at_its_requested_path(self):
        link = self.source / "linked.qmd"
        try:
            link.symlink_to("doc.qmd")
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks are unavailable")

        def render(command, cwd, **kwargs):
            self.assertEqual(Path(command[2]), Path("linked.qmd"))
            self.assertEqual((cwd / "linked.qmd").read_text(encoding="utf-8"), "# Document\n")
            self.assertFalse((cwd / "linked.qmd").is_symlink())
            return subprocess.CompletedProcess(command, 0)

        (self.source / "notes").mkdir()
        for document in ("linked.qmd", "notes/../linked.qmd"):
            with self.subTest(document=document):
                self.assertEqual(self.run_renderer(document=document, render=render), 0)
                self.assert_template_is_clean()

    @unittest.skipIf(sys.platform == "win32", "Requires POSIX symlink traversal")
    def test_parent_segment_after_directory_symlink_keeps_its_target(self):
        other = self.source / "other"
        (other / "notes").mkdir(parents=True)
        (other / "doc.qmd").write_text("# Other document\n", encoding="utf-8")
        try:
            (self.source / "shortcut").symlink_to("other/notes", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlinks are unavailable")

        def render(command, cwd, **kwargs):
            self.assertEqual(Path(command[2]), Path("other/doc.qmd"))
            self.assertEqual((cwd / "other/doc.qmd").read_text(encoding="utf-8"), "# Other document\n")
            self.assertFalse((cwd / "doc.qmd").exists())
            return subprocess.CompletedProcess(command, 0)

        self.assertEqual(self.run_renderer(document="shortcut/../doc.qmd", render=render), 0)
        self.assert_template_is_clean()

    def test_output_alongside_document_keeps_requested_resource(self):
        (self.source / "resource.txt").write_text("resource data", encoding="utf-8")

        def render(command, cwd, **kwargs):
            resource = cwd / "resource.txt"
            self.assertEqual(resource.read_text(encoding="utf-8"), "resource data")
            return self.render_output(command, cwd)

        for output in (".", str(self.source)):
            with self.subTest(output=output):
                self.assertEqual(self.run_renderer("-r", "resource.txt", "--output-dir", output, render=render), 0)
                self.assertTrue((self.source / "doc.html").is_file())
                self.assert_template_is_clean()

    def test_output_path_aliases_exclude_previous_output_from_resources(self):
        (self.source / "subdir").mkdir()
        previous_output = self.source / "_site" / "existing.html"
        previous_output.parent.mkdir()
        previous_output.write_text("previous output", encoding="utf-8")

        def render(command, cwd, **kwargs):
            return self.render_output(command, cwd)

        for output in ("_site", str(previous_output.parent), "subdir/../_site"):
            with self.subTest(output=output):
                self.assertEqual(
                    self.run_renderer("-r", "_site/existing.html", "--output-dir", output, render=render), 0
                )
                self.assertEqual(previous_output.read_text(encoding="utf-8"), "previous output")
                self.assertTrue((previous_output.parent / "doc.html").is_file())
                self.assert_template_is_clean()


if __name__ == "__main__":
    unittest.main()
