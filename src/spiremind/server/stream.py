"""WebSocket event streaming bridge for live AgentSession updates."""

from __future__ import annotations

import asyncio

from fastapi import WebSocket, WebSocketDisconnect

from spiremind.agent.session import AgentSession


async def stream_session_events(websocket: WebSocket, session: AgentSession) -> None:
    """Accept a WebSocket client, push full initial snapshot, and stream live events."""
    await websocket.accept()
    queue = session.subscribe()
    try:
        await websocket.send_json({"type": "session_snapshot", "data": session.snapshot()})

        async def _reader() -> None:
            async for msg in websocket.iter_text():
                if msg == "ping":
                    await queue.put({"type": "pong", "data": {"status": session.status}})
                elif msg == "snapshot":
                    await queue.put({"type": "session_snapshot", "data": session.snapshot()})

        async def _writer() -> None:
            try:
                while True:
                    await websocket.send_json(await queue.get())
            except WebSocketDisconnect:
                pass

        async with asyncio.TaskGroup() as tasks:
            reader = tasks.create_task(_reader())
            writer = tasks.create_task(_writer())
            _, pending = await asyncio.wait((reader, writer), return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        session.unsubscribe(queue)
