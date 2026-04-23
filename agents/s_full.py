#!/usr/bin/env python3
# Harness: all mechanisms combined -- the complete cockpit for the model.
"""
s_full.py - Full Reference Agent

Capstone implementation combining the current s01-s19 teaching path.
This is not a single chapter demo. It is the integrated reference agent that
shows how the major mechanisms fit into one runtime.

    +------------------------------------------------------------------+
    |                        FULL AGENT                                 |
    |                                                                  |
    |  Base runtime: loop, tools, todos, subagents, skills, compact    |
    |  Control plane: permission, hooks, memory, prompt, recovery      |
    |  Runtime: tasks, background jobs, cron scheduler                 |
    |  Platform: teammates, protocols, autonomy, worktrees             |
    |  Extensions: plugins + MCP tools                                 |
    +------------------------------------------------------------------+

    REPL commands: /compact /tasks /team /inbox /schedules /mcp
"""

import datetime
import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from anthropic import Anthropic
from dotenv import load_dotenv

load_dotenv(override=True)
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

WORKDIR = Path.cwd()
client = Anthropic(base_url=os.getenv("ANTHROPIC_BASE_URL"))
MODEL = os.environ["MODEL_ID"]

TEAM_DIR = WORKDIR / ".team"
INBOX_DIR = TEAM_DIR / "inbox"
TASKS_DIR = WORKDIR / ".tasks"
SKILLS_DIR = WORKDIR / "skills"
TRANSCRIPT_DIR = WORKDIR / ".transcripts"
MEMORY_DIR = WORKDIR / ".memory"
SCHEDULE_DIR = WORKDIR / ".schedules"
WORKTREE_DIR = WORKDIR / ".worktrees"
PLUGIN_DIR = WORKDIR / ".claude-plugin"

TOKEN_THRESHOLD = 100000
POLL_INTERVAL = 5
IDLE_TIMEOUT = 60
MODEL_MAX_TOKENS = 8000
DYNAMIC_BOUNDARY = "=== DYNAMIC_BOUNDARY ==="

VALID_MSG_TYPES = {
    "message",
    "broadcast",
    "shutdown_request",
    "shutdown_response",
    "plan_review",
    "plan_approval_response",
}


# === SECTION: base_tools ===
def safe_path(p: str) -> Path:
    path = (WORKDIR / p).resolve()
    if not path.is_relative_to(WORKDIR):
        raise ValueError(f"Path escapes workspace: {p}")
    return path


def run_bash(command: str) -> str:
    dangerous = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
    if any(token in command for token in dangerous):
        return "Error: Dangerous command blocked"
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=WORKDIR,
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = (result.stdout + result.stderr).strip()
        return output[:50000] if output else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Timeout (120s)"
    except Exception as exc:
        return f"Error: {exc}"


def run_read(path: str, limit: Optional[int] = None) -> str:
    try:
        lines = safe_path(path).read_text().splitlines()
        if limit and limit < len(lines):
            lines = lines[:limit] + [f"... ({len(lines) - limit} more)"]
        return "\n".join(lines)[:50000]
    except Exception as exc:
        return f"Error: {exc}"


def run_write(path: str, content: str) -> str:
    try:
        file_path = safe_path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content)
        return f"Wrote {len(content)} bytes to {path}"
    except Exception as exc:
        return f"Error: {exc}"


def run_edit(path: str, old_text: str, new_text: str) -> str:
    try:
        file_path = safe_path(path)
        content = file_path.read_text()
        if old_text not in content:
            return f"Error: Text not found in {path}"
        file_path.write_text(content.replace(old_text, new_text, 1))
        return f"Edited {path}"
    except Exception as exc:
        return f"Error: {exc}"


# === SECTION: todos_subagents_skills_compaction ===
class TodoManager:
    def __init__(self):
        self.items: List[Dict[str, str]] = []

    def update(self, items: list) -> str:
        validated = []
        in_progress = 0
        for index, item in enumerate(items):
            content = str(item.get("content", "")).strip()
            status = str(item.get("status", "pending")).lower()
            priority = str(item.get("priority", "medium")).lower()
            if not content:
                raise ValueError(f"Item {index}: content required")
            if status not in ("pending", "in_progress", "completed", "cancelled"):
                raise ValueError(f"Item {index}: invalid status '{status}'")
            if priority not in ("low", "medium", "high"):
                raise ValueError(f"Item {index}: invalid priority '{priority}'")
            if status == "in_progress":
                in_progress += 1
            validated.append({"content": content, "status": status, "priority": priority})
        if in_progress > 1:
            raise ValueError("Only one in_progress item allowed")
        self.items = validated
        return self.render()

    def render(self) -> str:
        if not self.items:
            return "No todos."
        markers = {
            "pending": "[ ]",
            "in_progress": "[>]",
            "completed": "[x]",
            "cancelled": "[-]",
        }
        lines = []
        for item in self.items:
            suffix = f" ({item['priority']})" if item["priority"] != "medium" else ""
            lines.append(f"{markers.get(item['status'], '[?]')} {item['content']}{suffix}")
        done = sum(1 for item in self.items if item["status"] == "completed")
        lines.append(f"\n({done}/{len(self.items)} completed)")
        return "\n".join(lines)

    def has_open_items(self) -> bool:
        return any(item["status"] not in ("completed", "cancelled") for item in self.items)


class SkillLoader:
    def __init__(self, skills_dir: Path):
        self.skills: Dict[str, Dict[str, Any]] = {}
        if skills_dir.exists():
            for skill_file in sorted(skills_dir.rglob("SKILL.md")):
                text = skill_file.read_text()
                match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.DOTALL)
                meta: Dict[str, str] = {}
                body = text
                if match:
                    for line in match.group(1).splitlines():
                        if ":" in line:
                            key, value = line.split(":", 1)
                            meta[key.strip()] = value.strip()
                    body = match.group(2).strip()
                name = meta.get("name", skill_file.parent.name)
                self.skills[name] = {"meta": meta, "body": body}

    def descriptions(self) -> str:
        if not self.skills:
            return "(no skills)"
        return "\n".join(
            f"- {name}: {info['meta'].get('description', '')}" for name, info in sorted(self.skills.items())
        )

    def load(self, name: str) -> str:
        skill = self.skills.get(name)
        if not skill:
            return f"Error: Unknown skill '{name}'"
        return f"<skill name=\"{name}\">\n{skill['body']}\n</skill>"


