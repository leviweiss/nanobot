"""Notion tools for the Business Lab task workflow."""

from __future__ import annotations

import os
from typing import Any

import httpx

from nanobot.agent.tools.base import Tool, tool_parameters
from nanobot.agent.tools.schema import IntegerSchema, StringSchema, tool_parameters_schema
from nanobot.agent.tools.task_authorization import (
    current_request_can_mutate_tasks,
    task_mutation_denied_message,
)

NOTION_VERSION = "2022-06-28"


def _plain_text(items: list[dict[str, Any]] | None) -> str:
    return "".join(item.get("plain_text", "") for item in items or [])


@tool_parameters(
    tool_parameters_schema(
        action=StringSchema(
            "Notion action.",
            enum=[
                "check_access",
                "list_page_children",
                "read_page",
                "search_pages",
                "list_tasks",
                "create_task",
                "update_task_status",
                "add_task_comment",
            ],
        ),
        page_id=StringSchema("Notion page/block id for page browsing actions. Defaults to NOTION_PAGE_ID.", nullable=True),
        query=StringSchema("Search text for search_pages.", nullable=True),
        title=StringSchema("Task title for create_task.", nullable=True),
        task_id=StringSchema("Notion page id for update_task_status or add_task_comment.", nullable=True),
        status=StringSchema("Status name for list_tasks filtering or update_task_status.", nullable=True),
        comment=StringSchema("Comment/body for create_task or add_task_comment.", nullable=True),
        limit=IntegerSchema(description="Maximum tasks to return for list_tasks.", minimum=1, maximum=25, nullable=True),
        required=["action"],
    )
)
class NotionTasksTool(Tool):
    """Read and mutate the configured Notion Tasks database."""

    @property
    def name(self) -> str:
        return "notion_tasks"

    @property
    def description(self) -> str:
        return (
            "Work with configured Business Lab Notion access. "
            "Use check_access before assuming Notion access works. "
            "Use list_page_children, read_page, and search_pages for accessible pages under the root page. "
            "list_tasks is read-only. create_task, update_task_status, and add_task_comment "
            "mutate Notion and are allowed only for authorized WhatsApp task participants."
        )

    def _token(self) -> str:
        return os.environ.get("NOTION_TOKEN", "").strip()

    def _root_page_id(self) -> str:
        return os.environ.get("NOTION_PAGE_ID", "").strip()

    def _database_id(self) -> str:
        return os.environ.get("NOTION_TASKS_DATABASE_ID", "").strip()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token()}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }

    def _configured(self) -> str | None:
        if not self._token():
            return "Error: NOTION_TOKEN is not configured for the NanoBot gateway."
        if not self._root_page_id():
            return "Error: NOTION_PAGE_ID is not configured for the NanoBot gateway."
        return None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.request(
                method,
                f"https://api.notion.com/v1{path}",
                headers=self._headers(),
                json=json_body,
            )
        data = response.json()
        if response.status_code >= 400:
            message = data.get("message") or response.text
            code = data.get("code") or response.status_code
            return {"object": "error", "code": code, "message": message, "status": response.status_code}
        return data

    async def _database(self) -> dict[str, Any]:
        database_id = self._database_id()
        if not database_id:
            return {
                "object": "error",
                "code": "missing_database",
                "message": "NOTION_TASKS_DATABASE_ID is not configured for the NanoBot gateway.",
            }
        return await self._request("GET", f"/databases/{database_id}")

    def _page_or_root_id(self, page_id: str | None) -> str:
        return (page_id or "").strip() or self._root_page_id()

    @staticmethod
    def _page_title(page: dict[str, Any]) -> str:
        props = page.get("properties", {})
        for prop in props.values():
            if prop.get("type") == "title":
                return _plain_text(prop.get("title"))
        return _plain_text(page.get("title"))

    @staticmethod
    def _block_line(block: dict[str, Any]) -> str:
        block_type = block.get("type", "")
        payload = block.get(block_type) if block_type else None
        text = ""
        if isinstance(payload, dict):
            if block_type in {"child_page", "child_database"}:
                text = payload.get("title", "")
            elif "rich_text" in payload:
                text = _plain_text(payload.get("rich_text"))
            elif block_type == "to_do":
                text = _plain_text(payload.get("rich_text"))
                checked = payload.get("checked")
                text = f"[{'x' if checked else ' '}] {text}".strip()
        text = " ".join(text.split())
        return f"{block_type} | id={block.get('id', '')} | {text}".rstrip()

    async def _children(self, block_id: str, limit: int | None) -> dict[str, Any]:
        page_size = min(limit or 25, 100)
        return await self._request("GET", f"/blocks/{block_id}/children?page_size={page_size}")

    @staticmethod
    def _title_property(database: dict[str, Any]) -> str | None:
        for name, prop in database.get("properties", {}).items():
            if prop.get("type") == "title":
                return name
        return None

    @staticmethod
    def _status_property(database: dict[str, Any]) -> tuple[str, str] | tuple[None, None]:
        properties = database.get("properties", {})
        for name, prop in properties.items():
            if name.strip().lower() == "status" and prop.get("type") in {"status", "select"}:
                return name, prop["type"]
        for name, prop in properties.items():
            if prop.get("type") == "status":
                return name, "status"
        for name, prop in database.get("properties", {}).items():
            if prop.get("type") == "select":
                return name, "select"
        return None, None

    @staticmethod
    def _task_summary(page: dict[str, Any]) -> str:
        props = page.get("properties", {})
        title = ""
        status = ""
        for name, prop in props.items():
            prop_type = prop.get("type")
            if prop_type == "title":
                title = _plain_text(prop.get("title"))
            elif prop_type == "status":
                status = (prop.get("status") or {}).get("name", "")
            elif prop_type == "select" and not status:
                status = (prop.get("select") or {}).get("name", "")
        parts = [f"id={page.get('id', '')}"]
        if status:
            parts.append(f"status={status}")
        if title:
            parts.append(f"title={title}")
        return " | ".join(parts)

    async def _check_access(self) -> str:
        root = await self._request("GET", f"/pages/{self._root_page_id()}")
        lines = []
        if root.get("object") == "error":
            lines.append(f"root_page=failed code={root.get('code')} message={root.get('message')}")
        else:
            lines.append(f"root_page=ok id={root.get('id')}")

        database_id = self._database_id()
        if not database_id:
            lines.append("tasks_database=not_configured")
        else:
            database = await self._database()
            if database.get("object") == "error":
                lines.append(
                    f"tasks_database=failed id={database_id} code={database.get('code')} "
                    f"message={database.get('message')}"
                )
            else:
                title = _plain_text(database.get("title"))
                lines.append(f"tasks_database=ok id={database.get('id')} title={title}")
        return "\n".join(lines)

    async def _list_page_children(self, page_id: str | None, limit: int | None) -> str:
        block_id = self._page_or_root_id(page_id)
        data = await self._children(block_id, limit)
        if data.get("object") == "error":
            return f"Error: Notion page children are not accessible: {data.get('message')}"
        results = data.get("results", [])
        if not results:
            return f"No child blocks found for page/block id={block_id}."
        return "\n".join(self._block_line(block) for block in results)

    async def _read_page(self, page_id: str | None, limit: int | None) -> str:
        resolved_page_id = self._page_or_root_id(page_id)
        page = await self._request("GET", f"/pages/{resolved_page_id}")
        title = ""
        if page.get("object") == "error":
            title = f"(page metadata unavailable: {page.get('message')})"
        else:
            title = self._page_title(page)

        children = await self._children(resolved_page_id, limit)
        if children.get("object") == "error":
            return f"Error: Notion page is not readable: {children.get('message')}"
        lines = [f"page_id={resolved_page_id}", f"title={title or '(untitled)'}", "children:"]
        results = children.get("results", [])
        if not results:
            lines.append("(none)")
        else:
            lines.extend(self._block_line(block) for block in results)
        return "\n".join(lines)

    async def _search_pages(self, query: str | None, limit: int | None) -> str:
        needle = (query or "").strip().lower()
        max_items = min(limit or 25, 50)
        queue = [self._root_page_id()]
        seen: set[str] = set()
        matches: list[str] = []

        while queue and len(seen) < max_items:
            page_id = queue.pop(0)
            if page_id in seen:
                continue
            seen.add(page_id)
            page = await self._request("GET", f"/pages/{page_id}")
            page_title = "" if page.get("object") == "error" else self._page_title(page)
            if not needle or needle in page_title.lower():
                matches.append(f"page | id={page_id} | {page_title or '(untitled)'}")

            children = await self._children(page_id, 100)
            if children.get("object") == "error":
                continue
            for block in children.get("results", []):
                block_type = block.get("type")
                line = self._block_line(block)
                if needle and needle in line.lower():
                    matches.append(line)
                if block_type == "child_page" and block.get("id") not in seen:
                    queue.append(block["id"])
                if len(matches) >= max_items:
                    break

        if not matches:
            return "No matching accessible Notion pages or blocks found."
        return "\n".join(matches[:max_items])

    async def _list_tasks(self, status: str | None, limit: int | None) -> str:
        database = await self._database()
        if database.get("object") == "error":
            return f"Error: Notion tasks database is not accessible: {database.get('message')}"

        body: dict[str, Any] = {"page_size": limit or 10}
        status_name, status_type = self._status_property(database)
        if status and status_name and status_type:
            body["filter"] = {"property": status_name, status_type: {"equals": status}}

        data = await self._request("POST", f"/databases/{self._database_id()}/query", json_body=body)
        if data.get("object") == "error":
            return f"Error: Notion task query failed: {data.get('message')}"
        results = data.get("results", [])
        if not results:
            return "No matching Notion tasks found."
        return "\n".join(self._task_summary(page) for page in results)

    async def _create_task(self, title: str | None, comment: str | None, status: str | None) -> str:
        if not current_request_can_mutate_tasks():
            return task_mutation_denied_message()
        if not title or not title.strip():
            return "Error: title is required for create_task."

        database = await self._database()
        if database.get("object") == "error":
            return f"Error: Notion tasks database is not accessible: {database.get('message')}"

        title_name = self._title_property(database)
        if not title_name:
            return "Error: Notion tasks database has no title property."

        properties: dict[str, Any] = {
            title_name: {"title": [{"text": {"content": title.strip()}}]},
        }
        status_name, status_type = self._status_property(database)
        if status and status_name and status_type:
            properties[status_name] = {status_type: {"name": status}}

        body: dict[str, Any] = {
            "parent": {"database_id": self._database_id()},
            "properties": properties,
        }
        if comment and comment.strip():
            body["children"] = [
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": comment.strip()}}]},
                }
            ]

        data = await self._request("POST", "/pages", json_body=body)
        if data.get("object") == "error":
            return f"Error: Notion task creation failed: {data.get('message')}"
        return f"Created Notion task id={data.get('id')} url={data.get('url')}"

    async def _update_task_status(self, task_id: str | None, status: str | None) -> str:
        if not current_request_can_mutate_tasks():
            return task_mutation_denied_message()
        if not task_id or not task_id.strip():
            return "Error: task_id is required for update_task_status."
        if not status or not status.strip():
            return "Error: status is required for update_task_status."

        database = await self._database()
        if database.get("object") == "error":
            return f"Error: Notion tasks database is not accessible: {database.get('message')}"

        status_name, status_type = self._status_property(database)
        if not status_name or not status_type:
            return "Error: Notion tasks database has no status/select property."

        body = {"properties": {status_name: {status_type: {"name": status.strip()}}}}
        data = await self._request("PATCH", f"/pages/{task_id.strip()}", json_body=body)
        if data.get("object") == "error":
            return f"Error: Notion task status update failed: {data.get('message')}"
        return f"Updated Notion task id={data.get('id')} property={status_name} status={status.strip()}"

    async def _add_task_comment(self, task_id: str | None, comment: str | None) -> str:
        if not current_request_can_mutate_tasks():
            return task_mutation_denied_message()
        if not task_id or not task_id.strip():
            return "Error: task_id is required for add_task_comment."
        if not comment or not comment.strip():
            return "Error: comment is required for add_task_comment."

        body = {
            "children": [
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": comment.strip()}}]},
                }
            ]
        }
        data = await self._request("PATCH", f"/blocks/{task_id.strip()}/children", json_body=body)
        if data.get("object") == "error":
            return f"Error: Notion task comment failed: {data.get('message')}"
        return f"Added comment to Notion task id={task_id.strip()}"

    async def execute(
        self,
        action: str,
        page_id: str | None = None,
        query: str | None = None,
        title: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
        comment: str | None = None,
        limit: int | None = None,
        **_: Any,
    ) -> str:
        configured_error = self._configured()
        if configured_error:
            return configured_error

        if action == "check_access":
            return await self._check_access()
        if action == "list_page_children":
            return await self._list_page_children(page_id, limit)
        if action == "read_page":
            return await self._read_page(page_id, limit)
        if action == "search_pages":
            return await self._search_pages(query, limit)
        if action == "list_tasks":
            return await self._list_tasks(status, limit)
        if action == "create_task":
            return await self._create_task(title, comment, status)
        if action == "update_task_status":
            return await self._update_task_status(task_id, status)
        if action == "add_task_comment":
            return await self._add_task_comment(task_id, comment)
        return f"Error: unsupported Notion action {action!r}."
