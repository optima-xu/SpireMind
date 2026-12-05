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
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await queue.put({"type": "pong", "data": {"status": session.status}})
                elif msg == "snapshot":
                    await queue.put({"type": "session_snapshot", "data": session.snapshot()})

        reader_task = asyncio.create_task(_reader())
        get_task: asyncio.Task | None = None
        try:
            while True:
                get_task = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {reader_task, get_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if reader_task in done:
                    reader_task.result()
                    break
                event = get_task.result()
                await websocket.send_json(event)
        finally:
            tasks = [reader_task] if get_task is None else [reader_task, get_task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        session.unsubscribe(queue)