def estimate_tokens(messages: list) -> int:
    return len(json.dumps(messages, default=str)) // 4


def microcompact(messages: list) -> None:
    tool_results = []
    for message in messages:
        if message.get("role") == "user" and isinstance(message.get("content"), list):
            for part in message["content"]:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    tool_results.append(part)
    if len(tool_results) <= 3:
        return
    for part in tool_results[:-3]:
        if isinstance(part.get("content"), str) and len(part["content"]) > 100:
            part["content"] = "[cleared]"


def auto_compact(messages: list) -> list:
    TRANSCRIPT_DIR.mkdir(exist_ok=True)
    transcript_path = TRANSCRIPT_DIR / f"transcript_{int(time.time())}.jsonl"
    with transcript_path.open("w") as handle:
        for message in messages:
            handle.write(json.dumps(message, default=str) + "\n")
    summary = "Conversation compacted for continuity."
    try:
        response = client.messages.create(
            model=MODEL,
            messages=[
                {
                    "role": "user",
                    "content": f"Summarize for continuity:\n{json.dumps(messages, default=str)[-80000:]}",
                }
            ],
            max_tokens=2000,
        )
        content = getattr(response, "content", [])
        if content and hasattr(content[0], "text"):
            summary = content[0].text
    except Exception:
        pass
    return [{"role": "user", "content": f"[Compressed. Transcript: {transcript_path}]\n{summary}"}]


def run_subagent(prompt: str, agent_type: str = "Explore") -> str:
    sub_tools = [
        {
            "name": "bash",
            "description": "Run command.",
            "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
        {
            "name": "read_file",
            "description": "Read file.",
            "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
    ]
    if agent_type != "Explore":
        sub_tools.extend(
            [
                {
                    "name": "write_file",
                    "description": "Write file.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                        "required": ["path", "content"],
                    },
                },
                {
                    "name": "edit_file",
                    "description": "Edit file.",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                        },
                        "required": ["path", "old_text", "new_text"],
                    },
                },
            ]
        )
    handlers = {
        "bash": lambda **kw: run_bash(kw["command"]),
        "read_file": lambda **kw: run_read(kw["path"]),
        "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
        "edit_file": lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
    }
    messages = [{"role": "user", "content": prompt}]
    response = None
    for _ in range(30):
        response = client.messages.create(model=MODEL, messages=messages, tools=sub_tools, max_tokens=MODEL_MAX_TOKENS)
        messages.append({"role": "assistant", "content": response.content})
        if getattr(response, "stop_reason", None) != "tool_use":
            break
        results = []
        for block in response.content:
            if getattr(block, "type", None) == "tool_use":
                handler = handlers.get(block.name, lambda **kw: "Unknown tool")
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(handler(**block.input))[:50000]})
        messages.append({"role": "user", "content": results})
    if response:
        return "".join(block.text for block in response.content if hasattr(block, "text")) or "(no summary)"
    return "(subagent failed)"


# === SECTION: permission_hooks_memory_prompt_recovery ===
class PermissionManager:
    READ_ONLY_TOOLS = {
        "read_file",
        "task_get",
        "task_list",
        "check_background",
        "cron_list",
        "list_teammates",
        "read_inbox",
        "worktree_list",
        "mcp_list_servers",
        "mcp_list_tools",
    }
    DANGEROUS_BASH_PATTERNS = ("rm -rf", "sudo", "shutdown", "reboot", "mkfs", "dd if=")

    def __init__(self, mode: str = "default", rules: Optional[list] = None):
        self.mode = mode
        self.rules = rules or []

    def _is_read_only(self, tool_name: str) -> bool:
        if tool_name in self.READ_ONLY_TOOLS:
            return True
        if tool_name.startswith("mcp__"):
            lowered = tool_name.lower()
            return any(token in lowered for token in ("__list", "__get", "__read", "__show", "__search", "__query"))
        return False

    def check(self, tool_name: str, tool_input: dict) -> dict:
        if tool_name == "bash":
            command = tool_input.get("command", "")
            if any(pattern in command for pattern in self.DANGEROUS_BASH_PATTERNS):
                return {"behavior": "deny", "reason": "Dangerous bash command blocked"}
        if self._is_read_only(tool_name):
            return {"behavior": "allow", "reason": "Read-only capability"}
        if self.mode == "auto":
            return {"behavior": "allow", "reason": "Auto mode enabled"}
        return {"behavior": "ask", "reason": "State-changing capability requires confirmation"}

    def ask_user(self, tool_name: str, tool_input: dict) -> bool:
        preview = json.dumps(tool_input, ensure_ascii=False)[:200]
        print(f"\n[permission] {tool_name}: {preview}")
        try:
            answer = input("Allow? (y/n): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("y", "yes")


HOOK_EVENTS = ("SessionStart", "PreToolUse", "PostToolUse")


class HookManager:
    def __init__(self):
        self.hooks = {event: [] for event in HOOK_EVENTS}

    def register(self, event: str, hook) -> None:
        if event not in self.hooks:
            raise ValueError(f"Unknown hook event: {event}")
        self.hooks[event].append(hook)

    def run_hooks(self, event: str, context: dict = None) -> dict:
        if event not in self.hooks:
            return {"blocked": False, "messages": []}
        result = {"blocked": False, "messages": []}
        context = context or {}
        for hook in self.hooks[event]:
            hook_result = hook(context) or {}
            if hook_result.get("blocked"):
                result["blocked"] = True
            if hook_result.get("message"):
                result["messages"].append(hook_result["message"])
            if hook_result.get("messages"):
                result["messages"].extend(hook_result["messages"])
            if "tool_input" in hook_result:
                result["tool_input"] = hook_result["tool_input"]
        return result


class MemoryManager:
    def __init__(self, memory_dir: Path = None):
        self.memory_dir = memory_dir or MEMORY_DIR
        self.memory_dir.mkdir(parents=True, exist_ok=True)

    def load_all(self):
        memories = []
        for memory_file in sorted(self.memory_dir.glob("*.md")):
            text = memory_file.read_text()
            match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.DOTALL)
            if match:
                meta = {}
                for line in match.group(1).splitlines():
                    if ":" in line:
                        key, value = line.split(":", 1)
                        meta[key.strip()] = value.strip()
                memories.append({"meta": meta, "content": match.group(2).strip(), "path": memory_file})
            else:
                memories.append({"meta": {"name": memory_file.stem, "type": "project"}, "content": text.strip(), "path": memory_file})
        return memories

    def load_memory_prompt(self) -> str:
        memories = self.load_all()
        if not memories:
            return ""
        parts = ["# Memories (persistent)"]
        for item in memories:
            meta = item["meta"]
            parts.append(
                f"[{meta.get('type', 'project')}] {meta.get('name', item['path'].stem)}: {meta.get('description', '')}\n{item['content']}"
            )
        return "\n\n".join(parts)

    def save_memory(self, name: str, description: str, mem_type: str, content: str) -> str:
        path = self.memory_dir / f"{name}.md"
        path.write_text(
            "---\n"
            f"name: {name}\n"
            f"description: {description}\n"
            f"type: {mem_type}\n"
            "---\n"
            f"{content}\n"
        )
        return f"Saved memory to {path}"


