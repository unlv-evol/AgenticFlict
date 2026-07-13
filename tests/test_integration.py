from __future__ import annotations

import subprocess
import tempfile
import unittest
import types
from pathlib import Path
import sys
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if "datasets" not in sys.modules:
    datasets_stub = types.ModuleType("datasets")
    datasets_stub.load_dataset = lambda *args, **kwargs: None
    datasets_stub.get_dataset_config_names = lambda *args, **kwargs: []
    sys.modules["datasets"] = datasets_stub

import main as pipeline_main
from git_ops import list_pr_merge_commits
from extractor import extract_one


class _FakeGitHubTokenPool:
    def __init__(self, payload: dict):
        self.payload = payload

    def fetch_repo_and_pr(self, owner: str, name: str, pr_number: int) -> dict:
        return self.payload


class IntegrationTests(unittest.TestCase):
    def _git(self, repo: Path, *args: str) -> str:
        cp = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return cp.stdout.strip()

    def _init_repo(self, repo: Path) -> str:
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.email", "test@example.com")
        self._git(repo, "config", "user.name", "Test User")
        return "main"

    def test_load_existing_pr_keys_csv_and_parquet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            csv_path = tmp / "existing.csv"
            pq_path = tmp / "existing.parquet"

            pd.DataFrame({"pr_key": ["a/r#1", "a/r#2"]}).to_csv(csv_path, index=False)
            pd.DataFrame({"pr_key": ["a/r#3"]}).to_parquet(pq_path, index=False)

            keys = pipeline_main.load_existing_pr_keys([
                str(csv_path),
                str(pq_path),
                str(tmp / "missing.csv"),
            ])

            self.assertEqual(keys, {"a/r#1", "a/r#2", "a/r#3"})

    def test_buffered_table_writer_batches_and_dedupes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_path = tmp / "buffered.parquet"
            writer = pipeline_main.BufferedTableWriter(flush_rows=2)

            writer.append(
                pd.DataFrame([
                    {"pr_key": "o/r#1", "status_code": "ERR_A"},
                ]),
                str(out_path),
                dedupe_subset=["pr_key"],
            )

            self.assertFalse(out_path.exists())

            writer.append(
                pd.DataFrame([
                    {"pr_key": "o/r#1", "status_code": "OK"},
                ]),
                str(out_path),
                dedupe_subset=["pr_key"],
            )

            self.assertTrue(out_path.exists())
            written = pd.read_parquet(out_path)

            self.assertEqual(len(written), 1)
            self.assertEqual(written.iloc[0]["status_code"], "OK")

    def test_list_pr_merge_commits_returns_merge_nodes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            main_branch = self._init_repo(repo)

            (repo / "base.txt").write_text("line0\n", encoding="utf-8")
            self._git(repo, "add", "base.txt")
            self._git(repo, "commit", "-m", "base")
            base_oid = self._git(repo, "rev-parse", "HEAD")

            self._git(repo, "checkout", "-b", "feature")
            (repo / "feature.txt").write_text("feature\n", encoding="utf-8")
            self._git(repo, "add", "feature.txt")
            self._git(repo, "commit", "-m", "feature change")

            self._git(repo, "checkout", main_branch)
            (repo / "main.txt").write_text("main\n", encoding="utf-8")
            self._git(repo, "add", "main.txt")
            self._git(repo, "commit", "-m", "main change")

            self._git(repo, "checkout", "feature")
            self._git(repo, "merge", "--no-ff", "-m", "merge main", main_branch)
            merge_oid = self._git(repo, "rev-parse", "HEAD")

            rows = list_pr_merge_commits(str(repo), base_oid, merge_oid)
            merge_commits = {r["commit"] for r in rows}

            self.assertIn(merge_oid, merge_commits)
            self.assertTrue(all(len(r.get("parents", [])) >= 2 for r in rows))

    def test_extract_one_open_conflict_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            main_branch = self._init_repo(repo)

            (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "base")

            self._git(repo, "checkout", "-b", "feature")
            (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "feature change")
            head_oid = self._git(repo, "rev-parse", "HEAD")

            self._git(repo, "checkout", main_branch)
            (repo / "app.py").write_text("value = 3\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "base change")
            base_oid = self._git(repo, "rev-parse", "HEAD")

            payload = {
                "data": {
                    "repository": {
                        "nameWithOwner": "o/r",
                        "defaultBranchRef": {"name": main_branch},
                        "primaryLanguage": {"name": "Python"},
                        "stargazerCount": 0,
                        "forkCount": 0,
                        "isArchived": False,
                        "isFork": False,
                        "pullRequest": {
                            "state": "OPEN",
                            "mergeable": "UNKNOWN",
                            "createdAt": "2024-01-01T00:00:00Z",
                            "closedAt": None,
                            "mergedAt": None,
                            "additions": 1,
                            "deletions": 1,
                            "changedFiles": 1,
                            "commits": {"totalCount": 1},
                            "baseRefName": main_branch,
                            "headRefName": "feature",
                            "baseRefOid": base_oid,
                            "headRefOid": head_oid,
                            "mergeCommit": None,
                        },
                    }
                }
            }

            r = {
                "repo_full_name": "o/r",
                "pr_number": 1,
                "agent": "test-agent",
                "pr_key": "o/r#1",
            }

            gh = _FakeGitHubTokenPool(payload)
            pr_df, regions_df, conflict_files_df, _, runlog_df, _ = extract_one(
                r,
                gh,
                run_id="test-run",
                repo_path=str(repo),
            )

            self.assertFalse(pr_df.empty)
            self.assertFalse(runlog_df.empty)
            self.assertIn(pr_df.iloc[0]["status_code"], {"OK_CONFLICT", "ERR_VALIDATION"})
            self.assertGreaterEqual(len(regions_df), 1)
            self.assertGreaterEqual(len(conflict_files_df), 1)

    def test_process_repo_batch_returns_output_frames(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            main_branch = self._init_repo(repo)

            (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "base")

            self._git(repo, "checkout", "-b", "feature")
            (repo / "app.py").write_text("value = 2\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "feature change")
            head_oid = self._git(repo, "rev-parse", "HEAD")

            self._git(repo, "checkout", main_branch)
            (repo / "app.py").write_text("value = 3\n", encoding="utf-8")
            self._git(repo, "add", "app.py")
            self._git(repo, "commit", "-m", "base change")
            base_oid = self._git(repo, "rev-parse", "HEAD")

            payload = {
                "data": {
                    "repository": {
                        "nameWithOwner": "o/r",
                        "defaultBranchRef": {"name": main_branch},
                        "primaryLanguage": {"name": "Python"},
                        "stargazerCount": 0,
                        "forkCount": 0,
                        "isArchived": False,
                        "isFork": False,
                        "pullRequest": {
                            "state": "OPEN",
                            "mergeable": "UNKNOWN",
                            "createdAt": "2024-01-01T00:00:00Z",
                            "closedAt": None,
                            "mergedAt": None,
                            "additions": 1,
                            "deletions": 1,
                            "changedFiles": 1,
                            "commits": {"totalCount": 1},
                            "baseRefName": main_branch,
                            "headRefName": "feature",
                            "baseRefOid": base_oid,
                            "headRefOid": head_oid,
                            "mergeCommit": None,
                        },
                    }
                }
            }

            repo_prs = [{
                "repo_full_name": "o/r",
                "pr_number": 1,
                "agent": "test-agent",
                "pr_key": "o/r#1",
            }]

            gh = _FakeGitHubTokenPool(payload)
            with patch.object(pipeline_main, "ensure_repo", return_value=str(repo)):
                outputs = pipeline_main.process_repo_batch("o/r", repo_prs, gh, "test-run")

            self.assertFalse(outputs[pipeline_main.OUT_PR].empty)
            self.assertFalse(outputs[pipeline_main.OUT_RUNLOG].empty)
            self.assertFalse(outputs[pipeline_main.OUT_REPO].empty)


if __name__ == "__main__":
    unittest.main()
