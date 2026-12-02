"""The bridge's request log and deadline: one ASGI wrapper (wrap) around its routing.

Every HTTP request logs one "http" line: method, path class (/c/<token>/ as /c/*/, no query string), for POST
/mcp the JSON-RPC method and the tool name, status, ms and whether it was this instance's first request
(cold); the first one is preceded by a "cold_start" line with the commit the bundle was built from (BUILD_SHA,
written by scripts/build_lambda.sh). Never the body's arguments or ids, headers, user or IP. Lambda Web Adapter's readiness check (GET
HEALTH_PATH) is no request: it passes straight through, logs nothing and leaves the first real request cold.

A request still running at REQUEST_DEADLINE_S is cancelled (anyio cancel scope: every await in it raises),
counted (BridgeDeadline, alarm kw-bridge-deadline) and answered 504, or a JSON-RPC error on /mcp, so it never
reaches the 30 s Lambda timeout, which also kills the runtime. Code that waits (the bridge's agent requests)
ends its wait before that with time_left(). Before the deadline, at SLOW_LOG_S, a loop.call_later callback
logs "http_slow" with where the request's tasks wait. A blocking sync call (boto3 in an async handler) holds
the loop, so neither that callback nor the cancel can run: a watchdog thread then reads the loop thread's
frames. Whichever of the two comes first logs the line, once (_once).

A request is finished once its last body message (more_body false) is sent: the "http" line is logged then,
with that status and ms, and the slow log, the watchdog and the deadline are called off. Code still running
after it (a Starlette FileResponse closing its file) is no longer timed: a Lambda sandbox frozen right after
the response and thawed minutes later would otherwise count a sent download as a deadline cut.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import math
import os
import re
import sys
import sysconfig
import threading
import time
from collections.abc import Callable
from pathlib import Path

import anyio
from starlette.responses import JSONResponse

from kwcampus import obs
from kwcampus.obs import log, metrics

REQUEST_DEADLINE_S = 25.0
SLOW_LOG_S = 20.0
WATCHDOG_GRACE_S = 1.0  # the loop had this long to run the slow log itself
MAX_RPC_PEEK = 64 * 1024  # bigger /mcp bodies are passed on unread (rpc "?")
_RPC_NAME = re.compile(r"[A-Za-z0-9_./-]{1,64}")
_TIMEOUT_MESSAGE = "서버 응답이 늦어 중단했어요. 잠시 뒤 다시 시도해 주세요."
HEALTH_PATH = "/healthz"  # Lambda Web Adapter's readiness check: passed straight through, never logged
_BUILD_FILE = Path(__file__).resolve().parents[1] / "BUILD_SHA"  # kwcampus/BUILD_SHA in the Lambda bundle


def build_sha() -> str:
    """The commit this bundle was built from, or "dev" outside one (tests, a local run)."""
    try:
        return _BUILD_FILE.read_text(encoding="ascii").strip()[:40] or "dev"
    except (OSError, UnicodeDecodeError):
        return "dev"


class _RequestState:
    """One request's marker in the context (tasks it starts carry it) and its deadline (time.monotonic)."""

    __slots__ = ("deadline",)

    def __init__(self, deadline: float):
        self.deadline = deadline


_TOOL_ERROR = re.compile(rb'"isError"\s*:\s*true')
_REQUEST: contextvars.ContextVar[_RequestState | None] = contextvars.ContextVar("kw_request", default=None)
# as code objects spell it (sysconfig may name a symlink of the same directory)
_STDLIB = (sysconfig.get_paths()["stdlib"], os.path.dirname(os.path.dirname(asyncio.__file__)))
_served = False  # this instance has answered a request (the first one is "cold")


def time_left() -> float | None:
    """Seconds until the current request is cut (REQUEST_DEADLINE_S); None outside a request."""
    state = _REQUEST.get()
    return None if state is None else state.deadline - time.monotonic()