class SystemPromptBuilder:
    def __init__(self, workdir: Path = None, tools: Optional[list] = None):
        self.workdir = workdir or WORKDIR
        self.tools = tools or []

    def _build_core(self) -> str:
        return (
            f"You are a coding agent operating in {self.workdir}.\n"
            "Use tools to inspect the workspace before making changes.\n"
            "Prefer the smallest correct change, verify what you claim, and keep outputs concise."
        )

    def _build_tool_inventory(self) -> str:
        if not self.tools:
            return ""
        lines = ["# Available tools"]
        for tool in self.tools:
            params = ", ".join(tool.get("input_schema", {}).get("properties", {}).keys())
            lines.append(f"- {tool['name']}({params}): {tool['description']}")
        return "\n".join(lines)

    def _build_skill_metadata(self) -> str:
        text = SKILLS.descriptions().strip()
        if not text or text == "(no skills)":
            return ""
        return "# Available skills\n" + text

    def _load_instruction_files(self) -> str:
        parts = []
        for name in ("CLAUDE.md", "GEMINI.md", "AGENTS.md"):
            path = self.workdir / name
            if path.exists():
                parts.append(f"## {name}\n{path.read_text().strip()}")
        if not parts:
            return ""
        return "# Local instructions\n\n" + "\n\n".join(parts)

    def _build_dynamic_context(self) -> str:
        return "# Dynamic context\n" + "\n".join(
            [
                f"Current date: {datetime.date.today().isoformat()}",
                f"Working directory: {self.workdir}",
                f"Model: {MODEL}",
                f"Platform: {os.uname().sysname}",
            ]
        )

    def build(self) -> str:
        sections = [self._build_core()]
        for section in (
            self._build_tool_inventory(),
            self._build_skill_metadata(),
            MEMORY.load_memory_prompt(),
            self._load_instruction_files(),
        ):
            if section:
                sections.append(section)
        sections.append(DYNAMIC_BOUNDARY)
        sections.append(self._build_dynamic_context())
        return "\n\n".join(section for section in sections if section)


def build_system_reminder(extra: Optional[str] = None) -> Optional[dict]:
    if not extra:
        return None
    return {"role": "user", "content": f"<system-reminder>\n{extra}\n</system-reminder>"}


def call_model_with_recovery(messages: list, system_prompt: str, tools: list, max_tokens: int = MODEL_MAX_TOKENS):
    working_messages = list(messages)
    attempts = 0
    collected = []
    while True:
        try:
            response = client.messages.create(
                model=MODEL,
                system=system_prompt,
                messages=working_messages,
                tools=tools,
                max_tokens=max_tokens,
            )
        except Exception as exc:
            text = str(exc).lower()
            if "prompt" in text and ("long" in text or "too large" in text or "context" in text):
                working_messages = auto_compact(working_messages)
                attempts += 1
                if attempts > 1:
                    raise
                continue
            if any(token in text for token in ("timeout", "tempor", "connection", "unavailable", "rate limit")) and attempts < 3:
                time.sleep(2 ** attempts)
                attempts += 1
                continue
            raise
        collected.extend(getattr(response, "content", []))
        if getattr(response, "stop_reason", None) != "max_tokens":
            return SimpleNamespace(content=collected, stop_reason=getattr(response, "stop_reason", None))
        working_messages.append({"role": "assistant", "content": response.content})
        working_messages.append({"role": "user", "content": "Continue from where you stopped."})


# === SECTION: tasks_background_scheduler ===
class TaskManager:
    def __init__(self):
        TASKS_DIR.mkdir(exist_ok=True)

    def _next_id(self) -> int:
        ids = [int(path.stem.split("_")[1]) for path in TASKS_DIR.glob("task_*.json")]
        return max(ids, default=0) + 1

    def _load(self, task_id: int) -> dict:
        path = TASKS_DIR / f"task_{task_id}.json"
        if not path.exists():
            raise ValueError(f"Task {task_id} not found")
        return json.loads(path.read_text())

    def _save(self, task: dict) -> None:
        (TASKS_DIR / f"task_{task['id']}.json").write_text(json.dumps(task, indent=2))

    def create(self, subject: str, description: str = "") -> str:
        task = {
            "id": self._next_id(),
            "subject": subject,
            "description": description,
            "status": "pending",
            "owner": None,
            "blockedBy": [],
        }
        self._save(task)
        return json.dumps(task, indent=2)

    def get(self, task_id: int) -> str:
        return json.dumps(self._load(task_id), indent=2)

    def update(
        self,
        task_id: int,
        status: Optional[str] = None,
        add_blocked_by: Optional[list] = None,
        remove_blocked_by: Optional[list] = None,
    ) -> str:
        task = self._load(task_id)
        if status:
            task["status"] = status
            if status == "completed":
                for path in TASKS_DIR.glob("task_*.json"):
                    other = json.loads(path.read_text())
                    if task_id in other.get("blockedBy", []):
                        other["blockedBy"].remove(task_id)
                        self._save(other)
            if status == "deleted":
                (TASKS_DIR / f"task_{task_id}.json").unlink(missing_ok=True)
                return f"Task {task_id} deleted"
        if add_blocked_by:
            task["blockedBy"] = sorted(set(task.get("blockedBy", []) + add_blocked_by))
        if remove_blocked_by:
            task["blockedBy"] = [item for item in task.get("blockedBy", []) if item not in remove_blocked_by]
        self._save(task)
        return json.dumps(task, indent=2)

    def list_all(self) -> str:
        tasks = [json.loads(path.read_text()) for path in sorted(TASKS_DIR.glob("task_*.json"))]
        if not tasks:
            return "No tasks."
        markers = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]", "deleted": "[-]"}
        lines = []
        for task in tasks:
            owner = f" @{task['owner']}" if task.get("owner") else ""
            blocked = f" (blocked by: {task['blockedBy']})" if task.get("blockedBy") else ""
            lines.append(f"{markers.get(task['status'], '[?]')} #{task['id']}: {task['subject']}{owner}{blocked}")
        return "\n".join(lines)

    def claim(self, task_id: int, owner: str) -> str:
        task = self._load(task_id)
        task["owner"] = owner
        task["status"] = "in_progress"
        self._save(task)
        return f"Claimed task #{task_id} for {owner}"


