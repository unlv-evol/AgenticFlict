from __future__ import annotations

from typing import List, Dict, Any, Tuple
from uuid import uuid4

import pandas as pd
from tqdm import tqdm

from config import (
    MAX_PRS,
    EXTRACTED_AT,
    PIPELINE_VERSION,
    INCLUDE_MERGED,
    RECOVER_BRANCH_UPDATES,
    MERGE_ENGINE,
    VALIDATE_DETERMINISM,
)
from github_client import GitHubTokenPool
from git_ops import (
    ensure_repo,
    merge_test,
    last_touch_commit,
    conflict_type_for_path,
    resolve_base_oid_before,
    list_pr_merge_commits,
     merge_tree_check,
     commit_tree_oid
)
from normalize import normalize_prs
from schema import PRRow, to_dict


def _err_class(status_code: str) -> str:
    """Map a pipeline status code to a coarse error class label.

    Args:
        status_code: Pipeline status code, e.g. ``ERR_GH_API`` or
            ``SKIP_MERGED_PR``.

    Returns:
        One of ``"api"``, ``"repo"``, ``"missing_ref"``, ``"merge"``,
        ``"filtered"``, or ``"unknown"``.
    """
    if status_code.startswith("ERR_GH"):
        return "api"
    if status_code.startswith("ERR_REPO"):
        return "repo"
    if status_code.startswith("ERR_MISSING"):
        return "missing_ref"
    if status_code.startswith("ERR_MERGE"):
        return "merge"
    if status_code.startswith("SKIP_"):
        return "filtered"
    return "unknown"


def _validate_pr_provenance(pr_row: PRRow) -> list[str]:
    """Validate provenance invariants for a PR row and return issues."""
    issues: list[str] = []

    if pr_row.conflict_origin == "merge_commit" and not pr_row.resolving_oid:
        issues.append("merge_commit_missing_resolving_oid")

    if pr_row.conflict_origin == "counterfactual":
        if pr_row.is_occurred is not False:
            issues.append("counterfactual_is_occurred_must_be_false")
        if not pr_row.base_cf_oid:
            issues.append("counterfactual_missing_base_cf_oid")

    if pr_row.is_occurred is True and pr_row.conflict_origin not in {"merge_commit"}:
        issues.append("is_occurred_true_requires_merge_commit_origin")

    return issues


def prepare_prs(raw_df: pd.DataFrame) -> pd.DataFrame:
    """Normalise raw PR rows into the canonical pipeline format.

    Applies :func:`normalize.normalize_prs` to parse heterogeneous field
    names, drops rows with missing ``repo_full_name`` or ``pr_number``,
    casts ``pr_number`` to ``int``, and constructs the canonical
    ``pr_key`` identifier (``{repo_full_name}#{pr_number}``).

    Args:
        raw_df: Raw DataFrame as loaded by :func:`hf_loader.load_hf_split`.

    Returns:
        Cleaned DataFrame with columns ``repo_full_name``, ``pr_number``,
        ``agent``, and ``pr_key``.
    """
    prs = normalize_prs(raw_df).dropna(subset=["repo_full_name", "pr_number"]).copy()
    prs["pr_number"] = prs["pr_number"].astype(int)
    prs["pr_key"] = prs["repo_full_name"].astype(str) + "#" + prs["pr_number"].astype(str)
    return prs


