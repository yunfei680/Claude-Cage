#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""claude-archive：自动归档本机 Claude 的对话记录与记忆，换账号后可重新载入。

命令：
  save [--full]              增量归档（--full：重新检查全部文件并重新生成可读版）
  hook                       给 Claude Code hooks 调用：在后台归档，立即返回
  restore [选项]             把归档里的记忆和对话记录放回当前（或指定）账号
  config [选项]              选择归档目录，开启或关闭自动归档
  status                     查看归档状态
  install / uninstall        在 Cage 以外的电脑上写入 / 移除用户设置里的 hooks

在 Cage 里，hooks 由 /etc/claude-code/managed-settings.d 提供，对所有账号生效，
不改动用户自己的设置文件。默认归档到 Cage 的下载目录，它在主机上，重装虚拟机也不受影响。

只用 Python 标准库。归档只增不删：源文件被 Claude 清理或换了账号，归档里的副本仍保留。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path

VERSION = "2.0"
RENDERER = 2
PLACEHOLDER_TITLES = {"", "new session", "untitled", "新会话", "新对话"}
HOME = Path.home()
CONFIG_FILE = HOME / ".config" / "claude-archive" / "config.json"
STATE_DIR = HOME / ".local" / "state" / "claude-archive"
LOG_FILE = STATE_DIR / "archive.log"
INSTALLED = HOME / ".local" / "bin" / "claude-archive"
WORKBENCH = HOME / ".local" / "share" / "workbench"
SHARED = HOME / ".claude"
# Cage installs the hooks as managed settings and records its host transfer folder.
MANAGED_HOOKS = Path("/etc/claude-code/managed-settings.d/50-claude-archive.json")
DOWNLOADS_CONFIG = Path("/etc/workbench/desktop-downloads.json")
MOUNTS = Path("/proc/self/mounts")
ARCHIVE_NAME = "claude-archive"
HOOK_COMMAND = 'python3 "$HOME/.local/bin/claude-archive" hook'
HOOK_EVENTS = ("Stop", "SessionEnd")
GLOBAL_ITEMS = ("CLAUDE.md", "AGENTS.md", "rules", "agents", "commands", "agent-memory")
SMALL = 256 * 1024
EDGE = 4096
PACK = "记忆汇总.md"
INDEX = "MEMORY.md"


# ---------------------------------------------------------------- utilities

def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message, quiet=False):
    if not quiet:
        print(message)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1 << 20:
            os.replace(LOG_FILE, LOG_FILE.with_name("archive.log.1"))
        with LOG_FILE.open("a", encoding="utf-8") as stream:
            stream.write(f"{now_text()} {message}\n")
    except OSError:
        pass


def read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return None


def replace_file(temporary, path):
    """os.replace, or unlink + rename where the filesystem (sshfs to Windows) will not overwrite."""
    try:
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        os.rename(temporary, path)


def write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + ".partial")
    with open(temporary, "wb") as stream:
        stream.write(data)
    replace_file(temporary, path)