class BackgroundManager:
    def __init__(self):
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.notifications: Queue = Queue()

    def run(self, command: str, timeout: int = 120) -> str:
        task_id = str(uuid.uuid4())[:8]
        self.tasks[task_id] = {"status": "running", "command": command, "result": None}
        thread = threading.Thread(target=self._exec, args=(task_id, command, timeout), daemon=True)
        thread.start()
        return f"Background task {task_id} started: {command[:80]}"

    def _exec(self, task_id: str, command: str, timeout: int) -> None:
        try:
            result = subprocess.run(
                command,
                shell=True,
                cwd=WORKDIR,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            output = (result.stdout + result.stderr).strip()[:50000]
            self.tasks[task_id].update({"status": "completed", "result": output or "(no output)"})
        except Exception as exc:
            self.tasks[task_id].update({"status": "error", "result": str(exc)})
        self.notifications.put(
            {
                "task_id": task_id,
                "status": self.tasks[task_id]["status"],
                "result": (self.tasks[task_id]["result"] or "")[:500],
            }
        )

    def check(self, tid: Optional[str] = None) -> str:
        if tid:
            task = self.tasks.get(tid)
            return f"[{task['status']}] {task.get('result') or '(running)'}" if task else f"Unknown: {tid}"
        return "\n".join(
            f"{task_id}: [{task['status']}] {task['command'][:60]}" for task_id, task in self.tasks.items()
        ) or "No bg tasks."

    def drain(self) -> list:
        notifications = []
        while not self.notifications.empty():
            notifications.append(self.notifications.get_nowait())
        return notifications


class CronScheduler:
    def __init__(self, schedule_dir: Path = None):
        self.schedule_dir = schedule_dir or SCHEDULE_DIR
        self.schedule_dir.mkdir(parents=True, exist_ok=True)
        self.schedule_path = self.schedule_dir / "schedules.json"
        self.schedules = self._load()

    def _load(self) -> Dict[str, Dict[str, Any]]:
        if self.schedule_path.exists():
            return json.loads(self.schedule_path.read_text())
        return {}

    def _save(self) -> None:
        self.schedule_path.write_text(json.dumps(self.schedules, indent=2))

    def _next_run(self, cron_expr: str) -> float:
        if cron_expr.startswith("@hourly"):
            return time.time() + 3600
        return time.time() + 60

    def create(self, cron_expr: str, prompt: str, recurring: bool = True) -> str:
        schedule_id = str(uuid.uuid4())[:8]
        self.schedules[schedule_id] = {
            "id": schedule_id,
            "cron": cron_expr,
            "prompt": prompt,
            "recurring": recurring,
            "next_run": self._next_run(cron_expr),
        }
        self._save()
        return schedule_id

    def list_all(self) -> str:
        if not self.schedules:
            return "No schedules."
        lines = []
        for schedule in self.schedules.values():
            recurring = "recurring" if schedule.get("recurring", True) else "one-shot"
            lines.append(f"{schedule['id']}: {schedule['cron']} ({recurring}) -> {schedule['prompt']}")
        return "\n".join(lines)

    def delete(self, schedule_id: str) -> str:
        if schedule_id not in self.schedules:
            return f"Unknown schedule: {schedule_id}"
        del self.schedules[schedule_id]
        self._save()
        return f"Deleted schedule {schedule_id}"

    def drain(self) -> list:
        now = time.time()
        injections = []
        to_delete = []
        for schedule_id, schedule in list(self.schedules.items()):
            if schedule.get("next_run", now + 1) > now:
                continue
            injections.append(
                {
                    "role": "user",
                    "content": (
                        f"<scheduled-prompt id=\"{schedule_id}\" cron=\"{schedule['cron']}\">\n"
                        f"{schedule['prompt']}\n"
                        "</scheduled-prompt>"
                    ),
                }
            )
            if schedule.get("recurring", True):
                schedule["next_run"] = self._next_run(schedule["cron"])
            else:
                to_delete.append(schedule_id)
        for schedule_id in to_delete:
            self.schedules.pop(schedule_id, None)
        if injections or to_delete:
            self._save()
        return injections


# === SECTION: team_protocols_autonomy_worktrees ===
class MessageBus:
    def __init__(self):
        INBOX_DIR.mkdir(parents=True, exist_ok=True)

    def send(self, sender: str, to: str, content: str, msg_type: str = "message", extra: dict = None) -> str:
        message = {"type": msg_type, "from": sender, "content": content, "timestamp": time.time()}
        if extra:
            message.update(extra)
        with (INBOX_DIR / f"{to}.jsonl").open("a") as handle:
            handle.write(json.dumps(message) + "\n")
        return f"Sent {msg_type} to {to}"

    def read_inbox(self, name: str) -> list:
        path = INBOX_DIR / f"{name}.jsonl"
        if not path.exists():
            return []
        messages = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        path.write_text("")
        return messages

    def broadcast(self, sender: str, content: str, names: list) -> str:
        count = 0
        for name in names:
            if name == sender:
                continue
            self.send(sender, name, content, "broadcast")
            count += 1
        return f"Broadcast to {count} teammates"


def make_protocol_message(msg_type: str, sender: str, content: str, **extra) -> dict:
    return {"type": msg_type, "from": sender, "content": content, **extra}


shutdown_requests: Dict[str, Dict[str, Any]] = {}
plan_requests: Dict[str, Dict[str, Any]] = {}


class TeammateManager:
    def __init__(self, bus: MessageBus, task_mgr: TaskManager):
        TEAM_DIR.mkdir(exist_ok=True)
        self.bus = bus
        self.task_mgr = task_mgr
        self.config_path = TEAM_DIR / "config.json"
        self.config = self._load()

    def _load(self) -> dict:
        if self.config_path.exists():
            return json.loads(self.config_path.read_text())
        return {"team_name": "default", "members": []}

    def _save(self) -> None:
        self.config_path.write_text(json.dumps(self.config, indent=2))

    def _find(self, name: str) -> Optional[dict]:
        for member in self.config["members"]:
            if member["name"] == name:
                return member
        return None

    def _set_status(self, name: str, status: str) -> None:
        member = self._find(name)
        if member:
            member["status"] = status
            self._save()

    def spawn(self, name: str, role: str, prompt: str) -> str:
        member = self._find(name)
        if member:
            if member["status"] not in ("idle", "shutdown"):
                return f"Error: '{name}' is currently {member['status']}"
            member["status"] = "working"
            member["role"] = role
        else:
            self.config["members"].append({"name": name, "role": role, "status": "working"})
        self._save()
        thread = threading.Thread(target=self._loop, args=(name, role, prompt), daemon=True)
        thread.start()
        return f"Spawned '{name}' (role: {role})"

    def _loop(self, name: str, role: str, prompt: str) -> None:
        team_name = self.config.get("team_name", "default")
        system_prompt = (
            f"You are '{name}', role: {role}, team: {team_name}, at {WORKDIR}. "
            "Use idle when done with current work. You may auto-claim tasks."
        )
        messages = [{"role": "user", "content": prompt}]
        tools = [
            {
                "name": "bash",
                "description": "Run command.",
                "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
            },
            {
                "name": "read_file",
                "description": "Read file.",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            },
            {
                "name": "write_file",
                "description": "Write file.",
                "input_schema": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"],
                },
            },
            {
                "name": "edit_file",
                "description": "Edit file.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
            {
                "name": "send_message",
                "description": "Send message.",
                "input_schema": {
                    "type": "object",
                    "properties": {"to": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["to", "content"],
                },
            },
            {"name": "idle", "description": "Signal idle state.", "input_schema": {"type": "object", "properties": {}}},
            {
                "name": "claim_task",
                "description": "Claim task by ID.",
                "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]},
            },
        ]
        while True:
            for _ in range(50):
                inbox = self.bus.read_inbox(name)
                for message in inbox:
                    if message.get("type") == "shutdown_request":
                        self._set_status(name, "shutdown")
                        return
                    messages.append({"role": "user", "content": json.dumps(message)})
                try:
                    response = client.messages.create(
                        model=MODEL,
                        system=system_prompt,
                        messages=messages,
                        tools=tools,
                        max_tokens=MODEL_MAX_TOKENS,
                    )
                except Exception:
                    self._set_status(name, "shutdown")
                    return
                messages.append({"role": "assistant", "content": response.content})
                if getattr(response, "stop_reason", None) != "tool_use":
                    break
                results = []
                idle_requested = False
                for block in response.content:
                    if getattr(block, "type", None) != "tool_use":
                        continue
                    if block.name == "idle":
                        idle_requested = True
                        output = "Entering idle phase."
                    elif block.name == "claim_task":
                        output = self.task_mgr.claim(block.input["task_id"], name)
                    elif block.name == "send_message":
                        output = self.bus.send(name, block.input["to"], block.input["content"])
                    else:
                        dispatch = {
                            "bash": lambda **kw: run_bash(kw["command"]),
                            "read_file": lambda **kw: run_read(kw["path"]),
                            "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
                            "edit_file": lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
                        }
                        output = dispatch.get(block.name, lambda **kw: "Unknown tool")(**block.input)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
                messages.append({"role": "user", "content": results})
                if idle_requested:
                    break
            self._set_status(name, "idle")
            resumed = False
            for _ in range(IDLE_TIMEOUT // max(POLL_INTERVAL, 1)):
                time.sleep(POLL_INTERVAL)
                inbox = self.bus.read_inbox(name)
                if inbox:
                    for message in inbox:
                        if message.get("type") == "shutdown_request":
                            self._set_status(name, "shutdown")
                            return
                        messages.append({"role": "user", "content": json.dumps(message)})
                    resumed = True
                    break
                for path in sorted(TASKS_DIR.glob("task_*.json")):
                    task = json.loads(path.read_text())
                    if task.get("status") == "pending" and not task.get("owner") and not task.get("blockedBy"):
                        self.task_mgr.claim(task["id"], name)
                        messages.append(
                            {
                                "role": "user",
                                "content": f"<auto-claimed>Task #{task['id']}: {task['subject']}\n{task.get('description', '')}</auto-claimed>",
                            }
                        )
                        resumed = True
                        break
                if resumed:
                    break
            if not resumed:
                self._set_status(name, "shutdown")
                return
            self._set_status(name, "working")

    def list_all(self) -> str:
        if not self.config["members"]:
            return "No teammates."
        lines = [f"Team: {self.config['team_name']}"]
        for member in self.config["members"]:
            lines.append(f"  {member['name']} ({member['role']}): {member['status']}")
        return "\n".join(lines)

    def member_names(self) -> list:
        return [member["name"] for member in self.config["members"]]


class WorktreeManager:
    def __init__(self, base_dir: Path = None):
        self.base_dir = base_dir or WORKTREE_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def create(self, task_id: int, branch_name: str = "") -> str:
        name = branch_name or f"task-{task_id}"
        path = self.base_dir / name
        command = ["git", "worktree", "add", str(path), "-b", name]
        try:
            result = subprocess.run(command, cwd=WORKDIR, capture_output=True, text=True, timeout=120)
            output = (result.stdout + result.stderr).strip()
            return output or f"Created worktree {name}"
        except Exception as exc:
            return f"Error: {exc}"

    def list_all(self) -> str:
        try:
            result = subprocess.run(["git", "worktree", "list"], cwd=WORKDIR, capture_output=True, text=True, timeout=30)
            output = (result.stdout + result.stderr).strip()
            return output or "No worktrees."
        except Exception as exc:
            return f"Error: {exc}"

    def remove(self, name: str) -> str:
        target = self.base_dir / name
        try:
            result = subprocess.run(["git", "worktree", "remove", str(target)], cwd=WORKDIR, capture_output=True, text=True, timeout=120)
            output = (result.stdout + result.stderr).strip()
            return output or f"Removed worktree {name}"
        except Exception as exc:
            return f"Error: {exc}"


# === SECTION: plugins_mcp ===
class PluginLoader:
    def __init__(self, plugin_dir: Path = None):
        self.plugin_dir = plugin_dir or PLUGIN_DIR
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        self.plugins: List[dict] = []

    def discover(self) -> list:
        manifests = []
        for path in sorted(self.plugin_dir.rglob("*.json")):
            try:
                data = json.loads(path.read_text())
            except Exception:
                continue
            data["_path"] = str(path)
            manifests.append(data)
        self.plugins = manifests
        return manifests

    def server_specs(self) -> list:
        specs = []
        for plugin in self.plugins:
            for name, config in plugin.get("mcpServers", {}).items():
                specs.append({"name": name, **config})
        return specs


class MCPClient:
    def __init__(self, server_name: str, command: str, args: Optional[list] = None, env: Optional[dict] = None):
        self.server_name = server_name
        self.command = command
        self.args = args or []
        self.env = {**os.environ, **(env or {})}
        self.process = None
        self._request_id = 0
        self._tools = []

    def connect(self):
        try:
            self.process = subprocess.Popen(
                [self.command] + self.args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
                text=True,
            )
            self._send(
                {
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "teaching-agent", "version": "1.0"},
                    },
                }
            )
            response = self._recv()
            if response and "result" in response:
                self._send({"method": "notifications/initialized"})
                return True
        except FileNotFoundError:
            print(f"[MCP] Server command not found: {self.command}")
        except Exception as exc:
            print(f"[MCP] Connection failed: {exc}")
        return False

    def list_tools(self) -> list:
        self._send({"method": "tools/list", "params": {}})
        response = self._recv()
        if response and "result" in response:
            self._tools = response["result"].get("tools", [])
        return self._tools

    def call_tool(self, tool_name: str, arguments: dict) -> str:
        self._send({"method": "tools/call", "params": {"name": tool_name, "arguments": arguments}})
        response = self._recv()
        if response and "result" in response:
            content = response["result"].get("content", [])
            return "\n".join(item.get("text", str(item)) for item in content)
        if response and "error" in response:
            return f"MCP Error: {response['error'].get('message', 'unknown')}"
        return "MCP Error: no response"

    def get_agent_tools(self) -> list:
        agent_tools = []
        for tool in self._tools:
            agent_tools.append(
                {
                    "name": f"mcp__{self.server_name}__{tool['name']}",
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("inputSchema", {"type": "object", "properties": {}}),
                    "_mcp_server": self.server_name,
                    "_mcp_tool": tool["name"],
                }
            )
        return agent_tools

    def disconnect(self) -> None:
        if not self.process:
            return
        try:
            self._send({"method": "shutdown"})
            self.process.terminate()
            self.process.wait(timeout=5)
        except Exception:
            try:
                self.process.kill()
            except Exception:
                pass
        self.process = None

    def _send(self, message: dict) -> None:
        if not self.process or self.process.poll() is not None:
            return
        self._request_id += 1
        envelope = {"jsonrpc": "2.0", "id": self._request_id, **message}
        try:
            self.process.stdin.write(json.dumps(envelope) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, AttributeError):
            pass

    def _recv(self) -> Optional[dict]:
        if not self.process or self.process.poll() is not None:
            return None
        try:
            line = self.process.stdout.readline()
        except Exception:
            return None
        if not line:
            return None
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return None


class MCPToolRouter:
    def __init__(self):
        self.clients: Dict[str, MCPClient] = {}

    def sync_from_plugins(self, plugin_loader: PluginLoader) -> None:
        for spec in plugin_loader.server_specs():
            name = spec["name"]
            if name in self.clients:
                continue
            command = spec.get("command")
            if not command:
                continue
            client_obj = MCPClient(name, command, spec.get("args", []), spec.get("env", {}))
            if client_obj.connect():
                client_obj.list_tools()
                self.clients[name] = client_obj

    def get_agent_tools(self) -> list:
        tools = []
        for client_obj in self.clients.values():
            tools.extend(client_obj.get_agent_tools())
        return tools

    def call(self, tool_name: str, arguments: dict) -> str:
        if not tool_name.startswith("mcp__"):
            return f"Unknown MCP tool: {tool_name}"
        _, server_name, actual_tool = tool_name.split("__", 2)
        client_obj = self.clients.get(server_name)
        if not client_obj:
            return f"Unknown MCP server: {server_name}"
        return client_obj.call_tool(actual_tool, arguments)

    def list_servers(self) -> str:
        if not self.clients:
            return "No MCP servers connected."
        return "\n".join(sorted(self.clients.keys()))

    def list_tools(self) -> str:
        tools = []
        for client_obj in self.clients.values():
            tools.extend(tool["name"] for tool in client_obj.get_agent_tools())
        return "\n".join(sorted(tools)) or "No MCP tools available."


# === SECTION: global_instances ===
TODO = TodoManager()
SKILLS = SkillLoader(SKILLS_DIR)
MEMORY = MemoryManager()
HOOKS = HookManager()
PERMISSIONS = PermissionManager()
TASK_MGR = TaskManager()
BG = BackgroundManager()
SCHEDULER = CronScheduler()
BUS = MessageBus()
WORKTREES = WorktreeManager()
PLUGINS = PluginLoader()
MCP = MCPToolRouter()
TEAM = TeammateManager(BUS, TASK_MGR)

PLUGINS.discover()
MCP.sync_from_plugins(PLUGINS)


# === SECTION: system_prompt ===
def build_tool_pool() -> list:
    base_tools = [
        {
            "name": "bash",
            "description": "Run a shell command.",
            "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
        },
        {
            "name": "read_file",
            "description": "Read file contents.",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["path"],
            },
        },
        {
            "name": "write_file",
            "description": "Write content to file.",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
        {
            "name": "edit_file",
            "description": "Replace exact text in file.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
        {
            "name": "TodoWrite",
            "description": "Update task tracking list.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string"},
                                "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "cancelled"]},
                                "priority": {"type": "string", "enum": ["low", "medium", "high"]},
                            },
                            "required": ["content", "status"],
                        },
                    }
                },
                "required": ["items"],
            },
        },
        {
            "name": "task",
            "description": "Spawn a subagent for isolated exploration or work.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "agent_type": {"type": "string", "enum": ["Explore", "general-purpose"]},
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "load_skill",
            "description": "Load specialized knowledge by name.",
            "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        },
        {"name": "compress", "description": "Manually compress conversation context.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "memory_save",
            "description": "Save a persistent cross-session memory.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "mem_type": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["name", "description", "mem_type", "content"],
            },
        },
        {
            "name": "background_run",
            "description": "Run command in background thread.",
            "input_schema": {
                "type": "object",
                "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}},
                "required": ["command"],
            },
        },
        {
            "name": "check_background",
            "description": "Check background task status.",
            "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}},
        },
        {
            "name": "task_create",
            "description": "Create a persistent task.",
            "input_schema": {
                "type": "object",
                "properties": {"subject": {"type": "string"}, "description": {"type": "string"}},
                "required": ["subject"],
            },
        },
        {
            "name": "task_get",
            "description": "Get task details by ID.",
            "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]},
        },
        {
            "name": "task_update",
            "description": "Update task status or dependencies.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer"},
                    "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "deleted"]},
                    "add_blocked_by": {"type": "array", "items": {"type": "integer"}},
                    "remove_blocked_by": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["task_id"],
            },
        },
        {"name": "task_list", "description": "List all tasks.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "cron_create",
            "description": "Create a cron schedule that re-enters the main loop.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "cron_expr": {"type": "string"},
                    "prompt": {"type": "string"},
                    "recurring": {"type": "boolean"},
                },
                "required": ["cron_expr", "prompt"],
            },
        },
        {"name": "cron_list", "description": "List all cron schedules.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "cron_delete",
            "description": "Delete a cron schedule.",
            "input_schema": {"type": "object", "properties": {"schedule_id": {"type": "string"}}, "required": ["schedule_id"]},
        },
        {
            "name": "spawn_teammate",
            "description": "Spawn a persistent teammate.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "role": {"type": "string"},
                    "prompt": {"type": "string"},
                },
                "required": ["name", "role", "prompt"],
            },
        },
        {"name": "list_teammates", "description": "List all teammates.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "send_message",
            "description": "Send a message to a teammate.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "content": {"type": "string"},
                    "msg_type": {"type": "string", "enum": sorted(VALID_MSG_TYPES)},
                },
                "required": ["to", "content"],
            },
        },
        {"name": "read_inbox", "description": "Read and drain the lead inbox.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "broadcast",
            "description": "Broadcast a message to all teammates.",
            "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]},
        },
        {
            "name": "shutdown_request",
            "description": "Request a teammate to shut down.",
            "input_schema": {"type": "object", "properties": {"teammate": {"type": "string"}}, "required": ["teammate"]},
        },
        {
            "name": "plan_approval",
            "description": "Approve or reject a teammate plan request.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string"},
                    "approve": {"type": "boolean"},
                    "feedback": {"type": "string"},
                },
                "required": ["request_id", "approve"],
            },
        },
        {"name": "idle", "description": "Enter idle state.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "claim_task",
            "description": "Claim a task from the board.",
            "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]},
        },
        {
            "name": "worktree_create",
            "description": "Create an isolated git worktree for a task.",
            "input_schema": {
                "type": "object",
                "properties": {"task_id": {"type": "integer"}, "branch_name": {"type": "string"}},
                "required": ["task_id"],
            },
        },
        {"name": "worktree_list", "description": "List git worktrees.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "worktree_remove",
            "description": "Remove a git worktree by name.",
            "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
        },
        {"name": "mcp_list_servers", "description": "List connected MCP servers.", "input_schema": {"type": "object", "properties": {}}},
        {"name": "mcp_list_tools", "description": "List normalized MCP tools.", "input_schema": {"type": "object", "properties": {}}},
    ]
    return base_tools + MCP.get_agent_tools()


