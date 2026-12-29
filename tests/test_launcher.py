import os
import pty
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
       **{f"GIT_{who}_{what}": "t@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), *args], env=ENV, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "needs git")
class Update(unittest.TestCase):
    """The launcher against a pretend GitHub in a temporary folder."""

    def setUp(self):
        if shutil.which("uv", path="/usr/local/bin:/usr/bin:/bin"):
            self.skipTest("uv would install for real")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.server, self.dev, self.here = self.tmp / "server.git", self.tmp / "dev", self.tmp / "here"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.server], env=ENV, check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.dev], env=ENV, check=True)
        script = (ROOT / "cartographer.sh").read_text().replace("https://github.com/StraySignal/cartographer.git", str(self.server))
        (self.dev / "cartographer.sh").write_text(script)
        (self.dev / "cartographer.sh").chmod(0o755)
        (self.dev / ".gitignore").write_text(".venv/\n")
        git(self.dev, "remote", "add", "origin", str(self.server))
        self.release("first")
        subprocess.run(["git", "clone", "-q", self.server, self.here], env=ENV, check=True)
        self.fake_venv(self.here)

    def fake_venv(self, where):
        python = where / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/sh\necho "$@" >> "$0.log"\n[ "$3" = install ] && [ -e "$0.offline" ] && exit 1\nexit 0\n')
        python.chmod(0o755)

    def release(self, words, branch="main"):
        (self.dev / "news").write_text(words)
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "-qm", words)
        git(self.dev, "push", "-q", "origin", branch)

    def update(self, answer=None):
        cmd = [str(self.here / "cartographer.sh"), "update"]
        if answer is None:
            r = subprocess.run(cmd, env=ENV, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout + r.stderr
        ours, theirs = pty.openpty()
        os.write(ours, answer.encode() + b"\n")
        r = subprocess.run(cmd, env=ENV, stdin=theirs, capture_output=True, text=True, timeout=30)
        os.close(ours)
        os.close(theirs)
        return r.returncode, r.stdout + r.stderr

    def news(self):
        return (self.here / "news").read_text()

    def test_pulls_the_newest(self):
        self.release("second thing")
        code, out = self.update()
        self.assertEqual((code, self.news()), (0, "second thing"), out)
        self.assertIn("  second thing", out)
        code, out = self.update()
        self.assertEqual(code, 0)
        self.assertIn("Already up to date", out)

    def test_leaves_changed_files_alone(self):
        self.release("second")
        (self.here / "news").write_text("mine")
        code, out = self.update()
        self.assertEqual((code, self.news()), (1, "mine"))
        self.assertIn("news", out)

    def test_leaves_own_commits_alone(self):
        self.release("second")
        (self.here / "news").write_text("mine")
        git(self.here, "commit", "-qam", "mine")
        code, out = self.update()
        self.assertEqual((code, self.news()), (1, "mine"))
        self.assertIn("its own commits", out)

    def test_follows_a_branch_and_returns_to_main_once_it_is_gone(self):
        git(self.dev, "switch", "-qc", "feat/x")
        self.release("on a branch", "feat/x")
        git(self.here, "fetch", "-q")
        git(self.here, "switch", "-q", "feat/x")
        self.release("more on it", "feat/x")
        self.assertEqual((self.update()[0], self.news()), (0, "more on it"))
        git(self.dev, "switch", "-q", "main")
        self.release("merged")
        git(self.dev, "push", "-q", "origin", "--delete", "feat/x")
        code, out = self.update()
        self.assertEqual((code, self.news(), git(self.here, "branch", "--show-current")), (0, "merged", "main"), out)

    def test_single_branch_clone(self):
        git(self.dev, "switch", "-qc", "feat/x")
        self.release("on a branch", "feat/x")
        shutil.rmtree(self.here)
        subprocess.run(["git", "clone", "-q", "--single-branch", "-b", "feat/x", self.server, self.here], env=ENV, check=True)
        self.fake_venv(self.here)
        git(self.dev, "push", "-q", "origin", "--delete", "feat/x")
        code, out = self.update()
        self.assertEqual((code, self.news(), git(self.here, "branch", "--show-current")), (0, "first", "main"), out)

    def test_packages(self):
        python = self.here / ".venv/bin/python"
        self.assertEqual(self.update()[0], 0)
        self.assertRegex(Path(f"{python}.log").read_text(), r"-m pip install .*--upgrade textual")
        Path(f"{python}.offline").touch()
        self.release("second")
        code, out = self.update()
        self.assertEqual((code, self.news()), (1, "second"))
        self.assertIn("packages could not be updated", out)

    def test_no_network(self):
        self.server.rename(self.tmp / "away")
        code, out = self.update()
        self.assertEqual((code, self.news()), (1, "first"))
        self.assertIn("Nothing changed", out)

    def test_plain_copy(self):
        shutil.rmtree(self.here / ".git")
        (self.here / "news").write_text("old copy")
        self.release("second")
        for answer in (None, "n"):
            self.assertEqual((self.update(answer)[0], self.news()), (1, "old copy"))
        code, out = self.update("y")
        self.assertEqual((code, self.news()), (0, "second"), out)
        kept = list(self.tmp.glob("here.old-*"))
        self.assertEqual([(k / "news").read_text() for k in kept], ["old copy"])
        self.assertTrue((self.here / ".venv/bin/python").exists())
        self.assertEqual(list(self.tmp.glob("here.new-*")), [])

    def test_the_words(self):
        run = lambda *a: subprocess.run(["python3", "-m", "cartographer", *a], cwd=ROOT, capture_output=True, text=True)
        self.assertIn("launcher", run("update").stderr)
        try:
            import textual  # noqa: F401
        except ImportError:
            return
        import sys
        for word in ("sweep", "--sweep"):
            r = subprocess.run([sys.executable, "-m", "cartographer", word, "--help"], cwd=ROOT, capture_output=True, text=True)
            self.assertIn("usage: cartographer sweep", r.stdout, r.stderr)


if __name__ == "__main__":
    unittest.main()