def extract_one(
    r: Dict[str, Any],
    gh: GitHubTokenPool,
    run_id: str,
    repo_path: str | None = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Process a single PR through the full extraction pipeline.

    Executes seven sequential steps:

    1. Fetch repository and PR metadata via GitHub GraphQL.
    2. Filter out merged PRs (stored only in the run log).
    3. Clone or fetch the repository to the local cache.
    4. Determine simulation anchors (commit OIDs for base and head).
    5. Run a local ``git merge`` simulation.
    6. Build the conflict-files table with file-level metrics.
    7. Build the conflict-regions table with line-level details.

    Failures at any step are captured as structured error rows so the
    pipeline can continue with subsequent PRs without raising.

    Args:
        r: Dict representing a single normalised PR row (output of
            :func:`prepare_prs`).
        gh: Token pool used for GitHub GraphQL calls.
        run_id: UUID string identifying the current pipeline run.
        repo_path: Pre-cloned repository path. When ``None`` the repository
            is cloned/fetched inside this function.

    Returns:
        A 6-tuple of DataFrames:
        ``(pr_df, regions_df, conflict_files_df, repo_df, runlog_df,
        conflict_file_commits_df)``. Any DataFrame may be empty if the
        corresponding data is unavailable for this PR.
    """
    repo_full_name = r["repo_full_name"]
    pr_number = int(r["pr_number"])
    agent = r.get("agent")
    pr_key = r.get("pr_key") or f"{repo_full_name}#{pr_number}"

    pr_rows: List[Dict[str, Any]] = []
    region_rows: List[Dict[str, Any]] = []
    conflict_file_rows: List[Dict[str, Any]] = []
    conflict_file_commit_rows: List[Dict[str, Any]] = []
    repo_rows_by_repo: Dict[str, Dict[str, Any]] = {}
    runlog_rows: List[Dict[str, Any]] = []

    pr_row = PRRow(
        run_id=run_id,
        extracted_at=EXTRACTED_AT,
        pipeline_version=PIPELINE_VERSION,
        pr_key=pr_key,
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        agent=agent,
    )

    # ------------------------------------------------------------------
    # Step 1: GitHub GraphQL repo + PR metadata
    # ------------------------------------------------------------------
    try:
        owner, name = repo_full_name.split("/", 1)
        data = gh.fetch_repo_and_pr(owner, name, pr_number)
        repo = data["data"]["repository"]
        pr = (repo or {}).get("pullRequest")

        if pr is None:
            pr_row.status_code = "ERR_PR_NOT_FOUND"
            pr_row.error_class = _err_class(pr_row.status_code)

            pr_rows.append(to_dict(pr_row))
            runlog_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "status_code": pr_row.status_code,
                "error_class": pr_row.error_class,
            })
            return (
                pd.DataFrame(pr_rows),
                pd.DataFrame(region_rows),
                pd.DataFrame(conflict_file_rows),
                pd.DataFrame(list(repo_rows_by_repo.values())),
                pd.DataFrame(runlog_rows),
                pd.DataFrame(conflict_file_commit_rows),
            )

        # Only keep repo rows for PRs that are actually stored in the dataset.
        # We do not populate repo_rows_by_repo yet for merged PRs because they
        # are filtered out later and should not appear in repo.csv.

        pr_row.gh_state = pr.get("state")
        pr_row.gh_mergeable_at_extraction = pr.get("mergeable")
        pr_row.created_at = pr.get("createdAt")
        pr_row.closed_at = pr.get("closedAt")
        pr_row.merged_at = pr.get("mergedAt")

        pr_row.pr_additions = pr.get("additions")
        pr_row.pr_deletions = pr.get("deletions")
        pr_row.pr_changed_files = pr.get("changedFiles")
        pr_row.pr_commits = (pr.get("commits") or {}).get("totalCount")

        pr_row.base_ref_name = pr.get("baseRefName")
        pr_row.head_ref_name = pr.get("headRefName")
        pr_row.base_oid = pr.get("baseRefOid")
        pr_row.head_oid = pr.get("headRefOid")
        pr_row.merge_commit_oid = (pr.get("mergeCommit") or {}).get("oid")

        repo_row = {
            "run_id": run_id,
            "extracted_at": EXTRACTED_AT,
            "pipeline_version": PIPELINE_VERSION,
            "repo_full_name": repo.get("nameWithOwner") or repo_full_name,
            "default_branch": (repo.get("defaultBranchRef") or {}).get("name"),
            "primary_language": (repo.get("primaryLanguage") or {}).get("name"),
            "stargazer_count": repo.get("stargazerCount"),
            "fork_count": repo.get("forkCount"),
            "is_archived": repo.get("isArchived"),
            "is_fork": repo.get("isFork"),
        }

    except Exception as e:
        pr_row.status_code = "ERR_GH_API"
        pr_row.error_message_trunc = str(e)[:300]
        pr_row.error_class = _err_class(pr_row.status_code)

        pr_rows.append(to_dict(pr_row))
        runlog_rows.append({
            "run_id": run_id,
            "extracted_at": EXTRACTED_AT,
            "pipeline_version": PIPELINE_VERSION,
            "pr_key": pr_key,
            "repo_full_name": repo_full_name,
            "pr_number": pr_number,
            "status_code": pr_row.status_code,
            "error_class": pr_row.error_class,
            "error_message_trunc": pr_row.error_message_trunc,
        })
        return (
            pd.DataFrame(pr_rows),
            pd.DataFrame(region_rows),
            pd.DataFrame(conflict_file_rows),
            pd.DataFrame(list(repo_rows_by_repo.values())),
            pd.DataFrame(runlog_rows),
            pd.DataFrame(conflict_file_commit_rows),
        )

    # ------------------------------------------------------------------
    # Step 2: Handle merged vs unmerged PRs (gate on INCLUDE_MERGED flag)
    # ------------------------------------------------------------------
    is_merged = (pr_row.gh_state == "MERGED") or (pr_row.gh_state == "CLOSED" and pr_row.merged_at)
    
    if is_merged and not INCLUDE_MERGED:
        # Legacy behavior: skip merged PRs
        runlog_rows.append({
            "run_id": run_id,
            "extracted_at": EXTRACTED_AT,
            "pipeline_version": PIPELINE_VERSION,
            "pr_key": pr_key,
            "repo_full_name": repo_full_name,
            "pr_number": pr_number,
            "status_code": "SKIP_MERGED_PR",
            "error_class": "filtered",
        })
        return (
            pd.DataFrame(),
            pd.DataFrame(),
            pd.DataFrame(),
            pd.DataFrame(),
            pd.DataFrame(runlog_rows),
            pd.DataFrame(),
        )

    # Set provenance for unmerged paths (will be updated for merged).
    if pr_row.gh_state == "OPEN":
        pr_row.conflict_origin = "unmerged_open"
        pr_row.is_occurred = False
    elif pr_row.gh_state == "CLOSED" and not is_merged:
        pr_row.conflict_origin = "unmerged_closed"
        pr_row.is_occurred = False
    elif is_merged:
        # Provenance will be set in Step 4 based on M1/M3 class.
        pass

    # Extract merge commit metadata for classification (if merged)
    pr_row.merge_commit_parents = None
    if is_merged:
        mc = (pr.get("mergeCommit") or {})
        pr_row.merge_commit_oid = mc.get("oid")
        parent_info = (mc.get("parents") or {})
        pr_row.merge_commit_parents = parent_info.get("totalCount")

    # Since this PR will be retained, keep the repo row too.
    repo_rows_by_repo[repo_full_name] = repo_row

    # ------------------------------------------------------------------
    # Step 3: Materialize repository locally
    # ------------------------------------------------------------------
    try:
        if repo_path is None:
            repo_path = ensure_repo(repo_full_name)
        # repo_path = ensure_repo(repo_full_name)
    except Exception as e:
        pr_row.status_code = "ERR_REPO_FETCH"
        pr_row.error_message_trunc = str(e)[:300]
        pr_row.error_class = _err_class(pr_row.status_code)

        pr_rows.append(to_dict(pr_row))
        runlog_rows.append({
            "run_id": run_id,
            "extracted_at": EXTRACTED_AT,
            "pipeline_version": PIPELINE_VERSION,
            "pr_key": pr_key,
            "repo_full_name": repo_full_name,
            "pr_number": pr_number,
            "status_code": pr_row.status_code,
            "error_class": pr_row.error_class,
            "error_message_trunc": pr_row.error_message_trunc,
        })
        return (
            pd.DataFrame(pr_rows),
            pd.DataFrame(region_rows),
            pd.DataFrame(conflict_file_rows),
            pd.DataFrame(list(repo_rows_by_repo.values())),
            pd.DataFrame(runlog_rows),
            pd.DataFrame(conflict_file_commit_rows),
        )

    # ------------------------------------------------------------------
    # Step 4: Determine simulation anchors
    # OPEN PRs  -> current base_oid/current head_oid
    # CLOSED-unmerged PRs -> base branch state at closedAt + available current head_oid
    # MERGED PRs (M1/M3) -> depends on merge commit structure
    # ------------------------------------------------------------------
    if not pr_row.head_oid:
        pr_row.status_code = "ERR_MISSING_OID"
        pr_row.error_class = _err_class(pr_row.status_code)
        pr_row.error_message_trunc = "head_oid missing"

        pr_rows.append(to_dict(pr_row))
        runlog_rows.append({
            "run_id": run_id,
            "extracted_at": EXTRACTED_AT,
            "pipeline_version": PIPELINE_VERSION,
            "pr_key": pr_key,
            "repo_full_name": repo_full_name,
            "pr_number": pr_number,
            "status_code": pr_row.status_code,
            "error_class": pr_row.error_class,
            "error_message_trunc": pr_row.error_message_trunc,
        })
        return (
            pd.DataFrame(pr_rows),
            pd.DataFrame(region_rows),
            pd.DataFrame(conflict_file_rows),
            pd.DataFrame(list(repo_rows_by_repo.values())),
            pd.DataFrame(runlog_rows),
            pd.DataFrame(conflict_file_commit_rows),
        )

    if pr_row.gh_state == "OPEN":
        if not pr_row.base_oid:
            pr_row.status_code = "ERR_MISSING_OID"
            pr_row.error_class = _err_class(pr_row.status_code)
            pr_row.error_message_trunc = "base_oid missing for open PR"

            pr_rows.append(to_dict(pr_row))
            runlog_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "status_code": pr_row.status_code,
                "error_class": pr_row.error_class,
                "error_message_trunc": pr_row.error_message_trunc,
            })
            return (
                pd.DataFrame(pr_rows),
                pd.DataFrame(region_rows),
                pd.DataFrame(conflict_file_rows),
                pd.DataFrame(list(repo_rows_by_repo.values())),
                pd.DataFrame(runlog_rows),
                pd.DataFrame(conflict_file_commit_rows),
            )

        pr_row.simulation_mode = "open_current"
        pr_row.simulation_anchor_time = EXTRACTED_AT
        pr_row.base_sim_oid = pr_row.base_oid
        pr_row.head_sim_oid = pr_row.head_oid

    elif is_merged:
        # Merged PR: classify as NONE / M1 / M3 (Algorithm 1)
        mc = pr.get("mergeCommit") or {}
        nparents = pr_row.merge_commit_parents or 0
        nodes = [n["oid"] for n in (mc.get("parents") or {}).get("nodes", [])]

        if not mc:
            # NONE: merged but no merge commit recorded on the API response.
            # Do NOT fall through to counterfactual (M3) recovery 
            # ClassifyMergedPR treats this as a distinct, unrecoverable case.
            pr_row.conflict_origin = "merge_commit"
            pr_row.is_occurred = None
            pr_row.status_code = "ERR_MISSING_OID"
            pr_row.error_class = "missing_ref"
            pr_row.error_message_trunc = "merged PR has no mergeCommit metadata"

            pr_rows.append(to_dict(pr_row))
            runlog_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "status_code": pr_row.status_code,
                "error_class": pr_row.error_class,
                "error_message_trunc": pr_row.error_message_trunc,
            })
            return (
                pd.DataFrame(pr_rows),
                pd.DataFrame(region_rows),
                pd.DataFrame(conflict_file_rows),
                pd.DataFrame(list(repo_rows_by_repo.values())),
                pd.DataFrame(runlog_rows),
                pd.DataFrame(conflict_file_commit_rows),
            )

        if nparents >= 2 and len(nodes) >= 2:
            # M1: replay merge commit parents
            pr_row.conflict_origin = "merge_commit"
            pr_row.is_occurred = True
            pr_row.resolving_oid = pr_row.merge_commit_oid
            pr_row.simulation_mode = "merged_replay_parents"
            pr_row.simulation_anchor_time = pr_row.merged_at
            pr_row.base_sim_oid = nodes[0]  # base side (M^1)
            pr_row.head_sim_oid = nodes[1]  # head side (M^2)
        else:
            # M3: counterfactual squash/rebase
            pr_row.conflict_origin = "counterfactual"
            pr_row.is_occurred = False
            pr_row.simulation_mode = "merged_counterfactual"
            pr_row.simulation_anchor_time = pr_row.merged_at
            pr_row.head_sim_oid = pr_row.head_oid
            pr_row.base_sim_oid = resolve_base_oid_before(
                repo_path, pr_row.base_ref_name, pr_row.merged_at
            )
            pr_row.base_cf_oid = pr_row.base_sim_oid
            if not pr_row.base_sim_oid:
                pr_row.status_code = "ERR_BASE_SIM_OID"
                pr_row.error_class = "missing_ref"
                pr_row.error_message_trunc = "failed to resolve base commit before mergedAt"
                pr_rows.append(to_dict(pr_row))
                runlog_rows.append({
                    "run_id": run_id,
                    "extracted_at": EXTRACTED_AT,
                    "pipeline_version": PIPELINE_VERSION,
                    "pr_key": pr_key,
                    "repo_full_name": repo_full_name,
                    "pr_number": pr_number,
                    "status_code": pr_row.status_code,
                    "error_class": pr_row.error_class,
                    "error_message_trunc": pr_row.error_message_trunc,
                })
                return (
                    pd.DataFrame(pr_rows),
                    pd.DataFrame(region_rows),
                    pd.DataFrame(conflict_file_rows),
                    pd.DataFrame(list(repo_rows_by_repo.values())),
                    pd.DataFrame(runlog_rows),
                    pd.DataFrame(conflict_file_commit_rows),
                )

    else:
        # closed-unmerged PR
        pr_row.simulation_mode = "closed_base_at_close"
        pr_row.simulation_anchor_time = pr_row.closed_at
        pr_row.head_sim_oid = pr_row.head_oid
        pr_row.base_sim_oid = resolve_base_oid_before(
            repo_path,
            pr_row.base_ref_name,
            pr_row.closed_at,
        )

        if not pr_row.base_sim_oid:
            pr_row.status_code = "ERR_BASE_SIM_OID"
            pr_row.error_class = "missing_ref"
            pr_row.error_message_trunc = "failed to resolve base commit before closedAt"

            pr_rows.append(to_dict(pr_row))
            runlog_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "status_code": pr_row.status_code,
                "error_class": pr_row.error_class,
                "error_message_trunc": pr_row.error_message_trunc,
                "simulation_mode": pr_row.simulation_mode,
                "simulation_anchor_time": pr_row.simulation_anchor_time,
            })
            return (
                pd.DataFrame(pr_rows),
                pd.DataFrame(region_rows),
                pd.DataFrame(conflict_file_rows),
                pd.DataFrame(list(repo_rows_by_repo.values())),
                pd.DataFrame(runlog_rows),
                pd.DataFrame(conflict_file_commit_rows),
            )

    # ------------------------------------------------------------------
    # Step 5: Merge simulation
    # ------------------------------------------------------------------
    ok, metrics, regions, conflict_files, detail = merge_test(
        repo_path,
        pr_row.base_sim_oid,
        pr_row.head_sim_oid,
        merge_engine=MERGE_ENGINE,
    )

    tree_equality_check = "not_applicable"

    if VALIDATE_DETERMINISM:
        if pr_row.conflict_origin == "merge_commit" and pr_row.resolving_oid:
            # PDF Validation Plan item 1: MergeTree(M1, M2) must produce the
            # same tree as the actual merge commit M. A mismatch means Git
            # used something other than a plain recursive merge (a merge
            # strategy option, or a .gitattributes merge driver) — Threat
            # (i) in §11 — so any conflict we "recovered" here is a false
            # positive that never occurred in the real merge.
            _, mt_tree_oid, _mt_paths = merge_tree_check(
                repo_path, pr_row.base_sim_oid, pr_row.head_sim_oid
            )
            actual_tree_oid = commit_tree_oid(repo_path, pr_row.resolving_oid)

            if mt_tree_oid and actual_tree_oid:
                tree_equality_check = "match" if mt_tree_oid == actual_tree_oid else "mismatch"
            else:
                tree_equality_check = "error"

            if tree_equality_check == "mismatch":
                pr_row.status_code = "ERR_STRATEGY_MERGE_SUSPECTED"
                pr_row.error_class = "merge"
                pr_row.error_message_trunc = (
                    "merge-tree(M1,M2) tree != tree(M): recovered conflict may be a "
                    "false positive (non-default merge strategy or merge driver)"
                )[:300]
                pr_rows.append(to_dict(pr_row))
                runlog_rows.append({
                    "run_id": run_id,
                    "extracted_at": EXTRACTED_AT,
                    "pipeline_version": PIPELINE_VERSION,
                    "pr_key": pr_key,
                    "repo_full_name": repo_full_name,
                    "pr_number": pr_number,
                    "status_code": pr_row.status_code,
                    "error_class": pr_row.error_class,
                    "error_message_trunc": pr_row.error_message_trunc,
                    "tree_equality_check": tree_equality_check,
                    "merge_tree_oid": mt_tree_oid,
                    "actual_merge_tree_oid": actual_tree_oid,
                })
                return (
                    pd.DataFrame(pr_rows),
                    pd.DataFrame(region_rows),
                    pd.DataFrame(conflict_file_rows),
                    pd.DataFrame(list(repo_rows_by_repo.values())),
                    pd.DataFrame(runlog_rows),
                    pd.DataFrame(conflict_file_commit_rows),
                )

        # Repeatability self-consistency check, secondary safety net across all simulation modes 
        ok2, metrics2, _, _, _ = merge_test(
            repo_path,
            pr_row.base_sim_oid,
            pr_row.head_sim_oid,
            merge_engine=MERGE_ENGINE,
        )
    
        det_a = bool((not ok) and metrics and metrics.has_text_conflict)
        det_b = bool((not ok2) and metrics2 and metrics2.has_text_conflict)
        if det_a != det_b:
            pr_row.status_code = "ERR_NONDETERMINISTIC"
            pr_row.error_class = "merge"
            pr_row.error_message_trunc = "determinism gate failed: repeated merge outcome mismatch"
            pr_rows.append(to_dict(pr_row))
            runlog_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "status_code": pr_row.status_code,
                "error_class": pr_row.error_class,
                "error_message_trunc": pr_row.error_message_trunc,
                "tree_equality_check": tree_equality_check,
            })
            return (
                pd.DataFrame(pr_rows),
                pd.DataFrame(region_rows),
                pd.DataFrame(conflict_file_rows),
                pd.DataFrame(list(repo_rows_by_repo.values())),
                pd.DataFrame(runlog_rows),
                pd.DataFrame(conflict_file_commit_rows),
            )

    if ok:
        pr_row.status_code = "OK_MERGE_CLEAN"
        pr_row.conflict_label = False
    else:
        if metrics and metrics.has_text_conflict:
            pr_row.status_code = "OK_CONFLICT"
            pr_row.conflict_label = True
        else:
            pr_row.status_code = "ERR_MERGE_FAILED"
            pr_row.conflict_label = None

    pr_row.error_class = _err_class(pr_row.status_code)
    pr_row.error_message_trunc = (detail or "")[:300]

    if metrics is not None:
        pr_row.num_conflict_files = metrics.num_conflict_files
        pr_row.num_conflict_regions = metrics.num_conflict_hunks
        pr_row.conflict_lines = metrics.conflict_lines

    if regions:
        sizes = [int(x.get("total_region_lines") or 0) for x in regions]
        pr_row.max_region_lines = max(sizes) if sizes else None
        pr_row.mean_region_lines = (sum(sizes) / len(sizes)) if sizes else None

    pr_rows.append(to_dict(pr_row))

    runlog_rows.append({
        "run_id": run_id,
        "extracted_at": EXTRACTED_AT,
        "pipeline_version": PIPELINE_VERSION,
        "pr_key": pr_key,
        "repo_full_name": repo_full_name,
        "pr_number": pr_number,
        "base_oid": pr_row.base_oid,
        "head_oid": pr_row.head_oid,
        "base_sim_oid": pr_row.base_sim_oid,
        "head_sim_oid": pr_row.head_sim_oid,
        "simulation_mode": pr_row.simulation_mode,
        "simulation_anchor_time": pr_row.simulation_anchor_time,
        "status_code": pr_row.status_code,
        "error_class": pr_row.error_class,
        "error_message_trunc": pr_row.error_message_trunc,
        "tree_equality_check": tree_equality_check,
    })

    # ------------------------------------------------------------------
    # Step 6: Conflict-file table + file-level attribution
    # ------------------------------------------------------------------
    if conflict_files:
        counts: Dict[str, Dict[str, int]] = {}
        for reg in regions:
            fp = reg.get("file_path")
            if not fp:
                continue
            counts.setdefault(fp, {"num_regions_in_file": 0, "conflict_lines_in_file": 0})
            counts[fp]["num_regions_in_file"] += 1
            counts[fp]["conflict_lines_in_file"] += int(reg.get("total_region_lines") or 0)

        for fp in conflict_files:
            file_ext = ("." + fp.split(".")[-1].lower()) if "." in fp else ""
            ctype, stage_mask = conflict_type_for_path(repo_path, fp)

            conflict_file_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "agent": agent,
                "base_oid": pr_row.base_sim_oid,
                "head_oid": pr_row.head_sim_oid,
                "file_path": fp,
                "file_ext": file_ext,
                "num_regions_in_file": counts.get(fp, {}).get("num_regions_in_file", 0),
                "conflict_lines_in_file": counts.get(fp, {}).get("conflict_lines_in_file", 0),
                "conflict_type": ctype,
                "conflict_stage_mask": stage_mask,
                "conflict_origin": pr_row.conflict_origin,
                "resolving_oid": pr_row.resolving_oid,
            })

            # Attribution uses the original available base/head OIDs for "last touch"
            head_touch = last_touch_commit(repo_path, pr_row.head_oid, fp)
            base_touch = last_touch_commit(repo_path, pr_row.base_oid, fp)
            conflict_file_commit_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "agent": agent,
                "base_oid": pr_row.base_sim_oid,
                "head_oid": pr_row.head_sim_oid,
                "file_path": fp,
                "file_ext": file_ext,
                "head_last_touch_oid": head_touch,
                "base_last_touch_oid": base_touch,
                "attribution_method": "git_log_last_touch",
                "conflict_origin": pr_row.conflict_origin,
                "resolving_oid": pr_row.resolving_oid,
            })

    # ------------------------------------------------------------------
    # Step 7: Region table
    # ------------------------------------------------------------------
    if regions:
        for reg in regions:
            fp = reg.get("file_path")
            if not fp:
                continue

            file_ext = ("." + fp.split(".")[-1].lower()) if "." in fp else ""
            # Collision-safe region ID: include origin and partial resolving_oid
            origin = pr_row.conflict_origin or "na"
            rtag = (pr_row.resolving_oid or "na")[:7] if pr_row.resolving_oid else "na"
            region_id = f"{pr_key}:{origin}:{rtag}:{fp}:{reg.get('conflict_index')}"

            region_rows.append({
                "run_id": run_id,
                "extracted_at": EXTRACTED_AT,
                "pipeline_version": PIPELINE_VERSION,
                "region_id": region_id,
                "pr_key": pr_key,
                "repo_full_name": repo_full_name,
                "pr_number": pr_number,
                "agent": agent,
                "base_oid": pr_row.base_sim_oid,
                "head_oid": pr_row.head_sim_oid,
                "file_path": fp,
                "file_ext": file_ext,
                "conflict_index": reg.get("conflict_index"),
                "start_line": reg.get("start_line"),
                "mid_line": reg.get("mid_line"),
                "end_line": reg.get("end_line"),
                "ours_lines": reg.get("ours_lines"),
                "theirs_lines": reg.get("theirs_lines"),
                "total_region_lines": reg.get("total_region_lines"),
                "ours_sha256": reg.get("ours_sha256"),
                "theirs_sha256": reg.get("theirs_sha256"),
                "ours_preview": reg.get("ours_preview"),
                "theirs_preview": reg.get("theirs_preview"),
                "ours_text": reg.get("ours_text"),
                "theirs_text": reg.get("theirs_text"),
                "conflict_origin": pr_row.conflict_origin,
                "resolving_oid": pr_row.resolving_oid,
            })

    # ------------------------------------------------------------------
    # Additive M2 pass: replay branch-update merges if enabled (for merged PRs)
    # ------------------------------------------------------------------
    if is_merged and RECOVER_BRANCH_UPDATES and pr_row.base_oid and pr_row.head_oid:
        n_bu = 0
        for upd in list_pr_merge_commits(repo_path, pr_row.base_oid, pr_row.head_oid):
            parents = upd.get("parents", [])
            if len(parents) < 2:
                continue
            ok2, m2, regs2, cfiles2, _ = merge_test(repo_path, parents[0], parents[1],merge_engine=MERGE_ENGINE)
            if (not ok2) and m2 and m2.has_text_conflict:
                n_bu += 1
                counts2: Dict[str, Dict[str, int]] = {}
                for reg in regs2:
                    fp = reg.get("file_path")
                    if not fp:
                        continue
                    counts2.setdefault(fp, {"num_regions_in_file": 0, "conflict_lines_in_file": 0})
                    counts2[fp]["num_regions_in_file"] += 1
                    counts2[fp]["conflict_lines_in_file"] += int(reg.get("total_region_lines") or 0)

                for fp in cfiles2:
                    file_ext = ("." + fp.split(".")[-1].lower()) if "." in fp else ""
                    ctype, stage_mask = conflict_type_for_path(repo_path, fp)
                    conflict_file_rows.append({
                        "run_id": run_id,
                        "extracted_at": EXTRACTED_AT,
                        "pipeline_version": PIPELINE_VERSION,
                        "pr_key": pr_key,
                        "repo_full_name": repo_full_name,
                        "pr_number": pr_number,
                        "agent": agent,
                        "base_oid": parents[0],
                        "head_oid": parents[1],
                        "file_path": fp,
                        "file_ext": file_ext,
                        "num_regions_in_file": counts2.get(fp, {}).get("num_regions_in_file", 0),
                        "conflict_lines_in_file": counts2.get(fp, {}).get("conflict_lines_in_file", 0),
                        "conflict_type": ctype,
                        "conflict_stage_mask": stage_mask,
                        "conflict_origin": "branch_update",
                        "resolving_oid": upd["commit"],
                    })

                    head_touch2 = last_touch_commit(repo_path, parents[1], fp)
                    base_touch2 = last_touch_commit(repo_path, parents[0], fp)
                    conflict_file_commit_rows.append({
                        "run_id": run_id,
                        "extracted_at": EXTRACTED_AT,
                        "pipeline_version": PIPELINE_VERSION,
                        "pr_key": pr_key,
                        "repo_full_name": repo_full_name,
                        "pr_number": pr_number,
                        "agent": agent,
                        "base_oid": parents[0],
                        "head_oid": parents[1],
                        "file_path": fp,
                        "file_ext": file_ext,
                        "head_last_touch_oid": head_touch2,
                        "base_last_touch_oid": base_touch2,
                        "attribution_method": "git_log_last_touch",
                        "conflict_origin": "branch_update",
                        "resolving_oid": upd["commit"],
                    })

                for reg in regs2:
                    fp = reg.get("file_path")
                    if not fp:
                        continue
                    file_ext = ("." + fp.split(".")[-1].lower()) if "." in fp else ""
                    rtag = upd["commit"][:7]
                    region_id_m2 = f"{pr_key}:branch_update:{rtag}:{fp}:{reg['conflict_index']}"
                    region_rows.append({
                        "run_id": run_id,
                        "extracted_at": EXTRACTED_AT,
                        "pipeline_version": PIPELINE_VERSION,
                        "region_id": region_id_m2,
                        "pr_key": pr_key,
                        "repo_full_name": repo_full_name,
                        "pr_number": pr_number,
                        "agent": agent,
                        "base_oid": parents[0],
                        "head_oid": parents[1],
                        "file_path": fp,
                        "file_ext": file_ext,
                        "conflict_index": reg.get("conflict_index"),
                        "start_line": reg.get("start_line"),
                        "mid_line": reg.get("mid_line"),
                        "end_line": reg.get("end_line"),
                        "ours_lines": reg.get("ours_lines"),
                        "theirs_lines": reg.get("theirs_lines"),
                        "total_region_lines": reg.get("total_region_lines"),
                        "ours_sha256": reg.get("ours_sha256"),
                        "theirs_sha256": reg.get("theirs_sha256"),
                        "ours_preview": reg.get("ours_preview"),
                        "theirs_preview": reg.get("theirs_preview"),
                        "ours_text": reg.get("ours_text"),
                        "theirs_text": reg.get("theirs_text"),
                        "conflict_origin": "branch_update",
                        "resolving_oid": upd["commit"],
                    })
        pr_row.num_branch_update_conflicts = n_bu

    # Validation gates: provenance invariants + region_id uniqueness
    issues = _validate_pr_provenance(pr_row)
    if region_rows:
        region_ids = [x.get("region_id") for x in region_rows if x.get("region_id")]
        if len(region_ids) != len(set(region_ids)):
            issues.append("duplicate_region_id")

    if issues:
        pr_row.status_code = "ERR_VALIDATION"
        pr_row.error_class = "unknown"
        pr_row.error_message_trunc = ";".join(issues)[:300]
        if pr_rows:
            pr_rows[-1] = to_dict(pr_row)
        else:
            pr_rows.append(to_dict(pr_row))
        if runlog_rows:
            runlog_rows[-1]["status_code"] = pr_row.status_code
            runlog_rows[-1]["error_class"] = pr_row.error_class
            runlog_rows[-1]["error_message_trunc"] = pr_row.error_message_trunc
            runlog_rows[-1]["validation_issues"] = ";".join(issues)

    # Persist M2 count on already-materialized PR row dict.
    if pr_rows:
        pr_rows[-1]["num_branch_update_conflicts"] = pr_row.num_branch_update_conflicts

    return (
        pd.DataFrame(pr_rows),
        pd.DataFrame(region_rows),
        pd.DataFrame(conflict_file_rows),
        pd.DataFrame(list(repo_rows_by_repo.values())),
        pd.DataFrame(runlog_rows),
        pd.DataFrame(conflict_file_commit_rows),
    )


def extract_all(
    raw_df: pd.DataFrame,
    gh: GitHubTokenPool,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Batch-process all PRs in a DataFrame.

    Convenience wrapper around :func:`extract_one` that processes every
    row in ``raw_df`` and concatenates the results. Suitable for small
    runs or exploratory use; for large-scale extraction prefer the
    checkpoint/resume logic in :mod:`main`.

    Args:
        raw_df: Raw DataFrame as loaded by :func:`hf_loader.load_hf_split`.
        gh: Token pool used for GitHub GraphQL calls.

    Returns:
        A 6-tuple of concatenated DataFrames in the same order as
        :func:`extract_one`.
    """
    run_id = str(uuid4())
    prs = prepare_prs(raw_df)

    if MAX_PRS > 0:
        prs = prs.head(MAX_PRS).copy()

    pr_parts = []
    region_parts = []
    cfile_parts = []
    repo_parts = []
    runlog_parts = []
    cfile_commit_parts = []

    for r in tqdm(prs.to_dict(orient="records"), total=len(prs)):
        pr_df, regions_df, conflict_files_df, repo_df, runlog_df, conflict_file_commits_df = extract_one(r, gh, run_id)
        pr_parts.append(pr_df)
        region_parts.append(regions_df)
        cfile_parts.append(conflict_files_df)
        repo_parts.append(repo_df)
        runlog_parts.append(runlog_df)
        cfile_commit_parts.append(conflict_file_commits_df)

    return (
        pd.concat(pr_parts, ignore_index=True) if pr_parts else pd.DataFrame(),
        pd.concat(region_parts, ignore_index=True) if region_parts else pd.DataFrame(),
        pd.concat(cfile_parts, ignore_index=True) if cfile_parts else pd.DataFrame(),
        pd.concat(repo_parts, ignore_index=True).drop_duplicates(subset=["repo_full_name"]) if repo_parts else pd.DataFrame(),
        pd.concat(runlog_parts, ignore_index=True) if runlog_parts else pd.DataFrame(),
        pd.concat(cfile_commit_parts, ignore_index=True) if cfile_commit_parts else pd.DataFrame(),
    )