"""Exercise the CLA workflow with GitHub responses, without posting comments."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("cla", ROOT / ".github/scripts/cla.py")
cla = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cla)


class ContributorReviewTests(unittest.TestCase):
    def setUp(self):
        self.account = {"id": 123, "type": "User", "login": "author"}
        self.pr = {
            "number": 36, "user": self.account, "state": "open",
            "base": {"ref": "master"},
            "head": {"sha": "a" * 40, "ref": "topic", "repo": None},
        }
        self.discussion = []
        self.previous = []
        self.posts = []
        self.source = dict(self.pr, number=12)
        api = patch.object(cla, "api", side_effect=self.github)
        api.start()
        self.addCleanup(api.stop)

    def github(self, path, *args):
        if "-f" in args:
            self.posts.append((path, args))
            return {}
        if path.startswith("issues/comments?"):
            return [self.discussion, self.previous]
        return {
            "pulls/36": self.pr,
            "issues/36/comments?per_page=100": [self.discussion],
            "issues/12": {"pull_request": {}},
            "issues/238": {},
            "pulls/12": self.source,
        }[path]

    def comment(self, text, number=12):
        return {
            "id": 10, "user": self.account, "body": text,
            "created_at": "2027-01-02", "updated_at": "2027-01-02",
            "issue_url": f"https://api.github.com/repos/{cla.REPO}/issues/{number}",
            "html_url": "https://github.com/example/comment",
        }

    def test_pinned_prompt_and_update_in_place(self):
        prompt = cla.guide_text(self.pr, None, "b" * 40)
        self.assertIn(f"/blob/{'b' * 40}/.github/CLA.md", prompt)
        for text in cla.pr_statements(36, "a" * 40):
            self.assertIn(text, prompt)
        bot = self.comment(prompt)
        bot["user"] = {"login": "github-actions[bot]", "type": "Bot"}
        self.pr["head"]["sha"] = "c" * 40
        cla.sync_guide(self.pr, [bot], None, "b" * 40)
        self.assertEqual(self.posts[0][0], "issues/comments/10")
        self.assertIn("c" * 40, self.posts[0][1][-1])

    def test_prior_declaration_survives_new_pr_and_account_rename(self):
        for text in cla.pr_statements(12, "b" * 40):
            record = self.comment(text)
            record["user"] = dict(self.account, login="former-name")
            self.previous = [record]
            self.assertEqual(cla.find_declaration(123), record)
            self.assertIsNone(cla.find_declaration(124))
            cla.sync_guide(self.pr, [], record, "c" * 40)
        self.assertFalse(self.posts)

    def test_historical_issue_never_grants_automatic_future_coverage(self):
        self.previous = [
            self.comment("I accept CLA v1.0 for PR #63 only", 238),
            self.comment(cla.pr_statements(238, "b" * 40)[0], 238),
        ]
        self.assertIsNone(cla.find_declaration(123))
        signed_pr = self.comment(cla.pr_statements(12, "a" * 40)[1])
        self.previous.append(signed_pr)
        self.assertEqual(cla.find_declaration(123), signed_pr)

    def test_nonstandard_or_untrusted_statements_require_manual_review(self):
        text = cla.pr_statements(12, "b" * 40)[0]
        self.previous = [
            self.comment(text.replace(cla.DIGEST, "0" * 64)),
            self.comment(text + " Exclude translations."),
            self.comment(text, 238),
            dict(self.comment(text), updated_at="2027-01-03"),
            dict(self.comment(text), user={"type": "Bot", "id": 123}),
        ]
        self.assertIsNone(cla.find_declaration(123))
        self.previous = [self.comment(text)]
        self.source["user"] = dict(self.account, id=456)
        self.assertIsNone(cla.find_declaration(123))
        self.source["user"] = self.account
        self.source["head"] = dict(self.pr["head"], ref="cla-preview/autofill",
                                   repo={"full_name": cla.REPO})
        self.assertIsNone(cla.find_declaration(123))
        self.assertIn("Preview only", cla.guide_text(self.source, None, "c" * 40))

    @patch.object(cla, "report")
    def test_standing_grant_never_approves_other_authors_or_new_revisions(self, report):
        record = self.comment(cla.pr_statements(12, "b" * 40)[1])
        self.previous = [record]
        cla.review(36, "c" * 40)
        report.assert_called_once_with(123, record)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("state=pending", self.posts[0][1])
        review = self.comment("CLA-reviewed " + "a" * 40, 36)
        review["user"] = dict(self.account, id=cla.OWNER_ID)
        self.discussion.append(review)
        cla.review(36, "c" * 40)
        self.assertIn("state=success", self.posts[-1][1])
        self.pr["head"]["sha"] = "d" * 40
        cla.review(36, "c" * 40)
        self.assertIn("state=pending", self.posts[-1][1])