PROMPT_BUILDER = SystemPromptBuilder(WORKDIR, tools=[])
TOOLS = build_tool_pool()
PROMPT_BUILDER.tools = TOOLS
SYSTEM = PROMPT_BUILDER.build()


# === SECTION: tool_dispatch ===
def handle_shutdown_request(teammate: str) -> str:
    request_id = str(uuid.uuid4())[:8]
    shutdown_requests[request_id] = {"target": teammate, "status": "pending"}
    BUS.send("lead", teammate, "Please shut down.", "shutdown_request", {"request_id": request_id})
    return f"Shutdown request {request_id} sent to '{teammate}'"


def handle_plan_review(request_id: str, approve: bool, feedback: str = "") -> str:
    request = plan_requests.get(request_id)
    if not request:
        return f"Error: Unknown plan request_id '{request_id}'"
    request["status"] = "approved" if approve else "rejected"
    BUS.send(
        "lead",
        request["from"],
        feedback,
        "plan_approval_response",
        {"request_id": request_id, "approve": approve, "feedback": feedback},
    )
    return f"Plan {request['status']} for '{request['from']}'"


def refresh_tooling() -> None:
    global TOOLS, SYSTEM
    PLUGINS.discover()
    MCP.sync_from_plugins(PLUGINS)
    TOOLS = build_tool_pool()
    PROMPT_BUILDER.tools = TOOLS
    SYSTEM = PROMPT_BUILDER.build()