def write_if_changed(path, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    write_bytes(path, data)
    return True


def write_local_json(path, data, mode=0o600):
    """Atomic write on a local disk, keeping the file private."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + ".partial")
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def safe_name(text, limit=60):
    """A file name Windows accepts too."""
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(text))
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    return text[:limit].rstrip(" .") or "untitled"


def touch(path, info):
    try:
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    except OSError:
        pass


def same_edges(longer, shorter, length):
    """Whether both files agree on the first and last few KiB of their first `length` bytes."""
    size = min(EDGE, length)
    with open(longer, "rb") as first, open(shorter, "rb") as second:
        if first.read(size) != second.read(size):
            return False
        first.seek(length - size)
        second.seek(length - size)
        return first.read(size) == second.read(size)


def sync_file(source, target):
    """Bring target up to date with source and return the bytes written.

    Transcripts only grow, so an archived copy that is an earlier prefix gets
    the new tail appended. An archived copy that is longer and starts with the
    source is kept. Any other differing transcript is set aside before the copy.
    """
    info = source.stat()
    try:
        current = target.stat().st_size
    except FileNotFoundError:
        current = None
    if current is not None:
        if current == info.st_size:
            if info.st_size > SMALL or source.read_bytes() == target.read_bytes():
                return 0
        elif 0 < current < info.st_size and same_edges(source, target, current):
            with open(source, "rb") as reader, open(target, "ab") as writer:
                reader.seek(current)
                shutil.copyfileobj(reader, writer, 1 << 20)
            touch(target, info)
            return info.st_size - current
        elif current > info.st_size > 0 and same_edges(target, source, info.st_size):
            return 0
        if target.suffix == ".jsonl":
            os.rename(target, target.with_name(f"{target.name}.replaced-{int(time.time())}"))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name("." + target.name + ".partial")
    shutil.copyfile(source, temporary)
    replace_file(temporary, target)
    touch(target, info)
    return info.st_size


def fence(text):
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(4, longest + 1)


# ---------------------------------------------------------------- discovery

def settings():
    data = read_json(CONFIG_FILE)
    return data if isinstance(data, dict) else {}


def default_root():
    """Without a chosen folder: Cage's download folder on the host, else this machine's own disk."""
    data = read_json(DOWNLOADS_CONFIG)
    workspace = data.get("workspace") if isinstance(data, dict) else None
    if isinstance(workspace, str) and workspace.startswith("/") and Path(workspace).is_dir():
        return Path(workspace) / ARCHIVE_NAME
    return (WORKBENCH if WORKBENCH.is_dir() else HOME / ".local" / "share") / ARCHIVE_NAME


def archive_root(explicit=None):
    """The archive folder and whether the user chose it."""
    if explicit:
        return Path(explicit).expanduser(), True
    if os.environ.get("CLAUDE_ARCHIVE_DIR"):
        return Path(os.environ["CLAUDE_ARCHIVE_DIR"]).expanduser(), True
    chosen = settings().get("archive_dir")
    if isinstance(chosen, str) and chosen:
        return Path(chosen).expanduser(), True
    return default_root(), False


def ready_root(root, chosen):
    """Create a default folder on first use. A chosen folder that is missing may be
    an unmounted host share: writing into the empty mount point would hide the files."""
    if root.is_dir():
        return True
    if chosen or not root.parent.is_dir():
        return False
    try:
        root.mkdir()
    except FileExistsError:
        pass
    except OSError:
        return False
    return root.is_dir()


def host_path(path):
    """The path on the Windows host of a folder shared into the VM, for messages."""
    def unescape(field):
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), field)
    try:
        lines = MOUNTS.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    path, best = str(path), None
    for line in lines:
        fields = line.split()
        if len(fields) < 2:
            continue
        source, target = unescape(fields[0]), unescape(fields[1]).rstrip("/") or "/"
        drive = re.fullmatch(r":?([A-Za-z]):([\\/].*)?", source)
        if drive and (path == target or path.startswith(target + "/")) and (best is None or len(target) > len(best[0])):
            best = (target, drive)
    if best is None:
        return None
    target, drive = best
    parts = ((drive.group(2) or "") + "/" + path[len(target):]).replace("\\", "/").split("/")
    return drive.group(1).upper() + ":\\" + "\\".join(part for part in parts if part)


def shown(path):
    windows = host_path(path)
    return f"{path}（Windows：{windows}）" if windows else str(path)


def config_dirs():
    """Every Claude configuration folder on this machine, as (label, path)."""
    candidates = [("default", SHARED)]
    for root, prefix in ((WORKBENCH / "claude-accounts", ""),
                         (WORKBENCH / "claude-accounts-removed", "removed-"),
                         (HOME / ".local" / "share" / "cage" / "claude-accounts", "old-")):
        if root.is_dir():
            for base in sorted(root.iterdir()):
                candidates.append((prefix + base.name[:8], base / "config"))
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        candidates.append(("current", Path(os.environ["CLAUDE_CONFIG_DIR"])))
    found, seen = [], set()
    for label, path in candidates:
        try:
            real = path.resolve()
        except OSError:
            continue
        if real in seen or not real.is_dir():
            continue
        seen.add(real)
        found.append((label, path))
    return found


def find_sessions(configs):
    """(project key, session id) -> (transcript, account label, size); the longest copy wins."""
    sessions = {}
    for label, config in configs:
        projects = config / "projects"
        if not projects.is_dir():
            continue
        for folder in projects.iterdir():
            if folder.is_symlink() or not folder.is_dir():
                continue
            for transcript in folder.glob("*.jsonl"):
                try:
                    size = transcript.stat().st_size
                except OSError:
                    continue
                key = (folder.name, transcript.stem)
                if key not in sessions or size > sessions[key][2]:
                    sessions[key] = (transcript, label, size)
    return sessions


def find_memories(configs):
    """Project memory folders as (archive name, project key, real folder)."""
    found, seen, used = [], set(), set()
    for label, config in configs:
        for memory in sorted((config / "projects").glob("*/memory")):
            try:
                real = memory.resolve()
            except OSError:
                continue
            if real in seen or not real.is_dir():
                continue
            seen.add(real)
            key = memory.parent.name
            name = key if key not in used else f"{key}@{label}"
            used.add(name)
            found.append((name, key, real))
    return found


def find_globals(configs):
    """Shared instructions (CLAUDE.md, rules, ...) as (archive folder, item name, real path)."""
    found, seen = [], set()
    for label, config in configs:
        for item in GLOBAL_ITEMS:
            try:
                real = (config / item).resolve()
            except OSError:
                continue
            if real in seen or not real.exists():
                continue
            seen.add(real)
            found.append(("_global" if label == "default" else f"_global@{label}", item, real))
    return found


def desktop_titles():
    """Session titles the desktop app shows, by CLI session id."""
    titles = {}
    for record in (HOME / ".config" / "Claude" / "claude-code-sessions").glob("*/*/local_*.json"):
        data = read_json(record)
        if isinstance(data, dict) and data.get("cliSessionId") and data.get("title"):
            titles[data["cliSessionId"]] = data["title"]
    return titles


# ---------------------------------------------------------------- rendering

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def plain_text(content):
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text") or "")
        elif kind == "image":
            parts.append("[图片]")
        elif kind == "document":
            parts.append("[文档]")
    return "\n".join(parts)


def clean(text):
    return REMINDER.sub("", text or "").strip()


def local_time(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ""


def tool_summary(block):
    data = block.get("input") if isinstance(block.get("input"), dict) else {}
    detail = ""
    for field in ("description", "file_path", "notebook_path", "path", "query", "url", "pattern",
                  "command", "intro", "recap", "title", "prompt"):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            detail = value.strip().splitlines()[0]
            break
    if len(detail) > 120:
        detail = detail[:117] + "…"
    detail = detail.replace("`", "'")
    return f"- `{block.get('name') or 'tool'}`" + (f"：{detail}" if detail else "")


def render_session(path, key, sid, desktop_title=None):
    """Turn one transcript into readable Markdown: prompts and answers, tool calls folded."""
    custom = agent = summary = cwd = first = last = first_prompt = first_reply = None
    out, tools = [], []
    role = None
    prompts = 0

    def flush():
        if tools:
            out.append(f"<details><summary>调用工具 {len(tools)} 次</summary>\n\n" + "\n".join(tools) + "\n\n</details>\n")
            tools.clear()

    def claude_heading(stamp):
        nonlocal role
        if role != "assistant":
            flush()
            out.append(f"## 🤖 Claude · {local_time(stamp)}\n")
            role = "assistant"

    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            kind = record.get("type")
            if kind == "custom-title" and record.get("customTitle"):
                custom = record["customTitle"]
                continue
            if kind == "agent-name" and record.get("agentName"):
                agent = record["agentName"]
                continue
            if kind == "summary" and record.get("summary"):
                summary = summary or record["summary"]
                continue
            if kind not in ("user", "assistant") or record.get("isSidechain"):
                continue
            stamp = record.get("timestamp")
            if stamp:
                first = first or stamp
                last = stamp
            cwd = cwd or record.get("cwd")
            message = record.get("message") if isinstance(record.get("message"), dict) else {}
            content = message.get("content")
            if kind == "user":
                if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                    result = record.get("toolUseResult")
                    answers = result.get("answers") if isinstance(result, dict) else None
                    if isinstance(answers, dict) and answers:
                        flush()
                        out.append("> 🧑 选择：" + "；".join(f"{q} → {a}" for q, a in answers.items()) + "\n")
                    continue
                if record.get("isCompactSummary"):
                    flush()
                    out.append("<details><summary>（对话过长已自动压缩，以下是压缩摘要）</summary>\n\n"
                               + clean(plain_text(content)) + "\n\n</details>\n")
                    role = None
                    continue
                if record.get("isMeta") or record.get("isVisibleInTranscriptOnly"):
                    continue
                origin = record.get("origin")
                if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
                    continue
                text = clean(plain_text(content))
                if not text:
                    continue
                if text.startswith("[Request interrupted by user"):
                    flush()
                    out.append("> ⏹ （用户中断了这次回复）\n")
                    continue
                flush()
                prompts += 1
                if not first_prompt and re.sub(r"\[(图片|文档)\]", "", text).strip():
                    first_prompt = text
                out.append(f"## 🧑 用户 · {local_time(stamp)}\n\n{text}\n")
                role = "user"
            else:
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and clean(block.get("text")):
                        claude_heading(stamp)
                        flush()
                        out.append(clean(block["text"]) + "\n")
                        first_reply = first_reply or clean(block["text"])
                    elif block.get("type") in ("tool_use", "server_tool_use"):
                        claude_heading(stamp)
                        tools.append(tool_summary(block))
    flush()
    def first_line(text):
        for line in (text or "").splitlines():
            line = re.sub(r"[*_`#>|\[\]]", "", line).strip()
            if line:
                return line[:40]
        return None
    names = [desktop_title, custom, agent, summary, first_line(first_prompt), first_line(first_reply)]
    title = next((n for n in names if n and n.strip().lower() not in PLACEHOLDER_TITLES), f"会话 {sid[:8]}")
    head = [f"# {title}", "",
            f"- 项目目录：`{cwd or '未知'}`",
            f"- 时间：{local_time(first)} → {local_time(last)}",
            f"- 会话 ID：`{sid}`",
            f"- 原始记录：`transcripts/{key}/{sid}.jsonl`",
            "", "---", ""]
    return {"title": title, "cwd": cwd, "first": local_time(first), "last": local_time(last),
            "prompts": prompts, "markdown": "\n".join(head) + "\n".join(out)}


def project_label(projects, key, cwd):
    entry = projects.get(key)
    if entry and entry.get("label"):
        if cwd and not entry.get("cwd"):
            entry["cwd"] = cwd
        return entry["label"]
    taken = {value.get("label") for value in projects.values()}
    parts = [part for part in re.split(r"[\\/]", (cwd or "").rstrip("/\\")) if part]
    label = safe_name(parts[-1], 50) if parts else safe_name(key, 80)
    if label in taken and len(parts) > 1:
        label = safe_name(f"{parts[-1]} ({parts[-2]})", 60)
    base, number = label, 2
    while label in taken:
        label, number = f"{base} {number}", number + 1
    projects[key] = {"cwd": cwd, "label": label}
    return label


def write_pack(root, manifest):
    """记忆汇总.md: every memory note, the shared instructions and a list of conversations in one file."""
    projects = manifest.get("projects", {})
    memory_root = root / "memory"
    groups = sorted(p for p in memory_root.iterdir() if p.is_dir()) if memory_root.is_dir() else []
    body = []

    def files_of(folder):
        items = [f for f in folder.rglob("*") if f.is_file() and not f.name.startswith(".")]
        return sorted(items, key=lambda f: (f.name != INDEX, f.relative_to(folder).as_posix()))

    def add_file(path, heading):
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            mark = fence(text)
            body.extend([heading, "", mark + "markdown", text, mark, ""])

    shared = [g for g in groups if g.name.startswith("_global")]
    if shared:
        body += ["## 全局指令（CLAUDE.md 等）", ""]
        for group in shared:
            for item in files_of(group):
                add_file(item, f"### {group.name}/{item.relative_to(group).as_posix()}")
    body += ["## 项目记忆", ""]
    for group in (g for g in groups if not g.name.startswith("_global")):
        key = group.name.split("@")[0]
        cwd = (projects.get(key) or {}).get("cwd") or key
        body += [f"### 📁 {cwd}", "", f"记忆目录：`memory/{group.name}`", ""]
        for item in files_of(group):
            add_file(item, f"#### {item.relative_to(group).as_posix()}")
    body += ["## 对话目录", "", "| 最后活动 | 项目 | 标题 | 提问数 | 可读版 |", "|---|---|---|---|---|"]
    rows = sorted(manifest.get("sessions", {}).values(), key=lambda e: e.get("last") or "", reverse=True)
    for entry in rows:
        label = (projects.get(entry.get("key")) or {}).get("label") or entry.get("key")
        title = str(entry.get("title") or "").replace("|", "\\|")
        link = f"[打开](<{entry['md']}>)" if entry.get("md") else ""
        body.append(f"| {entry.get('last', '')} | {label} | {title} | {entry.get('prompts', 0)} | {link} |")
    text = "\n".join(body) + "\n"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if manifest.get("pack_hash") == digest and (root / PACK).is_file():
        return False
    head = ["# Claude 记忆汇总", "",
            f"> 生成时间：{now_text()}。由 claude-archive 自动生成，每次归档都会覆盖，请不要手工修改。",
            ">",
            "> 用法：换账号或换电脑后，把这个文件交给 Claude，并说「请完整阅读这个文件，恢复你对我和这些项目的记忆」。",
            "> 想把记忆文件放回原位（让 Claude 自动加载），看同目录的 README.md。", ""]
    write_bytes(root / PACK, ("\n".join(head) + "\n" + text).encode("utf-8"))
    manifest["pack_hash"] = digest
    return True


README = """# Claude 对话与记忆归档

这个文件夹由 `claude-archive` 自动维护。每当 Claude 回复完一轮（Stop）或会话关闭（SessionEnd），
它就在后台把本机**所有账号**的对话记录和记忆增量复制到这里。在 Cage 里这是内置功能，所有账号自动生效。

归档**只增不删**：Claude 本地的 30 天自动清理、换账号都不会影响这里的副本；
归档目录在主机上（默认是 Cage 的下载目录）时，重装 Cage 虚拟机也不受影响。

## 里面有什么

| 路径 | 内容 |
|---|---|
| `记忆汇总.md` | 所有记忆笔记 + 全局指令 + 对话目录，合成一个文件。换账号、换电脑都能直接交给 Claude 读 |
| `conversations/<项目>/` | 每个会话一份可读的 Markdown：你的提问和 Claude 的回答，工具调用折叠成列表 |
| `memory/<项目键>/` | 原始记忆文件（`MEMORY.md` 和各条笔记）；`memory/_global/` 是 CLAUDE.md 等全局指令 |
| `memory-removed/` | 已经从记忆里删掉的笔记，留作备查，恢复时不会放回 |
| `transcripts/<项目键>/` | 原始对话记录 `.jsonl`（恢复后可用 `claude --resume` 续聊） |
| `manifest.json` | 索引 |
| `claude-archive.py` | 归档 / 恢复工具本身 |

## 换账号后怎么重新载入

**在 Cage 里换了 Claude 账号**：Cage 本来就让各账号共用项目记忆，新账号打开同一个项目文件夹就能读到。
如果还想把旧对话搬进新账号（在终端里 `claude --resume` 续聊），在新账号的会话里让 Claude 运行，或自己运行：

    claude-archive restore --dry-run     # 先看看会做什么
    claude-archive restore               # 恢复到当前账号

也可以指定账号：`claude-archive restore --account <账号目录名前几位>`（`claude-archive status` 会列出账号）。
恢复只补缺失的文件，从不覆盖已有内容；内容不同的同名记忆笔记会另存为 `*-restored-<哈希>.md` 并写进索引。

**重装了 Cage 虚拟机**：新环境自带 `claude-archive`。如果归档不在默认的下载目录，先指回这里，再恢复：

    claude-archive config --dir "<本文件夹在虚拟机里的路径>"
    claude-archive restore

**不用 Cage 的电脑**（Linux 或 macOS，同样的项目路径）：

    python3 "<本文件夹>/claude-archive.py" install --dir "<本文件夹>"
    claude-archive restore

**任何地方（包括网页版 Claude、其他电脑）**：把 `记忆汇总.md` 上传给 Claude，
说「请完整阅读这个文件，恢复你对我和这些项目的记忆」。

## 常用命令

    claude-archive status            # 状态、账号列表、最近日志
    claude-archive save              # 立即归档一次（平时由 hooks 自动执行）
    claude-archive save --full       # 全部重新检查、重新生成可读版
    claude-archive restore --only memory        # 只恢复记忆
    claude-archive restore --only transcripts   # 只恢复对话记录
    claude-archive config --dir <目录>          # 改用别的归档目录（之后的归档写到那里）
    claude-archive config --off      # 停止自动归档（已归档的文件保留）；--on 重新开启

日志在虚拟机的 `~/.local/state/claude-archive/archive.log`。

## 注意

- 这里是对话**全文**，可能包含你在对话里贴过的密码、令牌等。请不要把这个文件夹公开分享。
- 不包含登录凭据（`.credentials.json`）。
- Claude 桌面 App「Chat」标签和网页版里的聊天保存在 Anthropic 服务器上，不在本机，所以不在这里；
  需要的话在 claude.ai 的「设置 → 隐私 → 导出数据」导出。
- 桌面 App 侧边栏里的会话列表不会被恢复（那是 App 的内部数据）；旧对话的文字都在 `conversations/` 里。
- 原始记录按项目路径存放：换电脑后项目路径变了，对话记录就对不上原项目，此时请用 `记忆汇总.md`。
"""


# ---------------------------------------------------------------- save

def save(quiet=False, full=False):
    root, chosen = archive_root()
    if not ready_root(root, chosen):
        log(f"归档目录不可用：{root}（所在的主机文件夹没有共享进虚拟机？本次跳过，下次会自动补齐）", quiet)
        return 2
    started = time.time()
    manifest = read_json(root / "manifest.json")
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        manifest, full = {"version": 1}, True
    projects = manifest.setdefault("projects", {})
    entries = manifest.setdefault("sessions", {})
    state = read_json(STATE_DIR / "state.json") or {}
    known = state.get("files", {}) if not full and state.get("root") == str(root) else {}
    signatures, stats, errors = {}, Counter(), []

    def copy(source, target):
        try:
            info = source.stat()
            signature = [info.st_size, info.st_mtime_ns]
            if known.get(str(source)) == signature:
                signatures[str(source)] = signature
                return
            written = sync_file(source, target)
            signatures[str(source)] = signature
            if written:
                stats["files"] += 1
                stats["bytes"] += written
        except OSError as error:
            errors.append(f"{source}: {error}")

    configs = config_dirs()
    titles = None
    for (key, sid), (transcript, account, size) in sorted(find_sessions(configs).items()):
        copy(transcript, root / "transcripts" / key / transcript.name)
        extra = transcript.with_suffix("")
        if extra.is_dir():
            for item in sorted(extra.rglob("*")):
                if item.is_file() and not item.is_symlink():
                    copy(item, root / "transcripts" / key / sid / item.relative_to(extra))
        entry = entries.get(sid) or {}
        previous = entry.get("md")
        if (not full and entry.get("size") == size and entry.get("renderer") == RENDERER
                and previous and (root / previous).is_file()):
            continue
        try:
            if titles is None:
                titles = desktop_titles()
            info = render_session(transcript, key, sid, titles.get(sid))
            label = project_label(projects, key, info["cwd"])
            day = info["first"][:10] or "未知日期"
            md = f"conversations/{safe_name(label, 80)}/{day} {safe_name(info['title'])} [{sid[:8]}].md"
            write_if_changed(root / md, info["markdown"])
            if previous and previous != md and (root / previous).is_file() and previous.startswith("conversations/"):
                (root / previous).unlink()
        except (OSError, ValueError) as error:
            errors.append(f"{transcript}: {error}")
            continue
        entries[sid] = {"key": key, "account": account, "cwd": info["cwd"], "title": info["title"],
                        "first": info["first"], "last": info["last"], "prompts": info["prompts"],
                        "size": size, "renderer": RENDERER, "md": md}
        stats["rendered"] += 1

    for name, key, real in find_memories(configs):
        target = root / "memory" / name
        present = set()
        for item in sorted(real.rglob("*")):
            if item.is_file():
                relative = item.relative_to(real)
                present.add(relative.as_posix())
                copy(item, target / relative)
        # Notes deleted from a live memory folder move aside, so a restore never brings them back.
        if INDEX in present and target.is_dir():
            for old in sorted(target.rglob("*")):
                relative = old.relative_to(target).as_posix()
                if old.is_file() and relative not in present and not old.name.startswith("."):
                    try:
                        aside = root / "memory-removed" / name / relative
                        aside.parent.mkdir(parents=True, exist_ok=True)
                        replace_file(old, aside)
                        stats["removed"] += 1
                    except OSError as error:
                        errors.append(f"{old}: {error}")

    for folder, item, real in find_globals(configs):
        if real.is_file():
            if real.stat().st_size:
                copy(real, root / "memory" / folder / item)
        else:
            for child in sorted(real.rglob("*")):
                if child.is_file():
                    copy(child, root / "memory" / folder / item / child.relative_to(real))

    try:
        stats["pack"] += write_pack(root, manifest)
        write_if_changed(root / "README.md", README)
        me = Path(__file__).resolve()
        if me != (root / "claude-archive.py").resolve():
            write_if_changed(root / "claude-archive.py", me.read_bytes())
        manifest["tool"] = VERSION
        if stats:
            manifest["updated"] = now_text()
        write_if_changed(root / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1) + "\n")
    except OSError as error:
        errors.append(f"{root}: {error}")
    write_local_json(STATE_DIR / "state.json", {"root": str(root), "files": signatures})

    summary = (f"归档完成（{time.time() - started:.1f} 秒）：复制/追加 {stats['files']} 个文件 "
               f"{stats['bytes'] / 1048576:.1f} MB，生成可读版 {stats['rendered']} 个，"
               f"共 {len(entries)} 个会话" + (f"，移走已删除的记忆 {stats['removed']} 条" if stats["removed"] else ""))
    if errors:
        summary += f"；{len(errors)} 个错误：" + "；".join(errors[:5])
    if stats or errors or not quiet:
        log(summary, quiet)
    return 1 if errors else 0


def cmd_save(args):
    try:
        import fcntl
    except ImportError:
        fcntl = None
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    pending = STATE_DIR / "pending"
    with open(STATE_DIR / "lock", "a") as lock:
        if fcntl is not None:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if args.quiet else 0))
            except BlockingIOError:
                # Another run is busy: ask it to go round once more.
                pending.touch()
                return 0
        code = 0
        for _ in range(3):
            pending.unlink(missing_ok=True)
            try:
                code = save(args.quiet, args.full)
            except Exception:
                log("归档出错：\n" + traceback.format_exc(), args.quiet)
                code = 1
            if not pending.exists():
                break
        return code


def cmd_hook(args):
    """Called by Claude Code: start the archive in its own session and return at once."""
    if settings().get("enabled") is False or not config_dirs():
        return 0
    try:
        subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "save", "--quiet"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         cwd=str(HOME), start_new_session=True, close_fds=True)
    except OSError as error:
        log(f"无法启动后台归档：{error}", quiet=True)
    return 0


# ---------------------------------------------------------------- restore

def target_config(args):
    if args.config_dir:
        return Path(args.config_dir).expanduser()
    if args.account:
        matches = [base / "config" for base in sorted((WORKBENCH / "claude-accounts").glob(args.account + "*"))]
        if len(matches) != 1:
            raise SystemExit(f"--account {args.account} 匹配到 {len(matches)} 个账号，请写得更具体（claude-archive status 可列出账号）")
        return matches[0]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return Path(os.environ["CLAUDE_CONFIG_DIR"])
    return SHARED


def cmd_restore(args):
    here = Path(__file__).resolve().parent
    root = archive_root(args.dir)[0] if args.dir else (here if (here / "manifest.json").is_file() else archive_root()[0])
    if not (root / "manifest.json").is_file():
        print(f"找不到归档：{root}")
        return 1
    config = target_config(args)
    # Under Cage every account shares ~/.claude for memory and instructions.
    shared = SHARED if WORKBENCH.is_dir() else config
    dry = args.dry_run
    done = Counter()
    notes = []
    print(f"从 {root}\n恢复到 {config}" + ("（演练，不写入）" if dry else ""))

    def put(source, target, what):
        if dry:
            print(f"  + {target}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        done[what] += 1

    def put_bytes(target, data, what):
        if dry:
            print(f"  ~ {target}")
        else:
            write_bytes(target, data)
        done[what] += 1

    if args.only in (None, "transcripts"):
        for transcript in sorted((root / "transcripts").glob("*/*.jsonl")):
            key, sid = transcript.parent.name, transcript.stem
            target = config / "projects" / key / transcript.name
            if target.exists():
                done["对话记录已存在（跳过）"] += 1
                continue
            put(transcript, target, "对话记录")
            extra = transcript.with_suffix("")
            if extra.is_dir():
                for item in sorted(extra.rglob("*")):
                    destination = config / "projects" / key / sid / item.relative_to(extra)
                    if item.is_file() and not destination.exists():
                        put(item, destination, "对话附件")

    if args.only in (None, "memory") and (root / "memory").is_dir():
        for group in sorted(p for p in (root / "memory").iterdir() if p.is_dir()):
            if group.name.startswith("_global"):
                if group.name != "_global":
                    continue
                for item in sorted(f for f in group.rglob("*") if f.is_file()):
                    target = shared / item.relative_to(group)
                    if not target.exists() or target.stat().st_size == 0:
                        put(item, target, "全局指令")
                    elif target.read_bytes() != item.read_bytes():
                        notes.append(f"{target} 与归档不同，未覆盖；归档版本：{item}")
            else:
                key = group.name.split("@")[0]
                own = config / "projects" / key / "memory"
                folder = own if own.exists() or own.is_symlink() else shared / "projects" / key / "memory"
                extra_lines = []
                for item in sorted(f for f in group.rglob("*") if f.is_file()):
                    relative = item.relative_to(group)
                    if relative.as_posix() == INDEX:
                        continue
                    target = folder / relative
                    data = item.read_bytes()
                    if not target.exists():
                        put(item, target, "记忆笔记")
                    elif target.read_bytes() == data:
                        done["记忆笔记已存在（跳过）"] += 1
                    else:
                        digest = hashlib.sha256(data).hexdigest()[:8]
                        alternative = target.with_name(f"{target.stem}-restored-{digest}{target.suffix}")
                        if not alternative.exists():
                            put(item, alternative, "记忆笔记（同名不同内容，另存）")
                            name = alternative.relative_to(folder).as_posix()
                            extra_lines.append(f"- [{name}]({name}) — 从归档恢复：与现有同名笔记内容不同，请核对后合并")
                source_index = group / INDEX
                lines = source_index.read_text(encoding="utf-8", errors="replace").splitlines() if source_index.is_file() else []
                lines += extra_lines
                target_index = folder / INDEX
                existing = target_index.read_text(encoding="utf-8", errors="replace").splitlines() if target_index.is_file() else []
                added = [line for line in lines if line.strip() and line not in set(existing)]
                if added:
                    merged = existing + added if existing else lines
                    put_bytes(target_index, ("\n".join(merged) + "\n").encode("utf-8"), "记忆索引")

    for what, count in done.items():
        print(f"  {what}：{count}")
    for note in notes:
        print("  注意：" + note)
    if not done:
        print("  没有需要恢复的内容。")
    return 0


# ---------------------------------------------------------------- install

def is_ours(group):
    return isinstance(group, dict) and any(
        isinstance(hook, dict) and "claude-archive" in str(hook.get("command", ""))
        for hook in group.get("hooks") or [])


def edit_settings(path, add):
    """Add or remove the archive hooks in one settings file, keeping everything else."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError(f"{path} 的格式不是预期的 JSON 对象，未修改")
    hooks = dict(data.get("hooks", {}))
    changed = False
    for event in HOOK_EVENTS:
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            continue
        ours = [group for group in groups if is_ours(group)]
        if add and not ours:
            groups = groups + [{"hooks": [{"type": "command", "command": HOOK_COMMAND, "async": True, "timeout": 30}]}]
            changed = True
        elif not add and ours:
            groups = [group for group in groups if not is_ours(group)]
            changed = True
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not changed:
        return False
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    backup = path.with_name(path.name + ".before-claude-archive")
    if text and not backup.exists():
        shutil.copyfile(path, backup)
    write_local_json(path, data)
    return True


def settings_files():
    """User settings files Claude Code reads in this session."""
    files = [SHARED / "settings.json"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        current = Path(os.environ["CLAUDE_CONFIG_DIR"]).resolve() / "settings.json"
        if current.parent.resolve() != SHARED.resolve():
            files.append(current)
    return files


def all_settings_files():
    """settings_files() and those of every Cage account."""
    files, seen = [], set()
    for path in settings_files() + [base / "config" / "settings.json" for base in sorted((WORKBENCH / "claude-accounts").glob("*"))]:
        real = path.resolve()
        if real not in seen and path.is_file():
            seen.add(real)
            files.append(path)
    return files


def has_user_hooks(path):
    data = read_json(path)
    hooks = data.get("hooks") if isinstance(data, dict) else None
    return isinstance(hooks, dict) and any(
        isinstance(hooks.get(event), list) and any(is_ours(group) for group in hooks[event]) for event in HOOK_EVENTS)


def update_settings(**changes):
    data = settings()
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    write_local_json(CONFIG_FILE, data)


def choose_dir(folder):
    root = Path(folder).expanduser().absolute()
    if not root.is_dir():
        if not root.parent.is_dir():
            print(f"无法创建归档目录：上级目录 {root.parent} 不存在（所在的主机文件夹没有共享进虚拟机？）")
            return None
        root.mkdir()
    update_settings(archive_dir=str(root))
    return root


def cmd_config(args):
    if args.dir:
        if choose_dir(args.dir) is None:
            return 1
        print("之后的归档写到这个目录：下次 Claude 回复完一轮时自动补齐全部内容，也可以运行 claude-archive save 立即开始。"
              "原目录里的文件保留。")
    elif args.default_dir:
        update_settings(archive_dir=None)
    if args.on or args.off:
        update_settings(enabled=None if args.on else False)
    root, chosen = archive_root()
    print(f"归档目录：{shown(root)}" + ("" if chosen else "（默认）"))
    print("自动归档：" + ("已关闭" if settings().get("enabled") is False else "开启"))
    return 0


def cmd_install(args):
    """Outside Cage: install the tool and add the hooks to the user's settings."""
    if MANAGED_HOOKS.is_file():
        print(f"Cage 已内置自动归档（hooks 来自 {MANAGED_HOOKS}，对所有账号生效），不需要安装。")
        return cmd_config(argparse.Namespace(dir=args.dir, default_dir=False, on=False, off=False)) if args.dir else 0
    if args.dir and choose_dir(args.dir) is None:
        return 1
    me = Path(__file__).resolve()
    INSTALLED.parent.mkdir(parents=True, exist_ok=True)
    if not INSTALLED.exists() or me != INSTALLED.resolve():
        shutil.copyfile(me, INSTALLED)
    os.chmod(INSTALLED, 0o755)
    print(f"已安装：{INSTALLED}\n归档目录：{shown(archive_root()[0])}")
    for path in settings_files():
        print(("已写入自动归档 hooks：" if edit_settings(path, True) else "hooks 已存在：") + str(path))
    if args.no_save:
        return 0
    print("正在进行首次完整归档……")
    return cmd_save(argparse.Namespace(quiet=False, full=True))


def cmd_uninstall(args):
    """Remove hooks that install wrote to user settings."""
    for path in all_settings_files():
        try:
            if edit_settings(path, False):
                print(f"已移除 hooks：{path}")
        except ValueError as error:
            print(error)
    if MANAGED_HOOKS.is_file():
        print("用户设置里的归档 hooks 已清理。Cage 内置的自动归档仍然开启；要停止请运行 claude-archive config --off。")
    else:
        print(f"自动归档已停止；归档文件和 {INSTALLED} 保留。")
    return 0


def cmd_status(args):
    root, chosen = archive_root()
    manifest = read_json(root / "manifest.json") or {}
    if root.is_dir():
        state = "可用"
    elif not chosen and root.parent.is_dir():
        state = "首次归档时创建"
    else:
        state = "不可用（所在的主机文件夹没有共享进虚拟机？）"
    print(f"归档目录：{shown(root)}{'' if chosen else '（默认）'}  {state}")
    print(f"已归档会话：{len(manifest.get('sessions', {}))} 个；最后更新：{manifest.get('updated', '从未')}")
    memory = root / "memory"
    if memory.is_dir():
        print(f"已归档记忆文件：{sum(1 for f in memory.rglob('*') if f.is_file())} 个")
    enabled = settings().get("enabled") is not False
    legacy = [path for path in all_settings_files() if has_user_hooks(path)]
    if MANAGED_HOOKS.is_file():
        print("自动归档：" + ("开启（Cage 内置，对所有账号生效）" if enabled else "已关闭（claude-archive config --on 重新开启）"))
        if legacy:
            print("用户设置里还有单独安装时写入的 hooks，可运行 claude-archive uninstall 移除：")
            for path in legacy:
                print(f"  {path}")
    else:
        for path in settings_files():
            print(f"hooks {'已启用' if path in legacy else '未启用'}：{path}")
        if not enabled:
            print("自动归档已关闭（claude-archive config --on 重新开启）")
    print("本机的 Claude 配置（账号）：")
    configs = config_dirs()
    sessions = find_sessions(configs)
    for label, config in configs:
        count = sum(1 for transcript, account, size in sessions.values() if account == label)
        print(f"  {label:<18} {config}  ({count} 个会话)")
    if LOG_FILE.is_file():
        print("最近日志：")
        for line in LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]:
            print("  " + line[:300])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="claude-archive", description="归档 Claude 的对话记录与记忆，换账号后重新载入")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("save", help="增量归档")
    p.add_argument("--full", action="store_true", help="重新检查全部文件并重新生成可读版")
    p.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("hook", help="供 Claude Code hooks 调用（后台归档）")
    p = sub.add_parser("restore", help="把归档的记忆和对话记录放回账号")
    p.add_argument("--only", choices=("memory", "transcripts"), help="只恢复一种")
    p.add_argument("--dry-run", action="store_true", help="只列出将要做的事")
    p.add_argument("--config-dir", help="目标 Claude 配置目录（默认：当前会话的账号，或 ~/.claude）")
    p.add_argument("--account", help="Cage 账号目录名的开头几位")
    p.add_argument("--dir", help="归档目录（默认：本脚本所在的归档，或已配置的目录）")
    p = sub.add_parser("config", help="选择归档目录，开启或关闭自动归档")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--dir", help="改用这个归档目录")
    where.add_argument("--default-dir", action="store_true", help="改回默认目录（Cage 的下载目录）")
    switch = p.add_mutually_exclusive_group()
    switch.add_argument("--on", action="store_true", help="开启自动归档")
    switch.add_argument("--off", action="store_true", help="关闭自动归档，已归档的文件保留")
    p = sub.add_parser("install", help="在 Cage 以外的电脑上启用自动归档")
    p.add_argument("--dir", help="归档目录")
    p.add_argument("--no-save", action="store_true", help="安装后不立即归档")
    sub.add_parser("uninstall", help="移除 install 写入用户设置的 hooks")
    sub.add_parser("status", help="查看状态")
    args = parser.parse_args(argv)
    command = args.command or "save"
    if command == "save" and not hasattr(args, "full"):
        args = argparse.Namespace(full=False, quiet=False)
    return {"save": cmd_save, "hook": cmd_hook, "restore": cmd_restore, "config": cmd_config,
            "install": cmd_install, "uninstall": cmd_uninstall, "status": cmd_status}[command](args)


if __name__ == "__main__":
    sys.exit(main())
