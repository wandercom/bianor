"""Include the Git branch name regression in wake unittest discovery."""
import subprocess

from checks.git_branch_names import GitBranchNames

from test_wake_across_support import Across


class GitUpstreamValidation(Across):
    def test_blank_merge_refused_before_carry(self):
        self.pair()
        self.listen("a")
        self.issue()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.mail, env=self.environment)

        git("init", "-q")
        git("symbolic-ref", "HEAD", "refs/heads/letters")
        git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "seed")
        git("config", "branch.letters.remote", ".")
        git("config", "branch.letters.merge", " \t ")
        before = git("rev-parse", "HEAD")
        result = self.cli("a", "carry", "--mail", self.mail, "--git", code=1)
        self.assertEqual((result["error"], result["step"]), ("git", "pull"))
        self.assertIn("has no upstream", result["message"])
        self.assertEqual(git("rev-parse", "HEAD"), before)
        self.assertEqual(git("status", "--porcelain"), b"")