def route_tool(tool_name: str, tool_input: dict) -> str:
    if tool_name == "bash":
        return run_bash(tool_input["command"])
    if tool_name == "read_file":
        return run_read(tool_input["path"], tool_input.get("limit"))
    if tool_name == "write_file":
        return run_write(tool_input["path"], tool_input["content"])
    if tool_name == "edit_file":
        return run_edit(tool_input["path"], tool_input["old_text"], tool_input["new_text"])
    if tool_name == "TodoWrite":
        return TODO.update(tool_input["items"])
    if tool_name == "task":
        return run_subagent(tool_input["prompt"], tool_input.get("agent_type", "Explore"))
    if tool_name == "load_skill":
        return SKILLS.load(tool_input["name"])
    if tool_name == "compress":
        return "Compressing..."
    if tool_name == "memory_save":
        return MEMORY.save_memory(tool_input["name"], tool_input["description"], tool_input["mem_type"], tool_input["content"])
    if tool_name == "background_run":
        return BG.run(tool_input["command"], tool_input.get("timeout", 120))
    if tool_name == "check_background":
        return BG.check(tool_input.get("task_id"))
    if tool_name == "task_create":
        return TASK_MGR.create(tool_input["subject"], tool_input.get("description", ""))
    if tool_name == "task_get":
        return TASK_MGR.get(tool_input["task_id"])
    if tool_name == "task_update":
        return TASK_MGR.update(
            tool_input["task_id"],
            tool_input.get("status"),
            tool_input.get("add_blocked_by"),
            tool_input.get("remove_blocked_by"),
        )
    if tool_name == "task_list":
        return TASK_MGR.list_all()
    if tool_name == "cron_create":
        return SCHEDULER.create(tool_input["cron_expr"], tool_input["prompt"], tool_input.get("recurring", True))
    if tool_name == "cron_list":
        return SCHEDULER.list_all()
    if tool_name == "cron_delete":
        return SCHEDULER.delete(tool_input["schedule_id"])
    if tool_name == "spawn_teammate":
        return TEAM.spawn(tool_input["name"], tool_input["role"], tool_input["prompt"])
    if tool_name == "list_teammates":
        return TEAM.list_all()
    if tool_name == "send_message":
        return BUS.send("lead", tool_input["to"], tool_input["content"], tool_input.get("msg_type", "message"))
    if tool_name == "read_inbox":
        return json.dumps(BUS.read_inbox("lead"), indent=2)
    if tool_name == "broadcast":
        return BUS.broadcast("lead", tool_input["content"], TEAM.member_names())
    if tool_name == "shutdown_request":
        return handle_shutdown_request(tool_input["teammate"])
    if tool_name == "plan_approval":
        return handle_plan_review(tool_input["request_id"], tool_input["approve"], tool_input.get("feedback", ""))
    if tool_name == "idle":
        return "Lead does not idle."
    if tool_name == "claim_task":
        return TASK_MGR.claim(tool_input["task_id"], "lead")
    if tool_name == "worktree_create":
        return WORKTREES.create(tool_input["task_id"], tool_input.get("branch_name", ""))
    if tool_name == "worktree_list":
        return WORKTREES.list_all()
    if tool_name == "worktree_remove":
        return WORKTREES.remove(tool_input["name"])
    if tool_name == "mcp_list_servers":
        return MCP.list_servers()
    if tool_name == "mcp_list_tools":
        return MCP.list_tools()
    if tool_name.startswith("mcp__"):
        return MCP.call(tool_name, tool_input)
    return f"Unknown tool: {tool_name}"


