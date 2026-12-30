"""Check that carry uses the exact Git branch name."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class GitBranchNames(unittest.TestCase):
    def test_carry_pushes_only_to_exact_upstream(self):
        self.check_upstream("letters\u00a0")

    def test_branch_and_tag_share_name(self):
        self.check_upstream("手紙", collision=True)

    def test_non_utf8_branch_and_tag_share_name(self):
        self.check_upstream(os.fsdecode(b"mail-\xff"), collision=True)

    def test_collision_with_multiple_merge_entries(self):
        self.check_upstream("手紙", collision=True, extra_merge=True)

    def check_upstream(self, branch, collision=False, extra_merge=False):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            bare = home / "remote.git"
            mail = home / "mail"
            env = dict(HOME=str(home), PATH=os.environ["PATH"], PYTHONUTF8="1",
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_ALLOW_PROTOCOL="file")

            lossy = os.fsencode(branch).decode("utf-8", "replace")
            if lossy != branch and sys.platform == "darwin":
                # macOS filenames cannot store arbitrary ref bytes.
                env["GIT_DEFAULT_REF_FORMAT"] = "reftable"

            def run(cwd, *args):
                result = subprocess.run(args, cwd=cwd, env=env, capture_output=True,
                                        stdin=subprocess.DEVNULL, timeout=20)
                self.assertEqual(result.returncode, 0, (args, result.stderr))
                return os.fsdecode(result.stdout).removesuffix("\n")

            def commit(message):
                run(mail, "git", "-c", "user.name=Fixture", "-c",
                    "user.email=test@example.invalid", "commit", "--allow-empty", "-m", message)
                return run(mail, "git", "rev-parse", "HEAD")

            plain = "letters"
            run(home, "git", "init", "--bare", bare)
            run(home, "git", "clone", bare, mail)
            run(mail, "git", "checkout", "-b", plain)
            initial = commit("seed")
            run(mail, "git", "push", "-u", "origin", plain)
            run(mail, "git", "checkout", "-b", branch)
            run(mail, "git", "push", "-u", "origin", branch)
            if collision:
                run(mail, "git", "tag", branch)
                run(mail, "git", "branch", "--track", "heads/" + branch, "origin/" + plain)
            if lossy != branch:
                run(mail, "git", "branch", "--track", lossy, "origin/" + plain)
            if extra_merge:
                run(mail, "git", "config", "--add", "branch.%s.merge" % branch,
                    "refs/heads/" + plain)
                self.assertEqual(run(mail, "git", "rev-parse", "--symbolic-full-name", "@{u}"),
                                 "refs/remotes/origin/" + branch)
            tip = commit("local work")

            cli = Path(__file__).resolve().parents[1] / "bin" / "bianor-wake"
            wake = (sys.executable, "-B", cli, "--root", home / "root")
            run(home, *wake, "node", "a")
            for _ in range(2):
                result = json.loads(run(home, *wake, "carry", "--mail", mail, "--git"))
                self.assertIs(result["ok"], True)
                self.assertEqual(run(bare, "git", "rev-parse", plain), initial)
                self.assertEqual(run(bare, "git", "rev-parse", branch), tip)
                self.assertEqual(run(mail, "git", "symbolic-ref", "HEAD"),
                                 "refs/heads/" + branch)
                self.assertEqual(run(mail, "git", "rev-list", "--count", "@{u}..HEAD"), "0")


if __name__ == "__main__":
    unittest.main()
