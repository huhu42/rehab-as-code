"""
Cursor Cloud Agents API v1 integration.

Uses Cursor's REST API to programmatically launch cloud agents that work on
GitHub repositories. Agents run in isolated sandboxes, can create branches,
make commits, and open PRs.

API Reference: https://cursor.com/docs/background-agent/api/overview

Authentication: Basic Auth with API key from Cursor Dashboard → Integrations.
Set CURSOR_API_KEY in your .env file.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from typing import AsyncIterator

import httpx

from .base import AgentInvocation, CodingAgent, InvocationRequest, TraceEvent

logger = logging.getLogger(__name__)


class CursorApiAgent(CodingAgent):
    """Direct Cursor Cloud Agents API v1 client.

    Flow:
      1. POST /v1/agents - Create agent + initial run
      2. GET /v1/agents/{id}/runs/{runId}/stream - SSE stream of execution events
      3. GET /v1/agents/{id}/runs/{runId} - Poll run status until terminal
      4. Return PR URL once agent completes

    The agent handles context by including relevant file paths in the prompt.
    Cursor agents have access to the full repo via the GitHub integration.
    """

    name = "cursor_api"

    def __init__(
        self,
        poll_interval_sec: int = 5,
        timeout_sec: int = 600,
    ) -> None:
        self.api_key = os.getenv("CURSOR_API_KEY")
        self.base_url = os.getenv("CURSOR_API_BASE", "https://api.cursor.com")
        self.poll_interval_sec = poll_interval_sec
        self.timeout_sec = timeout_sec
        self._traces: dict[str, list[TraceEvent]] = {}
        self._agents: dict[str, dict] = {}  # invocation_id -> agent metadata

        if not self.api_key:
            logger.warning(
                "CURSOR_API_KEY not set. CursorApiAgent.invoke() will fail. "
                "Get your key from Cursor Dashboard → Integrations."
            )

    def _auth_header(self) -> dict[str, str]:
        """Basic auth header for Cursor API."""
        # Cursor uses Basic auth with API key as username, no password
        credentials = base64.b64encode(f"{self.api_key}:".encode()).decode()
        return {"Authorization": f"Basic {credentials}"}

    async def invoke(self, request: InvocationRequest) -> AgentInvocation:
        """Create a Cursor cloud agent and wait for completion."""
        if not self.api_key:
            raise RuntimeError(
                "CURSOR_API_KEY not set. Get your key from Cursor Dashboard → Integrations."
            )

        start = time.monotonic()
        trace: list[TraceEvent] = []

        def emit(event_type, label, payload=None):
            trace.append(
                TraceEvent(
                    type=event_type,
                    timestamp=time.monotonic() - start,
                    label=label,
                    payload=payload or {},
                )
            )

        emit(
            "agent_started",
            f"Cursor API agent invocation started for {request.flow}",
            {"flow": request.flow, "repo": request.repo},
        )

        # Build the prompt with context file references
        full_prompt = self._build_full_prompt(request)

        # Parse repo URL - request.repo is like "user/repo"
        repo_url = f"https://github.com/{request.repo}"

        async with httpx.AsyncClient(timeout=60.0) as client:
            # 1. Create agent with initial run
            emit("tool_call", "Creating Cursor cloud agent", {"repo": repo_url})

            create_payload = {
                "prompt": {"text": full_prompt},
                "repos": [{"url": repo_url, "startingRef": "main"}],
                "autoCreatePR": True,
                "branchName": f"cursor/{request.flow}-{int(time.time())}",
            }

            # Optionally specify model
            model_id = os.getenv("CURSOR_MODEL_ID")
            if model_id:
                create_payload["model"] = {"id": model_id}

            response = await client.post(
                f"{self.base_url}/v1/agents",
                headers={
                    **self._auth_header(),
                    "Content-Type": "application/json",
                },
                json=create_payload,
            )

            if response.status_code != 200:
                error_text = response.text
                emit("agent_failed", f"Failed to create agent: {error_text}")
                raise RuntimeError(f"Cursor API error: {response.status_code} - {error_text}")

            result = response.json()
            agent_data = result["agent"]
            run_data = result["run"]

            agent_id = agent_data["id"]
            run_id = run_data["id"]
            branch = agent_data.get("branchName")

            emit(
                "branch_created",
                f"Agent {agent_id} created, run {run_id} started",
                {"agent_id": agent_id, "run_id": run_id, "branch": branch},
            )

            # Store for trace streaming
            invocation_id = agent_id  # Use agent_id as invocation_id
            self._traces[invocation_id] = trace
            self._agents[invocation_id] = {
                "agent_id": agent_id,
                "run_id": run_id,
                "branch": branch,
            }

            # 2. Stream/poll for completion
            pr_url = await self._wait_for_completion(
                client, agent_id, run_id, emit
            )

            emit("agent_completed", f"PR ready: {pr_url}", {"pr_url": pr_url})

            return AgentInvocation(
                invocation_id=invocation_id,
                pr_url=pr_url,
                branch=branch,
                artifacts=[
                    {"type": "agent", "id": agent_id},
                    {"type": "run", "id": run_id},
                ],
            )

    async def _wait_for_completion(
        self,
        client: httpx.AsyncClient,
        agent_id: str,
        run_id: str,
        emit,
    ) -> str | None:
        """Poll run status until terminal. Returns PR URL if available."""
        deadline = time.monotonic() + self.timeout_sec
        pr_url = None

        terminal_statuses = {"FINISHED", "FAILED", "CANCELLED", "TIMED_OUT"}

        while time.monotonic() < deadline:
            # Get run status
            response = await client.get(
                f"{self.base_url}/v1/agents/{agent_id}/runs/{run_id}",
                headers=self._auth_header(),
            )

            if response.status_code != 200:
                logger.warning("Failed to get run status: %s", response.text)
                await asyncio.sleep(self.poll_interval_sec)
                continue

            run = response.json()
            status = run.get("status", "UNKNOWN")

            emit("tool_call", f"Run status: {status}", {"run_id": run_id, "status": status})

            if status in terminal_statuses:
                if status == "FINISHED":
                    # Get agent to find PR URL
                    agent_response = await client.get(
                        f"{self.base_url}/v1/agents/{agent_id}",
                        headers=self._auth_header(),
                    )
                    if agent_response.status_code == 200:
                        agent = agent_response.json()
                        # PR URL might be in the agent response or we need to find it
                        pr_url = agent.get("prUrl") or agent.get("url")

                    emit("pr_opened", f"Agent finished: {pr_url or 'PR created'}", {"status": status})
                elif status == "FAILED":
                    emit("agent_failed", "Agent run failed", {"status": status})
                    raise RuntimeError(f"Cursor agent run failed: {run}")
                elif status == "CANCELLED":
                    emit("agent_failed", "Agent run cancelled", {"status": status})
                    raise RuntimeError("Cursor agent run was cancelled")

                return pr_url

            await asyncio.sleep(self.poll_interval_sec)

        raise TimeoutError(f"Agent run did not complete within {self.timeout_sec}s")

    async def stream_trace(self, invocation_id: str) -> AsyncIterator[TraceEvent]:
        """Yield trace events collected during invocation.

        For live streaming, this also attempts to stream from the Cursor SSE endpoint
        if the run is still active.
        """
        # First yield cached trace events
        trace = self._traces.get(invocation_id, [])
        for event in trace:
            yield event

        # If we have agent metadata, try to stream live events
        agent_meta = self._agents.get(invocation_id)
        if not agent_meta or not self.api_key:
            return

        agent_id = agent_meta["agent_id"]
        run_id = agent_meta["run_id"]

        async with httpx.AsyncClient(timeout=None) as client:
            try:
                async with client.stream(
                    "GET",
                    f"{self.base_url}/v1/agents/{agent_id}/runs/{run_id}/stream",
                    headers={
                        **self._auth_header(),
                        "Accept": "text/event-stream",
                    },
                ) as response:
                    if response.status_code != 200:
                        return

                    start = time.monotonic()
                    async for line in response.aiter_lines():
                        if not line:
                            continue

                        # Parse SSE format
                        if line.startswith("event:"):
                            event_type = line[6:].strip()
                        elif line.startswith("data:"):
                            data_str = line[5:].strip()
                            if not data_str or data_str == "{}":
                                continue

                            try:
                                data = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue

                            # Map Cursor events to our TraceEvent format
                            trace_event = self._map_cursor_event(
                                event_type, data, time.monotonic() - start
                            )
                            if trace_event:
                                yield trace_event

                            # Exit on terminal events
                            if event_type in ("done", "error", "result"):
                                return

            except Exception as e:
                logger.warning("SSE stream error: %s", e)

    def _map_cursor_event(
        self, event_type: str, data: dict, timestamp: float
    ) -> TraceEvent | None:
        """Map Cursor SSE events to our TraceEvent format."""
        if event_type == "status":
            return TraceEvent(
                type="tool_call",
                timestamp=timestamp,
                label=f"Status: {data.get('status', 'unknown')}",
                payload=data,
            )
        elif event_type == "assistant":
            return TraceEvent(
                type="tool_call",
                timestamp=timestamp,
                label=f"Assistant: {data.get('text', '')[:100]}...",
                payload=data,
            )
        elif event_type == "tool_call":
            return TraceEvent(
                type="tool_call",
                timestamp=timestamp,
                label=f"Tool: {data.get('name', 'unknown')}",
                payload=data,
            )
        elif event_type == "thinking":
            return TraceEvent(
                type="tool_call",
                timestamp=timestamp,
                label="Thinking...",
                payload=data,
            )
        elif event_type == "result":
            status = data.get("status", "unknown")
            return TraceEvent(
                type="agent_completed" if status == "FINISHED" else "agent_failed",
                timestamp=timestamp,
                label=f"Run {status}",
                payload=data,
            )
        elif event_type == "error":
            return TraceEvent(
                type="agent_failed",
                timestamp=timestamp,
                label=f"Error: {data.get('message', 'unknown')}",
                payload=data,
            )

        return None

    def _build_full_prompt(self, request: InvocationRequest) -> str:
        """Build the complete prompt including context file info."""
        context_summary = "\n".join(
            f"- {path} ({len(content)} bytes)"
            for path, content in request.context_files.items()
        )

        return f"""## Task
{request.prompt}

## Context Files Available
The following context files contain relevant data for this task:
{context_summary}

## Instructions
1. Read the context files to understand current patient state
2. Consult protocol-library/ for evidence-based progressions
3. Update protocol.yaml following .cursorrules conventions
4. Create a PR with clear description of changes

Flow type: {request.flow}
"""
