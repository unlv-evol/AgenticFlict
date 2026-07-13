from __future__ import annotations

import sys
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from uuid import uuid4
from collections import defaultdict

import pandas as pd
from tqdm import tqdm

from config import (
    GITHUB_TOKENS,
    OUT_PR,
    OUT_REGIONS,
    OUT_CONFLICT_FILES,
    OUT_CONFLICT_FILE_COMMITS,
    OUT_REPO,
    OUT_RUNLOG,
    MAX_PRS,
    EXISTING_DATASET_PR_PATHS,
    MAX_REPO_WORKERS,
)
from github_client import GitHubTokenPool
from hf_loader import load_hf_split
from extractor import prepare_prs, extract_one
from git_ops import ensure_repo


def _is_parquet_path(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    return ext in {".parquet", ".pq"}


def _read_table(path: str, usecols: list[str] | None = None) -> pd.DataFrame:
    if _is_parquet_path(path):
        if usecols:
            return pd.read_parquet(path, columns=usecols)
        return pd.read_parquet(path)
    if usecols:
        return pd.read_csv(path, usecols=usecols)
    return pd.read_csv(path)


def _write_table(df: pd.DataFrame, path: str) -> None:
    if _is_parquet_path(path):
        df.to_parquet(path, index=False)
    else:
        df.to_csv(path, index=False)


class BufferedTableWriter:
    """Batch output writes to avoid reloading and rewriting full tables per PR."""

    def __init__(self, flush_rows: int = 1000) -> None:
        self.flush_rows = max(1, flush_rows)
        self._buffers: dict[str, list[pd.DataFrame]] = defaultdict(list)
        self._buffered_rows: dict[str, int] = defaultdict(int)

    def append(self, df: pd.DataFrame, path: str, dedupe_subset: list[str] | None = None) -> None:
        if df is None or df.empty:
            return

        self._buffers[path].append(df.copy())
        self._buffered_rows[path] += len(df)

        if self._buffered_rows[path] >= self.flush_rows:
            self.flush_path(path, dedupe_subset=dedupe_subset)

    def flush_path(self, path: str, dedupe_subset: list[str] | None = None) -> None:
        pending = self._buffers.get(path)
        if not pending:
            return

        merged = pd.concat(pending, ignore_index=True)
        if os.path.exists(path):
            old = _read_table(path)
            merged = pd.concat([old, merged], ignore_index=True)

        if dedupe_subset is not None:
            merged = merged.drop_duplicates(subset=dedupe_subset, keep="last")

        _write_table(merged, path)
        self._buffers[path].clear()
        self._buffered_rows[path] = 0

    def flush_all(self, dedupe_by_path: dict[str, list[str] | None]) -> None:
        for path in list(self._buffers):
            self.flush_path(path, dedupe_subset=dedupe_by_path.get(path))


def append_df(df: pd.DataFrame, path: str, dedupe_subset: list[str] | None = None) -> None:
    """Append a DataFrame to a CSV file with optional deduplication.

    Args:
        df: DataFrame to append. No-op if ``None`` or empty.
        path: Destination CSV file path. Created if it does not exist.
        dedupe_subset: Column names used to identify duplicates. When
            provided the entire file is rewritten with duplicates removed
            (last occurrence kept). When ``None``, rows are appended
            directly without deduplication.
    """
    if df is None or df.empty:
        return

    if os.path.exists(path):
        old = _read_table(path)
        merged = pd.concat([old, df], ignore_index=True)
    else:
        merged = df.copy()

    if dedupe_subset is not None:
        merged = merged.drop_duplicates(subset=dedupe_subset, keep="last")

    _write_table(merged, path)


def load_done_pr_keys(pr_path: str, retry_failed: bool = False) -> set[str]:
    """Load the set of already-processed PR keys from a prior run.

    Args:
        pr_path: Path to the PR output CSV written by a previous run.
        retry_failed: When ``True``, exclude rows whose ``status_code``
            starts with ``ERR_`` so that previously failed PRs are
            re-attempted in the current run.

    Returns:
        Set of ``pr_key`` strings to skip. Returns an empty set if the
        file does not exist or cannot be read.
    """
    if not os.path.exists(pr_path):
        return set()

    try:
        df = _read_table(pr_path, usecols=["pr_key", "status_code"])
    except Exception:
        return set()

    if "pr_key" not in df.columns:
        return set()

    df["pr_key"] = df["pr_key"].astype(str)

    if not retry_failed and "status_code" in df.columns:
        return set(df["pr_key"].dropna().tolist())

    if retry_failed and "status_code" in df.columns:
        done = df.loc[~df["status_code"].astype(str).str.startswith("ERR_"), "pr_key"]
        return set(done.dropna().tolist())

    return set(df["pr_key"].dropna().tolist())


def load_existing_pr_keys(paths: list[str]) -> set[str]:
    """Load PR keys from existing released dataset files to prevent re-emission.

    Attempts to read each path as Parquet first, then falls back to CSV.
    Tolerates missing files and read errors; simply skips them.

    Args:
        paths: List of file paths (CSV or Parquet) containing released dataset PR records.

    Returns:
        Set of PR keys found in any of the files.
    """
    existing_keys = set()
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        try:
            df = _read_table(path, usecols=["pr_key"])

            if "pr_key" in df.columns:
                existing_keys.update(df["pr_key"].astype(str).dropna().tolist())
        except Exception:
            # Skip files that fail to load
            pass
    
    return existing_keys


def group_prs_by_repo(prs: pd.DataFrame) -> dict[str, list[dict]]:
    """Group a DataFrame of PR records by repository.

    Args:
        prs: DataFrame with at least a ``repo_full_name`` column.

    Returns:
        Mapping of ``repo_full_name`` to a list of row dicts for that
        repository. Grouping improves cache locality when processing
        multiple PRs from the same repository.
    """
    grouped: dict[str, list[dict]] = defaultdict(list)
    for r in prs.to_dict(orient="records"):
        grouped[r["repo_full_name"]].append(r)
    return grouped


def _concat_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    non_empty = [df for df in frames if df is not None and not df.empty]
    if not non_empty:
        return pd.DataFrame()
    return pd.concat(non_empty, ignore_index=True)


def _build_pr_error_row(
    run_id: str,
    repo_full_name: str,
    pr_number: int,
    pr_key: str,
    agent: str | None,
    status_code: str,
    error_class: str,
    error_message: str,
) -> pd.DataFrame:
    return pd.DataFrame([{
        "run_id": run_id,
        "extracted_at": "",
        "pipeline_version": "",
        "pr_key": pr_key,
        "repo_full_name": repo_full_name,
        "pr_number": pr_number,
        "agent": agent,
        "status_code": status_code,
        "error_class": error_class,
        "error_message_trunc": error_message[:300],
    }])


def _build_runlog_error_row(
    run_id: str,
    repo_full_name: str,
    pr_number: int,
    pr_key: str,
    status_code: str,
    error_class: str,
    error_message: str,
) -> pd.DataFrame:
    return pd.DataFrame([{
        "run_id": run_id,
        "pr_key": pr_key,
        "repo_full_name": repo_full_name,
        "pr_number": pr_number,
        "status_code": status_code,
        "error_class": error_class,
        "error_message_trunc": error_message[:300],
    }])


def process_repo_batch(
    repo_full_name: str,
    repo_prs: list[dict],
    gh: GitHubTokenPool,
    run_id: str,
) -> dict[str, pd.DataFrame]:
    """Process one repository serially and return per-output DataFrames.

    Repository processing stays serial because merge simulation mutates the
    local worktree. Different repositories can run concurrently because they
    use distinct cache directories.
    """
    outputs: dict[str, list[pd.DataFrame]] = {
        OUT_PR: [],
        OUT_REGIONS: [],
        OUT_CONFLICT_FILES: [],
        OUT_CONFLICT_FILE_COMMITS: [],
        OUT_REPO: [],
        OUT_RUNLOG: [],
    }

    try:
        repo_path = ensure_repo(repo_full_name)
    except Exception as e:
        for r in repo_prs:
            pr_key = r["pr_key"]
            pr_number = int(r["pr_number"])
            outputs[OUT_PR].append(_build_pr_error_row(
                run_id,
                repo_full_name,
                pr_number,
                pr_key,
                r.get("agent"),
                "ERR_REPO_FETCH",
                "repo",
                str(e),
            ))
            outputs[OUT_RUNLOG].append(_build_runlog_error_row(
                run_id,
                repo_full_name,
                pr_number,
                pr_key,
                "ERR_REPO_FETCH",
                "repo",
                str(e),
            ))
        return {path: _concat_frames(frames) for path, frames in outputs.items()}

    for r in repo_prs:
        try:
            pr_df, regions_df, conflict_files_df, repo_df, runlog_df, conflict_file_commits_df = extract_one(
                r,
                gh,
                run_id,
                repo_path=repo_path,
            )
        except Exception as e:
            pr_key = r["pr_key"]
            pr_number = int(r["pr_number"])
            outputs[OUT_PR].append(_build_pr_error_row(
                run_id,
                repo_full_name,
                pr_number,
                pr_key,
                r.get("agent"),
                "ERR_UNCAUGHT",
                "unknown",
                str(e),
            ))
            outputs[OUT_RUNLOG].append(_build_runlog_error_row(
                run_id,
                repo_full_name,
                pr_number,
                pr_key,
                "ERR_UNCAUGHT",
                "unknown",
                str(e),
            ))
            continue

        outputs[OUT_PR].append(pr_df)
        outputs[OUT_REGIONS].append(regions_df)
        outputs[OUT_CONFLICT_FILES].append(conflict_files_df)
        outputs[OUT_CONFLICT_FILE_COMMITS].append(conflict_file_commits_df)
        outputs[OUT_REPO].append(repo_df)
        outputs[OUT_RUNLOG].append(runlog_df)

    return {path: _concat_frames(frames) for path, frames in outputs.items()}


def print_validation_summary(pr_path: str, regions_path: str) -> None:
    """Print validation coverage summary from current outputs."""
    if not os.path.exists(pr_path):
        print("[VALIDATION] PR output missing; skipped summary.")
        return

    try:
        pr_df = _read_table(pr_path)
    except Exception as e:
        print(f"[VALIDATION] Failed reading PR output: {e}")
        return

    if pr_df.empty:
        print("[VALIDATION] PR output empty; skipped summary.")
        return

    if "status_code" in pr_df.columns:
        print("[VALIDATION] PR status_code coverage:")
        print(pr_df["status_code"].fillna("<null>").value_counts(dropna=False).to_string())

    print("[VALIDATION] PR conflict_origin coverage:")
    if "conflict_origin" in pr_df.columns:
        print(pr_df["conflict_origin"].fillna("<null>").value_counts(dropna=False).to_string())
    else:
        print("  - conflict_origin column missing (likely fallback/error-only PR rows)")

    print("[VALIDATION] PR is_occurred coverage:")
    if "is_occurred" in pr_df.columns:
        print(pr_df["is_occurred"].fillna("<null>").value_counts(dropna=False).to_string())
    else:
        print("  - is_occurred column missing (likely fallback/error-only PR rows)")

    if os.path.exists(regions_path):
        try:
            reg_df = _read_table(regions_path, usecols=["region_id", "conflict_origin"])
            if not reg_df.empty:
                dupes = int(reg_df.duplicated(subset=["region_id"]).sum())
                print(f"[VALIDATION] Duplicate region_id rows: {dupes}")
                print("[VALIDATION] Region conflict_origin coverage:")
                print(reg_df["conflict_origin"].fillna("<null>").value_counts(dropna=False).to_string())
        except Exception as e:
            print(f"[VALIDATION] Failed reading regions output: {e}")


def main() -> int:
    """Entry point for the AgenticFlict extraction pipeline.

    Loads PR records from the configured HuggingFace dataset (or local
    Parquet), normalises them, groups by repository, clones/fetches each
    repository once, then runs merge simulation for every PR. Supports
    checkpoint/resume: already-processed PR keys are skipped on restart.
    Set ``RETRY_FAILED=1`` in the environment to re-run errored PRs.

    Returns:
        Exit code: ``0`` on success, ``2`` if no GitHub tokens are configured.
    """
    if not GITHUB_TOKENS:
        print("ERROR: Set GITHUB_TOKENS in .env (comma-separated).")
        return 2

    raw_df = load_hf_split()
    gh = GitHubTokenPool(GITHUB_TOKENS)

    prs = prepare_prs(raw_df)

    # Optional cap for debugging/smaller runs
    if MAX_PRS > 0:
        prs = prs.head(MAX_PRS).copy()

    # Resume support
    retry_failed = os.environ.get("RETRY_FAILED", "0") == "1"
    done_pr_keys = load_done_pr_keys(OUT_PR, retry_failed=retry_failed)

    # Load existing dataset PR keys to prevent re-emission
    existing_pr_keys = load_existing_pr_keys(EXISTING_DATASET_PR_PATHS)
    all_skip_keys = done_pr_keys | existing_pr_keys

    if all_skip_keys:
        prs = prs[~prs["pr_key"].isin(all_skip_keys)].copy()

    print(f"[RESUME] Already processed PRs: {len(done_pr_keys)}")
    print(f"[RESUME] Existing dataset PRs: {len(existing_pr_keys)}")
    print(f"[RESUME] Total PRs to skip: {len(all_skip_keys)}")
    print(f"[RESUME] Remaining PRs to process: {len(prs)}")
    print("[INFO] Processing OPEN, CLOSED-unmerged, and optionally MERGED PRs (INCLUDE_MERGED flag).")

    if len(prs) == 0:
        print("[OK] Nothing to do.")
        return 0

    # Sorting improves locality before grouping
    prs = prs.sort_values(["repo_full_name", "pr_number"]).copy()
    grouped = group_prs_by_repo(prs)

    print(f"[INFO] Repositories to process: {len(grouped)}")

    run_id = str(uuid4())
    writer = BufferedTableWriter(flush_rows=1000)
    repo_workers = min(MAX_REPO_WORKERS, len(grouped))
    dedupe_by_path = {
        OUT_PR: ["pr_key"],
        OUT_REGIONS: ["region_id"],
        OUT_CONFLICT_FILES: ["pr_key", "file_path", "conflict_origin", "resolving_oid"],
        OUT_CONFLICT_FILE_COMMITS: ["pr_key", "file_path", "conflict_origin", "resolving_oid"],
        OUT_REPO: ["repo_full_name"],
        OUT_RUNLOG: None,
    }
    print(f"[INFO] Repository workers: {repo_workers}")

    if repo_workers == 1:
        repo_results = (
            process_repo_batch(repo_full_name, repo_prs, gh, run_id)
            for repo_full_name, repo_prs in grouped.items()
        )
        progress = tqdm(repo_results, total=len(grouped), desc="Repositories")
        for repo_output in progress:
            for path, df in repo_output.items():
                writer.append(df, path, dedupe_subset=dedupe_by_path[path])
    else:
        with ThreadPoolExecutor(max_workers=repo_workers) as executor:
            futures = {
                executor.submit(process_repo_batch, repo_full_name, repo_prs, gh, run_id): (repo_full_name, repo_prs)
                for repo_full_name, repo_prs in grouped.items()
            }
            progress = tqdm(as_completed(futures), total=len(futures), desc="Repositories")
            for future in progress:
                try:
                    repo_output = future.result()
                except Exception as e:
                    repo_full_name, repo_prs = futures[future]
                    repo_output = process_repo_batch(
                        repo_full_name,
                        repo_prs,
                        gh,
                        run_id,
                    )
                    repo_output[OUT_RUNLOG] = pd.concat([
                        repo_output[OUT_RUNLOG],
                        _build_runlog_error_row(
                            run_id,
                            repo_full_name,
                            -1,
                            f"{repo_full_name}#<repo>",
                            "ERR_EXECUTOR",
                            "unknown",
                            str(e),
                        ),
                    ], ignore_index=True)

                for path, df in repo_output.items():
                    writer.append(df, path, dedupe_subset=dedupe_by_path[path])

    writer.flush_all(dedupe_by_path)

    print("[OK] Wrote/updated:")
    print(" -", OUT_PR)
    print(" -", OUT_REGIONS)
    print(" -", OUT_CONFLICT_FILES)
    print(" -", OUT_CONFLICT_FILE_COMMITS)
    print(" -", OUT_REPO)
    print(" -", OUT_RUNLOG)
    print_validation_summary(OUT_PR, OUT_REGIONS)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())