config
======

Runtime configuration loaded from environment variables or a ``.env`` file.
All pipeline settings and output paths are defined here.

Key extension flags
-------------------

- ``INCLUDE_MERGED``: include merged PRs in extraction when set to ``1``.
- ``RECOVER_BRANCH_UPDATES``: enable additive M2 branch-update conflict recovery.
- ``MERGE_ENGINE``: choose merge simulation mode (``worktree`` or ``merge_tree``).
- ``VALIDATE_DETERMINISM``: run repeated simulation checks for deterministic outcomes.
- ``EXISTING_DATASET_PR_PATHS``: comma-separated CSV/Parquet files used for dedup.

.. automodule:: config
   :members:
   :undoc-members: False
   :show-inheritance:
