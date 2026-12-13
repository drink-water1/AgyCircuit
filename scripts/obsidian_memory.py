"""Read and publish opt-in workflow notes in an Obsidian vault."""

from __future__ import annotations

import ctypes
import hashlib
import heapq
import os
from pathlib import Path
import re
import stat
import tempfile


MEMORY_FOLDER = "AGY 编排"
MAX_LIST = 40
MAX_SELECTED = 4
MAX_BODY = 2400
MAX_EXPORT = 60_000
PROJECT_FOLDER = re.compile(r"[\w -]{1,40}--[0-9a-f]{12}")
CARD_ID = re.compile(r"[a-z0-9_-]{1,32}__[a-z0-9_-]{1,32}__[0-9a-f]{24}")


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def project_info(workdir: str) -> dict[str, str]:
    workspace = Path(os.path.normcase(os.path.normpath(workdir)))
    digest = hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:12]
    name = Path(os.path.normpath(workdir)).name or str(workspace)
    slug = "".join(ch if ch.isalnum() or ch in "-_ " else "-" for ch in workspace.name)[:40].strip(" -") or "项目"
    return {"name": name, "key": f"{slug}--{digest}"}


def _notes_directory(vault: str, *, create: bool = False, project: str | None = None) -> Path:
    if not isinstance(vault, str) or not vault.strip():
        raise ValueError("请选择 Obsidian 仓库的本地绝对路径。")
    root = Path(vault.strip())
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("请选择 Obsidian 仓库的本地绝对路径。")
    if os.name == "nt" and (
        root.anchor.startswith("\\\\") or ctypes.windll.kernel32.GetDriveTypeW(root.anchor) == 4
    ):
        raise ValueError("请选择本机磁盘上的 Obsidian 仓库。")

    current = Path(root.anchor)
    for part in root.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            raise ValueError("Obsidian 仓库目录不存在。") from None
        if not stat.S_ISDIR(info.st_mode) or _linked(info):
            raise ValueError("Obsidian 仓库路径必须由普通目录组成。")

    if project is not None and PROJECT_FOLDER.fullmatch(project) is None:
        raise ValueError("项目记忆目录标识无效。")
    folders = (MEMORY_FOLDER, project) if project else (MEMORY_FOLDER,)
    folder = root
    for name in folders:
        folder /= name
        if create:
            folder.mkdir(exist_ok=True)
        try:
            info = folder.lstat()
        except FileNotFoundError:
            return root.joinpath(*folders)
        if not stat.S_ISDIR(info.st_mode) or _linked(info):
            raise ValueError(f"仓库中的「{name}」必须是普通目录。")
    return folder


def _read_card(folder: Path, card_id: str, chars: int) -> dict[str, str]:
    if not isinstance(card_id, str) or CARD_ID.fullmatch(card_id) is None:
        raise ValueError("记忆条目标识无效。")
    path = folder / (card_id + ".md")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _linked(info):
        raise ValueError("记忆文件必须为普通 Markdown 文件。")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("读取时记忆文件发生变化，请重新选择。")
        text = stream.read((chars + 200) * 4).decode("utf-8-sig", errors="replace").replace("\r\n", "\n")
    heading, separator, content = text.partition("\n\n")
    if not separator or not heading.startswith("# ") or "\n" in heading:
        return {"id": card_id, "title": card_id, "body": text[:chars]}
    return {"id": card_id, "title": heading[2:].strip()[:140], "body": content[:chars]}


def card_revision(card: dict[str, str]) -> str:
    snapshot = "\0".join(card[key] for key in ("id", "title", "body"))
    return hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


def list_cards(vault: str, *, project: str | None = None, query: str = "") -> list[dict[str, str]]:
    """Read bounded snapshots of recent notes or matches from one memory folder."""
    if not isinstance(query, str) or len(query) > 160:
        raise ValueError("搜索内容最多 160 个字符。")
    needle = query.strip().casefold()
    folder = _notes_directory(vault, project=project)
    try:
        entries = os.scandir(folder)
    except FileNotFoundError:
        return []
    with entries:
        def candidates():
            for entry in entries:
                if not entry.name.endswith(".md") or CARD_ID.fullmatch(entry.name[:-3]) is None:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode) and not _linked(info):
                    yield (info.st_mtime_ns, entry.name[:-3])
        latest = sorted(candidates(), reverse=True) if needle else heapq.nlargest(MAX_LIST, candidates())

    cards = []
    for _, card_id in latest:
        try:
            card = _read_card(folder, card_id, MAX_BODY)
            if needle and needle not in (card["title"] + "\n" + card["body"]).casefold():
                continue
            cards.append({**card, "revision": card_revision(card)})
            if len(cards) == MAX_LIST:
                break
        except FileNotFoundError:
            continue
    return cards


def get_cards(vault: str, ids: list[str], *, project: str | None = None) -> list[dict[str, str]]:
    """Read selected notes in the current project or the shared memory folder."""
    if not isinstance(ids, list) or len(ids) > MAX_SELECTED:
        raise ValueError(f"每次最多引入 {MAX_SELECTED} 条记忆。")
    shared = _notes_directory(vault)
    folders = [_notes_directory(vault, project=project), shared] if project else [shared]
    result = []
    seen: set[str] = set()
    for card_id in ids:
        if not isinstance(card_id, str) or CARD_ID.fullmatch(card_id) is None:
            raise ValueError("记忆条目标识无效。")
        if card_id not in seen:
            for folder in folders:
                try:
                    result.append(_read_card(folder, card_id, MAX_BODY))
                    break
                except FileNotFoundError:
                    continue
            else:
                raise ValueError("选中的记忆文件已不存在，请刷新并重新选择。")
            seen.add(card_id)
    return result


def save_card(
    vault: str, *, circuit_id: str, node_id: str, title: str, body: str, project: str | None = None
) -> dict[str, str]:
    """Publish a new Markdown note without replacing existing notes."""
    if not isinstance(body, str) or not body.strip() or len(body) > MAX_EXPORT:
        raise ValueError(f"记忆正文须为非空文本且不超过 {MAX_EXPORT} 字符。")
    folder = _notes_directory(vault, create=True, project=project)
    heading = " ".join(title.split())[:140] or "流程交付"
    content = f"# {heading}\n\n{body.rstrip()}\n"
    source = "\0".join((circuit_id, node_id, content))
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]

    def slug(value: str) -> str:
        return re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-")[:32] or "node"

    card_id = f"{slug(circuit_id)}__{slug(node_id)}__{digest}"
    destination = folder / (card_id + ".md")
    result = {"id": card_id, "title": heading, "path": str(destination)}
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".agy-", delete=False) as temp:
            temp_path = Path(temp.name)
            temp.write(content.encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())

        _notes_directory(vault, project=project)
        if os.name == "nt":
            # Windows rename fails when destination already exists.
            temp_path.rename(destination)
        else:
            # Linking publishes complete content and never overwrites a file.
            os.link(temp_path, destination, follow_symlinks=False)
    except FileExistsError:
        # The same export may have been retried or published in another process.
        _read_card(folder, card_id, 0)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return result

