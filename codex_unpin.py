"""Inspect or change Codex local chat pins via the bundled app-server. Python 3.10+."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import unicodedata
from uuid import UUID

# Public constant from openai/codex, codex-rs/state/src/lib.rs. Do not trust names alone.
PINNED_SECTION_ID = "01984de2-8f74-7c91-a3b2-5c5e937cf318"


class UnpinError(Exception):
    """Expected, user-facing failure. Avoid including chat text or raw RPC responses."""


def executable(override):
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise UnpinError("--codex 需要可信的可执行文件绝对路径。")
    elif os.name == "nt":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        query = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation"
        )
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", query],
            capture_output=True, timeout=15, encoding="utf-8", errors="replace",
        )
        roots = result.stdout.strip().splitlines()
        if result.returncode or len(roots) != 1 or not Path(roots[0]).is_absolute():
            raise UnpinError("找不到唯一的 Codex 安装目录。请用 --codex 指定完整路径。")
        path = Path(roots[0]) / "app/resources/codex.exe"
    else:
        raise UnpinError("自动定位仅支持 Windows，请用 --codex 指定完整路径。")
    if not path.is_file() or (os.name == "nt" and path.suffix.lower() != ".exe"):
        raise UnpinError("找不到 Codex 可执行文件，请检查 --codex 路径。")
    return path


class AppServer:
    """One sequential request at a time, over a private stdio connection."""

    def __init__(self, path):
        self.process = subprocess.Popen(
            [str(path), "app-server", "--stdio"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.messages = queue.Queue()
        self.sequence = 0
        self.reader = threading.Thread(target=self._read_lines, daemon=True)
        self.reader.start()

    def _read_lines(self):
        try:
            for line in self.process.stdout:
                self.messages.put(json.loads(line))
        except (ValueError, OSError):
            pass
        finally:
            self.messages.put(None)

    def _send(self, data):
        self.process.stdin.write(json.dumps(data).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def __enter__(self):
        try:
            self("initialize", {
                "clientInfo": {"name": "codex_unpin", "title": "Codex Unpin", "version": "1.0.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        except BaseException:
            self.close()
            raise
        return self

    def __call__(self, method, params):
        self.sequence += 1
        self._send({"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params})
        deadline = time.monotonic() + 20
        while True:
            try:
                message = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise UnpinError(f"{method} 超时，请重新查询状态，切勿直接重试写入。") from None
            if not isinstance(message, dict):
                raise UnpinError("本地服务退出或响应无法解析，请检查 Codex 版本。")
            if "method" in message or message.get("id") != self.sequence:
                continue  # Ignore notifications. Never approve server-initiated requests.
            if "error" in message:
                code = message["error"].get("code")
                raise UnpinError(f"{method} 失败（{code}），请检查版本、登录状态和目标 ID。")
            if not isinstance(message.get("result"), dict):
                raise UnpinError(f"{method} 响应不兼容。")
            return message["result"]

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=1)
        self.process.stdout.close()

    def __exit__(self, *_):
        self.close()


def pages(rpc, method, params):
    """Consume pages without following the same cursor twice."""
    seen = set()
    request = {**params, "limit": 100}
    while True:
        result = rpc(method, request)
        if not isinstance(result.get("data"), list):
            raise UnpinError(f"{method} 未返回列表。")
        yield from result["data"]
        cursor = result.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise UnpinError(f"{method} 分页异常，无法确认完整列表。")
        seen.add(cursor)
        request = {**request, "cursor": cursor}


def pinned_id(rpc):
    sections = [s for s in pages(rpc, "threadSection/list", {}) if s["name"] == "Pinned"]
    if len(sections) != 1 or sections[0].get("id") != PINNED_SECTION_ID:
        raise UnpinError("无法唯一识别内置 Pinned 分区，请检查是否有同名分区或版本差异。")
    return sections[0]["id"]


def chats(rpc, **filters):
    params = {
        "currentAccountOnly": True, "archived": False, "useStateDbOnly": True,
        "modelProviders": [], **filters,
    }
    return list(pages(rpc, "thread/list", params))


def section(thread):
    if "section" not in thread:
        raise UnpinError("当前版本未返回 section 字段，无法安全判断置顶状态。")
    value = thread["section"]
    if value is None:
        return None
    if not isinstance(value, dict) or not value.get("id"):
        raise UnpinError("无法识别对话分区。")
    return value["id"]


def check(rpc, tid, expected):
    # Use both the current-account index and the metadata read, never just a title.
    matches = chats(rpc, includedThreadIds=[tid])
    if len(matches) != 1 or matches[0]["id"] != tid:
        raise UnpinError(f"{tid} 不在当前账户的可用本地对话中。")
    thread = rpc("thread/read", {"threadId": tid, "includeTurns": False})["thread"]
    if thread["id"] != tid or section(thread) != expected or section(matches[0]) != expected:
        raise UnpinError(f"{tid} 分区与预期不符，可能已被移动。请重新查询。")
    return thread


def label(thread, titles):
    if not titles:
        return thread["id"]
    # A generated title may only exist as a preview. Do not render control codes.
    raw = thread.get("name") or thread.get("preview") or "（无标题）"
    clean = "".join(c if not unicodedata.category(c).startswith("C") else " " for c in raw)
    clean = " ".join(clean.split())
    created = thread.get("createdAt")
    stamp = ""
    if isinstance(created, (float, int)) and 0 < created < 253402300799:
        stamp = datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M  ")
    return thread["id"] + "  " + stamp + (clean if len(clean) <= 60 else clean[:42] + "…" + clean[-14:])


def valid_id(value):
    try:
        return str(UUID(value)) == value
    except (ValueError, AttributeError, TypeError):
        return False


def run(rpc, action, ids, *, apply=False, titles=False):
    if action == "list":
        if ids or apply:
            raise UnpinError("list 仅供查询，不接受 ID 或 --apply。")
        pins = chats(rpc, sectionId=pinned_id(rpc), sortKey="section_position")
        print(f"当前账户置顶的本地对话共 {len(pins)} 条，不含项目。")
        for thread in pins:
            print(label(thread, titles))
        return

    if action not in ("unpin", "pin") or not ids or len(set(ids)) != len(ids):
        raise UnpinError("请选择 pin 或 unpin，并提供不重复的完整对话 ID。")
    if not all(valid_id(tid) for tid in ids):
        raise UnpinError("请复制完整对话 ID（小写 UUID），不要使用标题、前缀或序号。")

    pin = pinned_id(rpc)
    source, destination = (pin, None) if action == "unpin" else (None, pin)
    verb = "取消置顶" if action == "unpin" else "重新置顶"
    # Preflight the whole batch. The API does not offer atomic multi-chat moves.
    targets = [check(rpc, tid, source) for tid in ids]
    for thread in targets:
        print(f"拟{verb}  {label(thread, titles)}")
    if not apply:
        print("仅预览，未修改。确认目标无误后，在脚本名与操作名之间加 --apply。")
        return

    done = 0
    for tid in ids:
        try:
            check(rpc, tid, source)
            rpc("thread/section/move", {"threadId": tid, "sectionId": destination})
            check(rpc, tid, destination)
            in_pins = any(t["id"] == tid for t in chats(rpc, sectionId=pin))
            if in_pins != (destination == pin):
                raise UnpinError("置顶列表与对话状态不一致。")
        except Exception:
            print(f"已核验 {done}/{len(ids)} 条。当前项 {tid} 未确认，后续已停止。"
                  "请先运行 list 查询，不要直接重跑整批。", file=sys.stderr)
            raise
        done += 1
        print(f"已{verb}并核验  {tid}")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        description="管理 Codex 本地对话的置顶状态。默认只查看。", allow_abbrev=False,
    )
    parser.add_argument("action", nargs="?", choices=["list", "unpin", "pin"], default="list")
    parser.add_argument("ids", nargs="*", metavar="ID", help="一个或多个完整的对话 ID")
    parser.add_argument("--titles", action="store_true", help="在本机显示创建时间、标题或消息摘要，请勿公开输出")
    parser.add_argument("--apply", action="store_true", help="实际执行 pin 或 unpin，否则仅预览")
    parser.add_argument("--codex", help="可信的 Codex 可执行文件绝对路径")
    args = parser.parse_args()
    try:
        with AppServer(executable(args.codex)) as rpc:
            run(rpc, args.action, args.ids, apply=args.apply, titles=args.titles)
    except UnpinError as exc:
        print(f"未完成。{exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, AttributeError) as exc:
        print(f"未完成（{type(exc).__name__}）。请检查路径、版本并重新查询状态。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("操作中断，请运行 list 核实当前状态。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