def _once() -> Callable[[], bool]:
    """True on the first call only, whichever thread makes it (the loop's callback or the watchdog)."""
    lock = threading.Lock()
    return lambda: lock.acquire(blocking=False)


def _path_class(path: str) -> str:
    if path.startswith("/c/"):  # the invite token never reaches the log
        path = "/c/*/" + path[3:].partition("/")[2]
    return path[:80]


async def _peek_rpc(receive):
    """Read a POST /mcp body once: (receive that replays it, JSON-RPC method, tool name, request id)."""
    held, size = [], 0
    while True:
        message = await receive()
        held.append(message)
        if message["type"] != "http.request":
            break
        size += len(message.get("body", b""))
        if not message.get("more_body") or size > MAX_RPC_PEEK:
            break
    replay = list(held)

    async def replaying():
        return replay.pop(0) if replay else await receive()

    rpc, tool, rpc_id = "?", None, None
    last = held[-1]
    if last["type"] == "http.request" and not last.get("more_body") and size <= MAX_RPC_PEEK:
        try:
            msg = json.loads(b"".join(m.get("body", b"") for m in held))
        except (ValueError, RecursionError):
            msg = None
        if isinstance(msg, dict):  # a batch stays "?"
            method, p = msg.get("method"), msg.get("params")
            rpc = method if isinstance(method, str) and _RPC_NAME.fullmatch(method) else "?"
            name = p.get("name") if rpc == "tools/call" and isinstance(p, dict) else None
            tool = name if isinstance(name, str) and _RPC_NAME.fullmatch(name) else None
            if isinstance(msg.get("id"), str | int) and not isinstance(msg.get("id"), bool):
                rpc_id = msg["id"]
    return replaying, rpc, tool, rpc_id


def _frame_label(frame) -> str:
    path = frame.f_code.co_filename.replace("\\", "/")
    if "site-packages/" in path:
        path = path.rsplit("site-packages/", 1)[1]
    elif "kwcampus/" in path:
        path = path.rsplit("kwcampus/", 1)[1]
    else:
        path = "/".join(path.rsplit("/", 2)[-2:])
    return f"{path}:{frame.f_code.co_name}:{frame.f_lineno}"


def _own(frame) -> bool:
    path = frame.f_code.co_filename
    if "/kwcampus/" in path or "/kw_mcp/" in path:
        return True
    return "site-packages" not in path and not path.startswith((*_STDLIB, "<"))


def _where(frames: list, skip: set) -> str:
    """Innermost 4 frames (inner < outer), plus the innermost frame of our code if not among them.
    Names and line numbers only: no local variable values."""
    frames = [f for f in frames if f.f_code not in skip]
    inner = frames[-4:][::-1]
    labels = [_frame_label(f) for f in inner]
    own = next((f for f in reversed(frames) if _own(f)), None)
    if own is not None and own not in inner:
        labels.append("... " + _frame_label(own))
    return " < ".join(labels)


def _await_chain(coro) -> list:
    """Frames of a suspended task, outer to inner (Task.get_stack gives only the outermost)."""
    frames = []
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None) or getattr(coro, "ag_frame", None)
        if frame is None:
            break
        frames.append(frame)
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None) or getattr(coro, "ag_await", None)
    return frames


def _tasks_where(token: object, skip: set) -> str:
    """Where this request waits. Tasks it started (the MCP server runs the tool in its own task) carry its
    context; shown is the one whose wait is closest to our own code (a tool, not the transport's queue)."""
    best, best_key = [], None
    for task in asyncio.all_tasks():
        if task.get_context().get(_REQUEST) is not token:
            continue
        frames = [f for f in _await_chain(task.get_coro()) if f.f_code not in skip]
        own_at = [i for i, f in enumerate(frames) if _own(f)]
        key = (bool(own_at), own_at[-1] - len(frames) if own_at else 0, len(frames))
        if best_key is None or key > best_key:
            best, best_key = frames, key
    return _where(best, skip)


def wrap(route):
    """The ASGI app: `route` (the bridge's routing) inside the request log and the deadline. Websocket, lifespan
    and HEALTH_PATH pass straight through."""

    async def app(scope, receive, send):
        global _served
        if scope["type"] != "http" or scope["path"] == HEALTH_PATH:
            # websocket, lifespan and the adapter's readiness check pass straight through: the check is no
            # request, so it neither logs nor makes the first real request look warm
            await route(scope, receive, send)
            return
        started, cold, _served = time.monotonic(), not _served, True
        if cold:  # which release this instance runs, once per instance
            log("cold_start", build=build_sha())
        fields: dict[str, object] = {"m": scope["method"], "p": _path_class(scope["path"])}
        is_mcp = scope["path"].rstrip("/") == "/mcp"
        status, rpc_id, first_slow = None, None, _once()
        finished, timed_out, deadline = False, False, None
        token = _RequestState(started + REQUEST_DEADLINE_S)
        context = _REQUEST.set(token)
        notes, _ = obs.start_notes()  # this task's context: tools add their codes (obs.note)

        async def run():
            nonlocal rpc_id
            body_receive = receive
            if is_mcp and scope["method"] == "POST":
                body_receive, fields["rpc"], tool, rpc_id = await _peek_rpc(receive)
                if tool:
                    fields["tool"] = tool
            await route(scope, body_receive, sending)

        async def sending(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            if "tool" in fields and message["type"] == "http.response.body" and _TOOL_ERROR.search(
                    message.get("body") or b""):
                notes["err"] = 1  # the tool answered with an error (isError), on an HTTP 200
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finish()

        def finish() -> None:
            """The response is sent: log it now and call off the slow log, the watchdog and the deadline."""
            nonlocal finished
            if finished or timed_out:  # the deadline's own answer is logged as the cut it is
                return
            finished = True
            first_slow()  # takes the slow line's one turn: it is never logged now
            slow_call.cancel()
            dog.cancel()
            if deadline is not None:
                deadline.deadline = math.inf
            log_http()

        def log_http(cut: bool = False) -> None:
            log("http", **fields, s=status, ms=round((time.monotonic() - started) * 1000), cold=cold,
                **notes, **({"timeout": True} if cut else {}))

        skip = {app.__code__, run.__code__, route.__code__, sending.__code__}

        def log_slow(where: str, blocked: bool = False) -> None:
            if first_slow():  # once: the loop's callback or the watchdog, atomically
                log("http_slow", **fields, ms=round((time.monotonic() - started) * 1000), cold=cold,
                    where=where, **({"blocked": True} if blocked else {}))

        loop_thread = threading.get_ident()

        def watchdog() -> None:
            frames, frame = [], sys._current_frames().get(loop_thread)
            while frame is not None:
                frames.append(frame)
                frame = frame.f_back
            log_slow(_where(frames[::-1], skip), blocked=True)

        slow_call = asyncio.get_running_loop().call_later(SLOW_LOG_S, lambda: log_slow(_tasks_where(token, skip)))
        dog = threading.Timer(SLOW_LOG_S + WATCHDOG_GRACE_S, watchdog)
        dog.daemon = True
        dog.start()
        try:
            with anyio.move_on_after(token.deadline - time.monotonic()) as deadline:
                await run()
            timed_out = deadline.cancelled_caught and not finished
            if timed_out:
                metrics(BridgeDeadline=1)
            if timed_out and status is None:  # once the response has started there is nothing left to say
                if is_mcp:
                    answer = JSONResponse({"jsonrpc": "2.0", "id": rpc_id,
                                           "error": {"code": -32001, "message": _TIMEOUT_MESSAGE}})
                else:
                    answer = JSONResponse({"error": "timeout"}, status_code=504)
                await answer(scope, receive, sending)
        except Exception:
            status = status or 500
            raise
        finally:
            slow_call.cancel()
            dog.cancel()
            _REQUEST.reset(context)
            if not finished:
                log_http(timed_out)

    return app