def execute_tool(tool_name: str, tool_input: dict) -> str:
    decision = PERMISSIONS.check(tool_name, tool_input)
    if decision["behavior"] == "deny":
        return f"Denied: {decision['reason']}"
    if decision["behavior"] == "ask" and not PERMISSIONS.ask_user(tool_name, tool_input):
        return "Denied: User rejected tool call"
    context = {"tool_name": tool_name, "tool_input": tool_input, "decision": decision}
    hook_pre = HOOKS.run_hooks("PreToolUse", context)
    if hook_pre.get("blocked"):
        return "Blocked by pre-tool hook"
    tool_input = hook_pre.get("tool_input", tool_input)
    output = route_tool(tool_name, tool_input)
    hook_post = HOOKS.run_hooks("PostToolUse", {**context, "tool_output": output})
    messages = hook_pre.get("messages", []) + hook_post.get("messages", [])
    if messages:
        output = output + "\n\n" + "\n".join(str(message) for message in messages)
    if tool_name in {"memory_save", "mcp_list_servers", "mcp_list_tools"} or tool_name.startswith("mcp__"):
        refresh_tooling()
    return output


# === SECTION: model_call_wrapper ===
def _inject_notifications(messages: list, bg_notifications: list, scheduled_notifications: list, inbox_messages: list) -> None:
    if bg_notifications:
        text = "\n".join(f"[bg:{item['task_id']}] {item['status']}: {item['result']}" for item in bg_notifications)
        messages.append({"role": "user", "content": f"<background-results>\n{text}\n</background-results>"})
    for scheduled in scheduled_notifications:
        messages.append(scheduled)
    if inbox_messages:
        messages.append({"role": "user", "content": f"<inbox>{json.dumps(inbox_messages, indent=2)}</inbox>"})


