"""Git worktree operations.

Core utilities for managing git worktrees in multi-agent workflows.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..core import proc
from .repo import get_main_repo
from .worktree_paths import compute_worktree_path


@dataclass
class WorktreeInfo:
    """Information about a git worktree.

    `branch` is the name hive uses for it ("main" for the main worktree);
    `head` is the branch actually checked out there ("" when detached),
    read from the same `git worktree list` call so no second spawn is
    needed to learn what the main repo is on.
    """

    branch: str
    path: Path
    is_main: bool = False
    head: str = ""


def _find_existing_worktree(branch: str, main_repo: Path) -> Path | None:
    """Look up the actual path of an existing worktree from git.

    Args:
        branch: Branch name to look up.
        main_repo: Path to main repository.

    Returns:
        Actual path if worktree exists in git, None otherwise.
    """
    for wt in list_worktrees(main_repo):
        if wt.branch == branch:
            return wt.path
    return None


def get_worktree_path(branch: str, main_repo: Path | None = None) -> Path:
    """Get the path for a worktree given a branch name.

    First checks git's actual worktree list for existing worktrees (which may
    live at a different path than the current template would produce). Falls
    back to computing the path from the parent_dir template for new worktrees.

    Args:
        branch: Branch name (or "main"/"1" for main repo).
        main_repo: Path to main repository. If None, auto-detected.

    Returns:
        Path to the worktree directory.

    Examples:
        >>> get_worktree_path("main")  # Returns main repo path
        >>> get_worktree_path("1")     # Returns main repo path
        >>> get_worktree_path("agent-2")  # Returns .worktrees/agent-2
    """
    if main_repo is None:
        main_repo = get_main_repo()

    # Special cases: "1" or "main" returns main repo
    if branch in ("1", "main"):
        return main_repo

    # Check git's actual worktree list first
    existing = _find_existing_worktree(branch, main_repo)
    if existing is not None:
        return existing

    # No existing worktree - compute where a new one would go
    return compute_worktree_path(branch, main_repo)


def list_worktrees(main_repo: Path | None = None) -> list[WorktreeInfo]:
    """List all git worktrees for the repository (one spawn).

    Args:
        main_repo: Path to main repository. If None, auto-detected.

    Returns:
        List of WorktreeInfo objects, main repo first.
    """
    if main_repo is None:
        main_repo = get_main_repo()

    result = proc.run(["git", "worktree", "list", "--porcelain"], cwd=main_repo)
    entries = _parse_worktree_list(result.stdout) if result.ok else []
    head = next((branch for path, branch in entries if path == main_repo), "")
    worktrees = [WorktreeInfo(branch="main", path=main_repo, is_main=True, head=head)]
    worktrees.extend(
        WorktreeInfo(branch=branch, path=path, head=branch)
        for path, branch in entries
        if path != main_repo and branch
    )
    return worktrees


def _parse_worktree_list(stdout: str) -> list[tuple[Path, str]]:
    """Parse `git worktree list --porcelain` into (path, branch) entries.

    `branch` is "" for a detached worktree. The main worktree is included.
    """
    entries: list[tuple[Path, str]] = []
    worktree_path = ""
    worktree_branch = ""

    for line in stdout.splitlines():
        if line.startswith("worktree "):
            worktree_path = line[9:]  # Remove "worktree " prefix
        elif line.startswith("branch refs/heads/"):
            worktree_branch = line[18:]  # Remove "branch refs/heads/" prefix
        elif line == "" and worktree_path:
            # End of worktree entry
            entries.append((Path(worktree_path), worktree_branch))
            worktree_path = ""
            worktree_branch = ""

    # Handle last entry if no trailing newline
    if worktree_path:
        entries.append((Path(worktree_path), worktree_branch))

    return entries


def worktree_exists(branch: str, main_repo: Path | None = None) -> bool:
    """Check if a worktree exists for a branch.

    Checks git's actual worktree list, not the computed path.

    Args:
        branch: Branch name to check.
        main_repo: Path to main repository. If None, auto-detected.

    Returns:
        True if worktree exists, False otherwise.
    """
    # "main" or "1" always exists
    if branch in ("1", "main"):
        return True

    if main_repo is None:
        main_repo = get_main_repo()

    return _find_existing_worktree(branch, main_repo) is not None


def is_worktree_dirty(worktree_path: Path) -> bool:
    """Check if a worktree has uncommitted changes.

    Args:
        worktree_path: Path to the worktree.

    Returns:
        True if worktree has uncommitted changes.
    """
    result = proc.run(
        ["git", "-C", str(worktree_path), "status", "--porcelain"],
        timeout=10,
    )
    if not result.ok:
        return False
    return bool(result.stdout.strip())


def _branch_ref_exists(main_repo: Path, ref: str) -> bool:
    """Check whether a ref (e.g. refs/heads/main) exists in the repo."""
    result = proc.run(
        ["git", "-C", str(main_repo), "show-ref", "--verify", "--quiet", ref],
        timeout=10,
    )
    return result.ok


def get_default_branch(main_repo: Path) -> str:
    """Get the default branch name (main or master).

    Args:
        main_repo: Path to the repository.

    Returns:
        Default branch name ("main" or "master").
    """
    # Check for main first
    if _branch_ref_exists(main_repo, "refs/heads/main"):
        return "main"

    # Check for master
    if _branch_ref_exists(main_repo, "refs/heads/master"):
        return "master"

    # Try to get from origin/HEAD
    result = proc.run(
        ["git", "-C", str(main_repo), "symbolic-ref", "refs/remotes/origin/HEAD"],
        timeout=10,
    )
    if not result.ok:
        return "main"
    # Output is like "refs/remotes/origin/main"
    return result.stdout.strip().split("/")[-1]


def _create_worktree_for_new_branch(
    main_repo: Path, worktree_path: Path, branch: str, env: dict[str, str] | None
) -> None:
    """Create a worktree with a brand-new branch, from origin or local default.

    Args:
        main_repo: Path to main repository.
        worktree_path: Where to create the worktree.
        branch: Name of the new branch.
        env: The env of these git calls (None: this process's own).
    """
    default_branch = get_default_branch(main_repo)

    # Try fetching from origin first
    proc.run(
        ["git", "-C", str(main_repo), "fetch", "origin", default_branch],
        timeout=60,
        env=env,
    )

    result = proc.run(
        [
            "git",
            "-C",
            str(main_repo),
            "worktree",
            "add",
            str(worktree_path),
            "-b",
            branch,
            f"origin/{default_branch}",
        ],
        timeout=30,
        env=env,
    )
    if not result.ok:
        # Fallback to local default branch
        proc.run(
            [
                "git",
                "-C",
                str(main_repo),
                "worktree",
                "add",
                str(worktree_path),
                "-b",
                branch,
                default_branch,
            ],
            timeout=30,
            check=True,
            env=env,
        )

    # Set up remote tracking
    proc.run(
        [
            "git",
            "-C",
            str(worktree_path),
            "config",
            f"branch.{branch}.remote",
            "origin",
        ],
        timeout=10,
    )
    proc.run(
        [
            "git",
            "-C",
            str(worktree_path),
            "config",
            f"branch.{branch}.merge",
            f"refs/heads/{branch}",
        ],
        timeout=10,
    )


def create_worktree(
    branch: str, main_repo: Path | None = None, env: dict[str, str] | None = None
) -> Path:
    """Create a new worktree for a branch.

    If the branch doesn't exist, creates it from the default branch.

    Args:
        branch: Branch name for the worktree.
        main_repo: Path to main repository. If None, auto-detected.
        env: The env of the fetch and `worktree add` calls, whose hooks
            (post-checkout) run here; None: this process's own.

    Returns:
        Path to the created worktree.

    Raises:
        ValueError: If branch is "main" or "1", or if branch is checked out elsewhere.
        FileExistsError: If worktree already exists.
    """
    if branch in ("main", "1"):
        raise ValueError("Cannot create worktree for main branch")

    if main_repo is None:
        main_repo = get_main_repo()

    # Check if branch is currently checked out in main repo
    current_branch = get_current_branch(main_repo)
    if current_branch == branch:
        raise ValueError(
            f"Branch '{branch}' is already checked out in the main repository"
        )

    # Use computed path (not git lookup) since we're creating a new worktree
    worktree_path = compute_worktree_path(branch, main_repo)

    if worktree_path.exists():
        raise FileExistsError(f"Worktree already exists: {worktree_path}")

    # Ensure parent directory exists
    worktree_path.parent.mkdir(parents=True, exist_ok=True)

    local_branch_exists = _branch_ref_exists(main_repo, f"refs/heads/{branch}")
    remote_branch_exists = _branch_ref_exists(
        main_repo, f"refs/remotes/origin/{branch}"
    )

    if local_branch_exists:
        # Use existing local branch
        proc.run(
            [
                "git",
                "-C",
                str(main_repo),
                "worktree",
                "add",
                str(worktree_path),
                branch,
            ],
            timeout=30,
            check=True,
            env=env,
        )
    elif remote_branch_exists:
        # Create from remote branch
        proc.run(
            [
                "git",
                "-C",
                str(main_repo),
                "worktree",
                "add",
                str(worktree_path),
                "-b",
                branch,
                f"origin/{branch}",
            ],
            timeout=30,
            check=True,
            env=env,
        )
    else:
        _create_worktree_for_new_branch(main_repo, worktree_path, branch, env)

    return worktree_path


def get_current_branch(repo_path: Path) -> str | None:
    """Get the current branch name for a repository.

    Args:
        repo_path: Path to the repository.

    Returns:
        Branch name, or None if detached HEAD.
    """
    result = proc.run(
        ["git", "-C", str(repo_path), "branch", "--show-current"],
        timeout=10,
    )
    if not result.ok:
        return None
    branch = result.stdout.strip()
    return branch if branch else None


def get_all_branches(main_repo: Path | None = None) -> list[str]:
    """Get all branches (local and remote) for the repository.

    Args:
        main_repo: Path to main repository. If None, auto-detected.

    Returns:
        List of unique branch names (without origin/ prefix).
    """
    if main_repo is None:
        main_repo = get_main_repo()

    result = proc.run(
        [
            "git",
            "-C",
            str(main_repo),
            "branch",
            "-a",
            "--format=%(refname:short)",
        ],
        timeout=10,
    )
    if not result.ok:
        return []

    branches = set()
    for line in result.stdout.splitlines():
        branch = line.strip()
        if not branch:
            continue
        # Skip origin/HEAD and bare "origin" (from HEAD shortening)
        if branch in ("origin/HEAD", "origin"):
            continue
        # Remove origin/ prefix
        if branch.startswith("origin/"):
            branch = branch[7:]
        branches.add(branch)

    return sorted(branches)


def delete_worktree(worktree_path: Path, force: bool = False) -> None:
    """Delete a worktree.

    Args:
        worktree_path: Path to the worktree.
        force: If True, force deletion even if dirty.

    Raises:
        ValueError: If worktree is dirty and force is False.
        core.errors.ProcError: If git operation fails.
    """
    if not force and is_worktree_dirty(worktree_path):
        raise ValueError("Worktree has uncommitted changes. Use force=True to delete.")

    main_repo = get_main_repo()

    cmd = ["git", "-C", str(main_repo), "worktree", "remove", str(worktree_path)]
    if force:
        cmd.append("--force")
    result = proc.run(cmd, timeout=30)
    if not result.ok:
        # Fallback: remove directory and prune
        import shutil

        shutil.rmtree(worktree_path, ignore_errors=True)
        proc.run(
            ["git", "-C", str(main_repo), "worktree", "prune"],
            timeout=30,
        )
