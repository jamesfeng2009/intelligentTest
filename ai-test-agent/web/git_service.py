"""仓库托管与 worktree 隔离执行（对齐任务 ①②）。

设计要点：
- 远程 URL：`git clone --bare` 到 data/repos/repo_<id>.git（裸仓镜像），任务前 `git fetch --prune`。
- 本地路径：直接复用本机已 checkout 的仓库（不拷贝），用于白盒分析。
- 每个白盒任务：`git worktree add --detach <runtime>/task_<id> <target>`，
  在隔离目录里做 git diff / AST / 生成并执行单测，跑完 `git worktree remove --force`。
  这样既不污染开发者工作区，又避免多任务并发在同一目录互相踩踏；
  同时修掉 git_diff.py 原先"假设工作区 HEAD==target_commit"的隐患。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
MIRROR_DIR = PROJECT / "data" / "repos"
RUNTIME_DIR = PROJECT / "data" / "runtime"

_REMOTE_PREFIXES = ("http://", "https://", "ssh://", "git://", "git@")


class GitRepoError(Exception):
    """仓库克隆 / 校验 / worktree 操作失败。"""


def is_remote_url(s: str) -> bool:
    s = (s or "").strip()
    return s.startswith(_REMOTE_PREFIXES)


def _run(args: list[str], cwd: str | None = None, timeout: int = 600) -> str:
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:  # git 未安装
        raise GitRepoError(f"未找到 git 命令：{e}") from e
    except subprocess.TimeoutExpired:
        raise GitRepoError(f"命令超时({timeout}s): {' '.join(args[:3])}") from None
    if proc.returncode != 0:
        raise GitRepoError(f"git 命令失败: {' '.join(args[:4])}\n{proc.stderr.strip()[-400:]}")
    return proc.stdout.strip()


def _is_git_repo(path: str) -> bool:
    try:
        _run(["git", "-C", path, "rev-parse", "--is-inside-work-tree"], timeout=15)
        return True
    except GitRepoError:
        return False


def ensure_repo_on_disk(repo_row) -> tuple[str, bool]:
    """确保仓库在本地可用。返回 (git 操作根目录, 是否裸仓)。

    优先级：repo_row.local_path > repo_row.url（远程则 clone/fetch 镜像，本地路径则校验）。
    """
    local = (getattr(repo_row, "local_path", "") or "").strip()
    if local:
        if not Path(local).is_dir():
            raise GitRepoError(f"本地路径不存在: {local}")
        if not _is_git_repo(local):
            raise GitRepoError(f"本地路径不是 git 仓库: {local}")
        return local, False

    url = (getattr(repo_row, "url", "") or "").strip()
    if not url:
        raise GitRepoError("仓库未配置 URL 或本地路径")

    if is_remote_url(url):
        MIRROR_DIR.mkdir(parents=True, exist_ok=True)
        mirror = MIRROR_DIR / f"repo_{repo_row.id}.git"
        if not (mirror / "HEAD").exists():
            _run(["git", "clone", "--bare", url, str(mirror)], timeout=900)
        else:
            _run(["git", "--git-dir", str(mirror), "fetch", "origin", "--prune"], timeout=600)
        return str(mirror), True

    # 当成本地路径
    if not Path(url).is_dir():
        raise GitRepoError(f"仓库地址既不是远程 URL，也不存在为本地目录: {url}")
    if not _is_git_repo(url):
        raise GitRepoError(f"本地路径不是 git 仓库: {url}")
    return url, False


def _prefix(root: str, bare: bool) -> list[str]:
    return ["git", "--git-dir", root] if bare else ["git", "-C", root]


def _resolve_rev(root: str, bare: bool, ref: str) -> str:
    """解析分支名/tag/SHA 到 commit；分支名取不到时回退 origin/<ref>。"""
    for candidate in (ref, f"origin/{ref}"):
        try:
            return _run([*_prefix(root, bare), "rev-parse", "--verify", "--end-of-options", candidate]).splitlines()[0]
        except GitRepoError:
            continue
    raise GitRepoError(f"无法解析 commit/分支: {ref}")


def prepare_worktree(repo_row, task_id: int, target_commit: str) -> str:
    """为任务创建隔离 worktree，返回 worktree 路径（已 detach 到 target_commit）。"""
    root, bare = ensure_repo_on_disk(repo_row)
    rev = _resolve_rev(root, bare, target_commit)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    wt = RUNTIME_DIR / f"task_{task_id}"
    if wt.exists():
        try:
            _run([*_prefix(root, bare), "worktree", "remove", "--force", str(wt)], timeout=60)
        except GitRepoError:
            shutil.rmtree(wt, ignore_errors=True)
    _run([*_prefix(root, bare), "worktree", "add", "--detach", str(wt), rev], timeout=300)
    return str(wt)


def cleanup_worktree(repo_row, worktree_path: str) -> None:
    """任务结束后移除 worktree；失败兜底直接删目录。"""
    if not worktree_path:
        return
    try:
        root, bare = ensure_repo_on_disk(repo_row)
        _run([*_prefix(root, bare), "worktree", "remove", "--force", str(worktree_path)], timeout=60)
    except Exception:  # noqa: BLE001
        shutil.rmtree(worktree_path, ignore_errors=True)