# === SECTION: agent_loop ===
def agent_loop(messages: list):
    rounds_without_todo = 0
    session_hook = HOOKS.run_hooks("SessionStart", {"workdir": str(WORKDIR)})
    if session_hook.get("messages"):
        for message in session_hook["messages"]:
            messages.append({"role": "user", "content": str(message)})
    while True:
        microcompact(messages)
        if estimate_tokens(messages) > TOKEN_THRESHOLD:
            print("[auto-compact triggered]")
            messages[:] = auto_compact(messages)

        bg_notifications = BG.drain()
        scheduled_notifications = SCHEDULER.drain()
        inbox_messages = BUS.read_inbox("lead")
        _inject_notifications(messages, bg_notifications, scheduled_notifications, inbox_messages)

        reminder = build_system_reminder("Keep the task board and runtime events in sync.")
        if reminder:
            messages.append(reminder)

        response = call_model_with_recovery(messages, SYSTEM, TOOLS)
        messages.append({"role": "assistant", "content": response.content})
        if getattr(response, "stop_reason", None) != "tool_use":
            return

        results = []
        used_todo = False
        manual_compress = False
        for block in response.content:
            if getattr(block, "type", None) != "tool_use":
                continue
            if block.name == "compress":
                manual_compress = True
            try:
                output = execute_tool(block.name, block.input)
            except Exception as exc:
                output = f"Error: {exc}"
            print(f"> {block.name}:")
            print(str(output)[:200])
            results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(output)})
            if block.name == "TodoWrite":
                used_todo = True

        rounds_without_todo = 0 if used_todo else rounds_without_todo + 1
        if TODO.has_open_items() and rounds_without_todo >= 3:
            results.append({"type": "text", "text": "<reminder>Update your todos.</reminder>"})
        messages.append({"role": "user", "content": results})

        if manual_compress:
            print("[manual compact]")
            messages[:] = auto_compact(messages)
            return


# === SECTION: repl ===
if __name__ == "__main__":
    history = []
    while True:
        try:
            query = input("\033[36ms_full >> \033[0m")
        except (EOFError, KeyboardInterrupt):
            break
        if query.strip().lower() in ("q", "exit", ""):
            break
        if query.strip() == "/compact":
            if history:
                print("[manual compact via /compact]")
                history[:] = auto_compact(history)
            continue
        if query.strip() == "/tasks":
            print(TASK_MGR.list_all())
            continue
        if query.strip() == "/team":
            print(TEAM.list_all())
            continue
        if query.strip() == "/inbox":
            print(json.dumps(BUS.read_inbox("lead"), indent=2))
            continue
        if query.strip() == "/schedules":
            print(SCHEDULER.list_all())
            continue
        if query.strip() == "/mcp":
            print("Servers:")
            print(MCP.list_servers())
            print("\nTools:")
            print(MCP.list_tools())
            continue
        history.append({"role": "user", "content": query})
        agent_loop(history)
        response_content = history[-1]["content"]
        if isinstance(response_content, list):
            for block in response_content:
                if hasattr(block, "text"):
                    print(block.text)
        print()
