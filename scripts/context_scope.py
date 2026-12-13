"""Read-only Git metadata and owner-gated project consent.

Never execute repository commands, hooks, filters, aliases or Git scripts.
Only a verified Git worktree and its reciprocal main repository share consent.
No vault reads here. All data is private to the coordinator's local profile.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

import project_bridge as bridge

_HASH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_BRANCH = re.compile(r"[\w][\w./+-]{0,180}", re.UNICODE)
_BRANCH_ROOT = "refs/heads/"


def _text(path, size=2048):
    try:
        with bridge._directory(path.parent) as folder:
            return bridge._read(folder, path.name, size)
    except FileNotFoundError:
        return None


def _ref(head):
    if not _BRANCH.fullmatch(head) or ".." in head or "//" in head or head.endswith(("/", ".")):
        raise ValueError("无法确认 Git 分支，暂不使用项目资料。")
    if any(part.startswith(".") or part.endswith((".", ".lock")) or Path(part).is_reserved() for part in head.split("/")):
        raise ValueError("Git 分支名称无效。")
    return head


def _pin(value):
    line = (value or "").strip()
    if not _HASH.fullmatch(line):
        raise ValueError("Git 提交标识无效。")
    return line


def _revision(common, ref):
    # A missing ref may indicate a new branch. Never use unrelated packed refs.
    loose = _text(common / ref)
    if loose is not None:
        return _pin(loose)
    packed = _text(common / "packed-refs", 4 * 1024 * 1024)
    for line in (packed or "").splitlines():
        if line.endswith(" " + ref):
            return _pin(line.split(" ", 1)[0])
    return ""


def _roots(workdir):
    work = bridge._absolute(workdir)
    with bridge._directory(work):
        pass
    for root in (work, *work.parents):
        if root == Path.home() or root.parent == root:
            break
        marker = root / ".git"
        try:
            meta = marker.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Git 元数据不可使用链接。")
        if stat.S_ISDIR(meta.st_mode):
            return work, root, marker, marker
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
            raise ValueError("无法确认此 Git 工作区。")
        content = (_text(marker) or "").strip()
        if not content.startswith("gitdir: "):
            raise ValueError("Git 工作树标识无效。")
        target = Path(content[8:])
        if not target.is_absolute():
            target = Path(os.path.abspath(root / target))
        target = bridge._absolute(str(target))
        if target.parent.name != "worktrees" or target.parent.parent.name != ".git":
            raise ValueError("此 Git 工作树类型尚未验证，未读取项目资料。")
        common = target.parent.parent
        if (_text(target / "commondir") or "").strip().replace("\\", "/") != "../..":
            raise ValueError("Git 公共目录格式无效。")
        back = (_text(target / "gitdir") or "").strip()
        if not back or bridge._absolute(back) != marker:
            raise ValueError("Git 工作树指向不一致。")
        return work, root, target, common
    return work, work, None, None


def identify(workdir):
    work, tree, private, common = _roots(workdir)
    project = common.parent if common else tree
    key = bridge._sha(bridge._identity(project))[:20]
    tree_id = bridge._sha(bridge._identity(tree))[:20]
    if not common:
        return {"workdir": str(work), "root": str(project), "project_name": project.name,
                "project_key": key, "tree": tree_id, "branch": "无 Git", "ref": "local",
                "scope": "当前目录", "head": "local", "verified_main": False, "git": False}
    head = (_text(private / "HEAD") or "").strip()
    if head.startswith("ref: " + _BRANCH_ROOT):
        branch = _ref(head[5 + len(_BRANCH_ROOT):])
        full_ref = _BRANCH_ROOT + branch
        commit = _revision(common, full_ref)
        if not commit:
            commit = "unborn"
        primary = (_text(common / "refs/remotes/origin/HEAD") or "").strip()
        verified_main = (primary == "ref: refs/remotes/origin/" + branch
                         and _revision(common, "refs/remotes/origin/" + branch) == commit)
    else:
        commit = _pin(head)
        branch, full_ref, verified_main = "游离 " + commit[:10], "detached:" + commit, False
    return {"workdir": str(work), "root": str(project), "project_name": project.name,
            "project_key": key, "tree": tree_id, "branch": branch,
            "ref": bridge._sha(full_ref)[:20], "head": commit, "verified_main": verified_main, "git": True,
            "scope": ("已核对主线" if verified_main else "当前分支与工作树") + " · " + commit[:10]}


def _choice_dir():
    return bridge._config() / "project-options"


def _choice(identity):
    return _choice_dir() / (identity["project_key"] + ".json")


def _flag(identity, raw):
    value = json.loads(raw) if raw is not None else {}
    if not isinstance(value, dict) or (raw is not None and (
        value.get("schema") != 1 or value.get("project_key") != identity["project_key"]
        or not isinstance(value.get("enabled"), bool) or not re.fullmatch(r"[0-9a-f]{32}", str(value.get("nonce", "")))
    )):
        raise ValueError("本机项目设置无效，未启用共享。")
    return {**identity, "enabled": value.get("enabled") is True,
            "setting_revision": bridge._sha("scope-1:" + identity["project_key"] + ":" + (raw or ""))}


def preference(workdir):
    identity = identify(workdir)
    return _flag(identity, _text(_choice(identity), 2048))


def public(identity):
    return {k: identity[k] for k in ("workdir", "project_name", "project_key", "enabled", "setting_revision",
                                     "branch", "scope", "root", "tree", "ref", "head", "git", "verified_main")}


def _native_approval(identity, enabled):
    # App-only visibility is useful but is not a trust boundary. No MCP flag, token,
    # recycled UI response or repository file can replace this local owner action.
    intro = ("开启后，受管会话将按项目读取和更新专用 Markdown 资料，并将相关内容提供给参与任务的 CLI。"
             if enabled else "关闭后停止读取和写入项目资料，不删除已有笔记。")
    action = "开启" if enabled else "关闭"
    scope = "本仓库所有工作树共用此开关。" if identity["git"] else "此设置只对本项目目录生效。"
    message = f"确认{action} Obsidian 项目共享？\n\n{identity['root']}\n\n{intro}\n{scope}"
    if os.name != "nt":
        # Never accept consent from MCP, environment, or a project file.
        # On a headless coordinator the preference must remain unchanged.
        try:
            import tkinter as tk
            from tkinter import messagebox
        except ImportError:
            raise ValueError("本机未安装 Tk 图形组件，无法弹出项目授权窗口。") from None
        try:
            root = tk.Tk()
            try:
                root.withdraw()
                return bool(messagebox.askyesno("AgyCircuit · 项目共享", message, default="no", parent=root))
            finally:
                root.destroy()
        except tk.TclError:
            raise ValueError("当前没有可用的本地图形确认窗口，项目设置未变。") from None
    import ctypes
    from ctypes import wintypes
    dialog = ctypes.WinDLL("user32", use_last_error=True).MessageBoxW
    dialog.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    dialog.restype = ctypes.c_int
    return dialog(None, message, "AgyCircuit · 项目共享", 0x00010000 | 0x100 | 0x20 | 0x4) == 6


def change(workdir, enabled, expected):
    if not isinstance(enabled, bool) or not isinstance(expected, str):
        raise ValueError("请确认项目设置。")
    info = preference(workdir)
    if expected != info["setting_revision"]:
        raise ValueError("项目设置已变化，请刷新。")
    if info["enabled"] == enabled:
        return public(info)
    if not _native_approval(info, enabled):
        raise ValueError("已取消，项目设置未变。")
    check = identify(workdir)
    if check["project_key"] != info["project_key"] or check["tree"] != info["tree"]:
        raise ValueError("项目目录发生变化，请重新确认。")
    with bridge._directory(_choice_dir(), True) as fd, bridge._locked(fd):
        name = _choice(info).name
        raw = bridge._read(fd, name, 2048)
        if expected != _flag(info, raw)["setting_revision"]:
            raise ValueError("项目设置已变化，请刷新。")
        fresh = json.dumps({"schema": 1, "project_key": info["project_key"], "enabled": enabled,
                            "nonce": uuid4().hex}, sort_keys=True) + "\n"
        bridge._write(fd, name, fresh, raw, 2048)
    return public(_flag(check, fresh))


@contextmanager
def authorized(workdir, ticket=None):
    info = preference(workdir)
    if not info["enabled"]:
        yield info
        return
    # Serialize with local opt-out, then re-read the flag. A ticket from an older
    # opt-in is also invalid after off/on even when the project path is unchanged.
    with bridge._directory(_choice_dir()) as fd, bridge._locked(fd):
        # A checkout, worktree switch or off/on cycle can finish while we
        # wait on this lock. Never combine a new grant with an old identity.
        latest = preference(workdir)
        if latest["enabled"] and stamp(latest) != stamp(info):
            raise ValueError("等候期间项目、分支或授权已变化，请重试。")
        if latest["enabled"] and ticket is not None and ticket.get("scope") != stamp(latest):
            raise ValueError("项目、分支、提交或授权已变化，本轮未写回。")
        yield latest


def stamp(identity):
    return bridge._revision([identity[k] for k in ("project_key", "tree", "ref", "head", "setting_revision")])
