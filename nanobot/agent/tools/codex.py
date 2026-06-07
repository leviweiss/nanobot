"""Guarded Codex worker tool for bounded repo execution."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from nanobot.agent.tools.base import Tool, tool_parameters
from nanobot.agent.tools.schema import BooleanSchema, IntegerSchema, StringSchema, tool_parameters_schema

DEFAULT_ALLOWED_REPOS = {
    "marketplace": "/Users/leviweiss/Git/tech-business-lab/agent-skills-marketplace",
    "nanobot-runtime": "/Users/leviweiss/Git/tech-business-lab/nanobot-business-lab-runtime",
    "nanobot-upstream": "/Users/leviweiss/Git/HKUDS/nanobot",
}

DEFAULT_JOB_ROOT = "/Users/leviweiss/.nanobot/codex-jobs"
MAX_TASK_CHARS = 6000
MAX_RESULT_CHARS = 6000
MAX_LOG_CHARS = 4000


def _now_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_job_id() -> str:
    return f"{_now_slug()}-{uuid4().hex[:8]}"


def _parse_allowed_repos(raw: str) -> dict[str, str]:
    """Parse JSON or key=/path,key2=/path repo allow-list config."""
    if not raw.strip():
        return dict(DEFAULT_ALLOWED_REPOS)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass

    repos: dict[str, str] = {}
    for item in raw.split(","):
        if not item.strip() or "=" not in item:
            continue
        key, value = item.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key and value:
            repos[key] = value
    return repos or dict(DEFAULT_ALLOWED_REPOS)


def _repo_label(label: str | None) -> str:
    return (label or "marketplace").strip()


def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


async def _run(
    args: list[str],
    *,
    cwd: str | Path,
    timeout: int = 60,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"Timed out after {timeout}s"

    stdout_text = stdout.decode("utf-8", errors="replace")
    stderr_text = stderr.decode("utf-8", errors="replace")
    if stdout_path is not None:
        stdout_path.write_text(stdout_text, encoding="utf-8")
    if stderr_path is not None:
        stderr_path.write_text(stderr_text, encoding="utf-8")
    return proc.returncode or 0, stdout_text, stderr_text


@tool_parameters(
    tool_parameters_schema(
        repo_key=StringSchema(
            "Allowed repository key. Defaults to marketplace. Use action=list_repos to see keys.",
            nullable=True,
        ),
        task=StringSchema(
            "Bounded Codex task to run. Required for action=run.",
            max_length=MAX_TASK_CHARS,
            nullable=True,
        ),
        action=StringSchema("Codex action.", enum=["list_repos", "run"], nullable=True),
        mode=StringSchema(
            "Execution mode. inspect is read-only; patch/review can write inside an isolated git worktree.",
            enum=["inspect", "patch", "review"],
            nullable=True,
        ),
        role=StringSchema(
            "Worker role used in the prompt.",
            enum=["investigator", "implementer", "reviewer", "publisher"],
            nullable=True,
        ),
        max_minutes=IntegerSchema(
            description="Maximum Codex runtime in minutes.",
            minimum=1,
            maximum=60,
            nullable=True,
        ),
        use_worktree=BooleanSchema(
            description="Create an isolated git worktree for patch/review modes. Defaults true outside inspect.",
            default=True,
            nullable=True,
        ),
        allow_commit=BooleanSchema(
            description="Allow Codex to commit. Requires CODEX_TASK_ALLOW_COMMIT=1.",
            default=False,
            nullable=True,
        ),
        allow_pr=BooleanSchema(
            description="Allow Codex to push/open a PR. Requires CODEX_TASK_ALLOW_PR=1.",
            default=False,
            nullable=True,
        ),
        required=[],
    )
)
class CodexTaskTool(Tool):
    """Run bounded Codex worker jobs for approved local repositories."""

    @property
    def name(self) -> str:
        return "codex_task"

    @property
    def description(self) -> str:
        return (
            "Run Codex as a bounded worker for approved local repositories. "
            "Use list_repos to see allowed repo keys. Use run for engineering tasks such as "
            "inspection, tests, scoped patches, reviews, or PR preparation. The tool stores "
            "job artifacts under ~/.nanobot/codex-jobs and returns a concise summary. "
            "It does not send WhatsApp messages directly and commit/PR actions are disabled unless explicitly enabled."
        )

    @property
    def exclusive(self) -> bool:
        return True

    def _allowed_repos(self) -> dict[str, Path]:
        raw = os.environ.get("CODEX_TASK_ALLOWED_REPOS", "")
        return {key: Path(path).expanduser().resolve() for key, path in _parse_allowed_repos(raw).items()}

    def _job_root(self) -> Path:
        return Path(os.environ.get("CODEX_TASK_JOB_ROOT", DEFAULT_JOB_ROOT)).expanduser().resolve()

    def _codex_bin(self) -> str | None:
        configured = os.environ.get("CODEX_TASK_BIN", "").strip()
        if configured:
            return configured
        return shutil.which("codex")

    async def execute(
        self,
        repo_key: str | None = None,
        task: str | None = None,
        action: str | None = None,
        mode: str | None = None,
        role: str | None = None,
        max_minutes: int | None = None,
        use_worktree: bool | None = None,
        allow_commit: bool | None = None,
        allow_pr: bool | None = None,
        **kwargs: Any,
    ) -> str:
        action = (action or "run").strip()
        allowed_repos = self._allowed_repos()
        if action == "list_repos":
            lines = ["Allowed Codex repo keys:"]
            for key, path in sorted(allowed_repos.items()):
                status = "ok" if (path / ".git").exists() else "missing"
                lines.append(f"- {key}: {path} ({status})")
            return "\n".join(lines)

        if action != "run":
            return "Error: action must be list_repos or run."

        task_text = (task or "").strip()
        if not task_text:
            return "Error: task is required for action=run."
        if len(task_text) > MAX_TASK_CHARS:
            return f"Error: task is too long; maximum is {MAX_TASK_CHARS} characters."

        key = _repo_label(repo_key)
        repo = allowed_repos.get(key)
        if repo is None:
            return f"Error: repo_key {key!r} is not allowed. Call codex_task action=list_repos."
        if not (repo / ".git").exists():
            return f"Error: allowed repo {key!r} is not a git checkout at {repo}."

        codex_bin = self._codex_bin()
        if not codex_bin:
            return "Error: codex CLI was not found. Set CODEX_TASK_BIN or install codex on PATH."

        mode = (mode or "inspect").strip()
        role = (role or {
            "inspect": "investigator",
            "patch": "implementer",
            "review": "reviewer",
        }.get(mode, "investigator")).strip()
        timeout_minutes = max(1, min(max_minutes or 20, 60))
        commit_allowed = bool(allow_commit)
        pr_allowed = bool(allow_pr)
        if commit_allowed and os.environ.get("CODEX_TASK_ALLOW_COMMIT") != "1":
            return "Error: allow_commit requires CODEX_TASK_ALLOW_COMMIT=1 on the NanoBot gateway."
        if pr_allowed and os.environ.get("CODEX_TASK_ALLOW_PR") != "1":
            return "Error: allow_pr requires CODEX_TASK_ALLOW_PR=1 on the NanoBot gateway."

        job_id = _safe_job_id()
        job_dir = self._job_root() / job_id
        job_dir.mkdir(parents=True, exist_ok=False)
        result_path = job_dir / "last-message.md"
        stdout_path = job_dir / "codex.stdout.jsonl"
        stderr_path = job_dir / "codex.stderr.log"
        request_path = job_dir / "request.json"

        default_worktree = mode in {"patch", "review"}
        worktree = bool(default_worktree if use_worktree is None else use_worktree)
        workdir = repo
        branch_name = f"codex/job-{job_id}"
        setup_notes: list[str] = []

        if worktree:
            workdir = job_dir / "worktree"
            status_code, status_out, status_err = await _run(["git", "status", "--porcelain"], cwd=repo, timeout=20)
            if status_code != 0:
                return f"Error: could not inspect git status for {repo}: {status_err or status_out}"
            if status_out.strip():
                return (
                    "Error: refusing to create a Codex worktree from a dirty repo. "
                    "Commit/stash the repo or rerun with mode=inspect/use_worktree=false for read-only investigation."
                )
            add_code, add_out, add_err = await _run(
                ["git", "worktree", "add", "-b", branch_name, str(workdir), "HEAD"],
                cwd=repo,
                timeout=60,
            )
            if add_code != 0:
                return f"Error: git worktree creation failed: {add_err or add_out}"
            setup_notes.append(f"worktree={workdir}")

        sandbox = "read-only" if mode == "inspect" else "workspace-write"
        prompt = self._build_prompt(
            task=task_text,
            repo_key=key,
            repo=repo,
            mode=mode,
            role=role,
            job_id=job_id,
            allow_commit=commit_allowed,
            allow_pr=pr_allowed,
        )
        request_payload = {
            "job_id": job_id,
            "repo_key": key,
            "repo": str(repo),
            "workdir": str(workdir),
            "mode": mode,
            "role": role,
            "sandbox": sandbox,
            "allow_commit": commit_allowed,
            "allow_pr": pr_allowed,
            "task": task_text,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        request_path.write_text(json.dumps(request_payload, indent=2), encoding="utf-8")

        args = [
            codex_bin,
            "exec",
            "--cd",
            str(workdir),
            "--sandbox",
            sandbox,
            "--json",
            "--output-last-message",
            str(result_path),
            prompt,
        ]
        timeout_seconds = timeout_minutes * 60
        code, stdout, stderr = await _run(
            args,
            cwd=workdir,
            timeout=timeout_seconds,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )

        result = result_path.read_text(encoding="utf-8") if result_path.exists() else ""
        status_code, status_out, status_err = await _run(
            ["git", "status", "--short"],
            cwd=workdir,
            timeout=20,
        )
        changed_files = status_out.strip() if status_code == 0 else f"git status failed: {status_err or status_out}"

        summary = {
            "job_id": job_id,
            "exit_code": code,
            "repo_key": key,
            "workdir": str(workdir),
            "mode": mode,
            "role": role,
            "changed_files": changed_files,
            "last_message_path": str(result_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
        }
        (job_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

        lines = [
            f"Codex job {job_id} finished with exit_code={code}.",
            f"repo={key}",
            f"workdir={workdir}",
            f"mode={mode} role={role} sandbox={sandbox}",
        ]
        if setup_notes:
            lines.extend(setup_notes)
        lines.append(f"artifacts={job_dir}")
        if changed_files:
            lines.append("changed_files:")
            lines.append(changed_files)
        else:
            lines.append("changed_files: none")
        if result.strip():
            lines.append("last_message:")
            lines.append(_tail(result.strip(), MAX_RESULT_CHARS))
        if code != 0:
            log_tail = _tail((stderr or stdout).strip(), MAX_LOG_CHARS)
            if log_tail:
                lines.append("error_log_tail:")
                lines.append(log_tail)
        return "\n".join(lines)

    def _build_prompt(
        self,
        *,
        task: str,
        repo_key: str,
        repo: Path,
        mode: str,
        role: str,
        job_id: str,
        allow_commit: bool,
        allow_pr: bool,
    ) -> str:
        permissions = [
            "Do not send WhatsApp messages or contact users directly.",
            "If you are blocked by a product/business decision or need Levi/Tomer input, stop and return a section named HUMAN_INPUT_NEEDED with the exact question(s), who should answer, and what you will do after receiving the answer.",
            "Do not inspect secrets, browser cookies, passwords, private keys, or unrelated personal files.",
            "Stay inside the working repository unless the task explicitly requires reading generated job artifacts.",
            "Return a concise final report with summary, changed files, commands run, tests/checks, and remaining risks.",
        ]
        if not allow_commit:
            permissions.append("Do not create commits.")
        if not allow_pr:
            permissions.append("Do not push branches or open pull requests.")
        if mode == "inspect":
            permissions.append("Inspect only. Do not edit files.")
        elif mode == "review":
            permissions.append("Focus on review findings, bugs, regressions, and missing tests. Only edit files if the task explicitly asks for fixes.")
        else:
            permissions.append("Make only scoped changes needed for the task.")

        quoted_permissions = "\n".join(f"- {line}" for line in permissions)
        safe_task = re.sub(r"\s+", " ", task).strip()
        return (
            f"You are a Codex worker running behind NanoBot.\n"
            f"job_id: {job_id}\n"
            f"repo_key: {repo_key}\n"
            f"repo: {repo}\n"
            f"mode: {mode}\n"
            f"role: {role}\n\n"
            f"Task:\n{safe_task}\n\n"
            f"Bounds:\n{quoted_permissions}\n"
            f"\nHuman input protocol:\n"
            f"- When uncertain, do not guess and do not contact WhatsApp yourself.\n"
            f"- End with HUMAN_INPUT_NEEDED if Levi/Tomer input is required.\n"
            f"- Include: question, required_people, why it matters, and continuation_plan.\n"
            f"- NanoBot will ask the humans and resume you with their answers.\n"
        )
