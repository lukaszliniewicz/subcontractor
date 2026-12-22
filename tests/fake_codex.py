"""A stand-in for ``codex app-server``: the same messages, no model.

What a turn does follows from the first word of its prompt. Threads are kept
in ``FAKE_CODEX_HOME``, so that a second process finds them again.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

HOME = Path(os.environ["FAKE_CODEX_HOME"])
OPEN: dict[str, dict[str, Any]] = {}
WAITING: dict[str, Any] = {}
COUNTER = [int(time.time() * 1000)]


def new_id() -> str:
    """An ID that sorts after the ones before it."""
    COUNTER[0] += 1
    stamp = f"{COUNTER[0]:012x}"
    return f"{stamp[:8]}-{stamp[8:]}-7000-8000-000000000000"


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def notify(method: str, **params: Any) -> None:  # noqa: ANN401
    send({"method": method, "params": params})


def save(thread: dict[str, Any]) -> None:
    (HOME / f"{thread['id']}.json").write_text(json.dumps(thread))


def log(method: str, params: object) -> None:
    with (HOME / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps([method, params]) + "\n")


def item(thread: dict[str, Any], turn: dict[str, Any], **fields: Any) -> None:  # noqa: ANN401
    """Report a finished item and keep it."""
    entry = {"id": f"item_{len(turn['items'])}", **fields}
    turn["items"].append(entry)
    notify("item/completed", threadId=thread["id"], turnId=turn["id"], item=entry)


def end(
    thread: dict[str, Any], turn: dict[str, Any], status: str, error: object = None
) -> None:
    turn.update(status=status, error=error, completedAt=int(time.time()))
    save(thread)
    total = {
        "inputTokens": 100,
        "cachedInputTokens": 40,
        "outputTokens": 30,
        "reasoningOutputTokens": 10,
        "totalTokens": 130,
    }
    notify(
        "thread/tokenUsage/updated",
        threadId=thread["id"],
        turnId=turn["id"],
        tokenUsage={"total": total, "last": total},
    )
    notify("turn/completed", threadId=thread["id"], turn={**turn, "items": []})


def answer(thread: dict[str, Any], turn: dict[str, Any], text: str) -> None:
    """Stream a text in two halves, then finish it."""
    half = len(text) // 2
    item_id = f"item_{len(turn['items'])}"
    for part in (text[:half], text[half:]):
        notify(
            "item/agentMessage/delta",
            threadId=thread["id"],
            turnId=turn["id"],
            itemId=item_id,
            delta=part,
        )
    item(thread, turn, type="agentMessage", text=text)


def play(  # noqa: C901, PLR0912 - one branch per word
    thread: dict[str, Any], turn: dict[str, Any], prompt: str
) -> None:
    """Act out a turn as its prompt says."""
    word, _, rest = prompt.partition(" ")
    if word == "say":
        item(thread, turn, type="reasoning", summary=["Thinking"], content=[])
        item(thread, turn, type="commandExecution", command="ls", status="completed")
        answer(thread, turn, rest)
        end(thread, turn, "completed")
    elif word == "ask":
        WAITING["ask"] = (thread, turn)
        send(
            {
                "id": 900,
                "method": "item/commandExecution/requestApproval",
                "params": {
                    "threadId": thread["id"],
                    "turnId": turn["id"],
                    "itemId": "item_0",
                    "command": "touch x",
                    "cwd": thread["cwd"],
                    "reason": "outside the sandbox",
                    "networkApprovalContext": {"host": "example.org"},
                },
            }
        )
    elif word == "fail":
        end(
            thread,
            turn,
            "failed",
            {"message": f"it went wrong: {rest}", "codexErrorInfo": rest},
        )
    elif word == "meddle":
        # Naming a thread does not make it a subagent.
        item(
            thread,
            turn,
            type="collabAgentToolCall",
            tool="sendInput",
            status="failed",
            receiverThreadIds=[rest],
        )
        item(
            thread,
            turn,
            type="subAgentActivity",
            kind="interacted",
            agentThreadId=rest,
        )
        end(thread, turn, "completed")
    elif word == "busy":
        for number in range(int(rest)):
            item(
                thread,
                turn,
                type="commandExecution",
                command=f"echo {number}",
                status="completed",
            )
        end(thread, turn, "completed")
    elif word == "crowd":
        for _ in range(int(rest)):
            child = {"id": new_id(), "turns": [], "parentThreadId": thread["id"]}
            save({**child, "cwd": thread["cwd"]})
            item(
                thread,
                turn,
                type="subAgentActivity",
                kind="started",
                agentThreadId=child["id"],
            )
        end(thread, turn, "completed")
    elif word == "compact":
        for _ in range(3):
            item(thread, turn, type="contextCompaction")
        answer(thread, turn, "done")
        end(thread, turn, "completed")
    elif word == "work":
        # A finished text, which is saved, and one that still streams.
        answer(thread, turn, "saved")
        save(thread)
        notify(
            "item/agentMessage/delta",
            threadId=thread["id"],
            turnId=turn["id"],
            itemId="item_9",
            delta="streaming",
        )
    elif word == "run":
        # Joins the turn it steers.
        item(thread, turn, type="commandExecution", command=rest, status="completed")
    elif word == "die":
        save(thread)
        sys.exit(1)
    elif word == "delegate":
        child: dict[str, Any] = {"id": new_id(), "cwd": thread["cwd"], "turns": []}
        child["parentThreadId"] = thread["id"]
        OPEN[child["id"]] = child
        item(
            thread,
            turn,
            type="subAgentActivity",
            kind="started",
            agentThreadId=child["id"],
            agentPath="/child",
        )
        inner = begin(child, "wait for the parent", "msg_child")
        answer(child, inner, "from the child")
        end(child, inner, "completed")
        answer(thread, turn, "delegated")
        end(thread, turn, "completed")
    else:
        # "wait" and anything else: busy until steered or interrupted.
        notify(
            "item/agentMessage/delta",
            threadId=thread["id"],
            turnId=turn["id"],
            itemId="item_0",
            delta="working",
        )


def begin(thread: dict[str, Any], prompt: str, client_id: str) -> dict[str, Any]:
    turn: dict[str, Any] = {
        "id": new_id(),
        "status": "inProgress",
        "startedAt": int(time.time()),
        "items": [],
    }
    thread["turns"].append(turn)
    save(thread)
    notify("turn/started", threadId=thread["id"], turn=turn)
    content = [{"type": "text", "text": prompt}]
    item(thread, turn, type="userMessage", clientId=client_id, content=content)
    return turn


def listed(name: str) -> list[str]:
    path = HOME / name
    return path.read_text().split() if path.exists() else []


class Refused(Exception):  # noqa: N818
    """A request that Codex answers with an error."""


def opened(params: dict[str, Any]) -> dict[str, Any]:
    thread = OPEN.get(params["threadId"])
    if thread is None:
        message = f"thread not loaded: {params['threadId']}"
        raise Refused(message)
    return thread


def handle(  # noqa: C901, PLR0911, PLR0912, PLR0915
    method: str, params: dict[str, Any]
) -> tuple[object, Any]:
    """Return the result, and what is to happen once it has been sent."""
    if method in listed("refuse"):
        refusal = "refused for the test"
        raise Refused(refusal)
    match method:
        case "thread/start":
            thread: dict[str, Any] = {"id": new_id(), "turns": []}
            thread["createdAt"] = int(time.time())
            thread.update(cwd=params["cwd"], model=params.get("model"))
            OPEN[thread["id"]] = thread
            return {"thread": {**thread, "turns": []}}, None
        case "thread/read" | "thread/resume":
            path = HOME / f"{params['threadId']}.json"
            if not path.exists():
                message = f"thread not loaded: {params['threadId']}"
                raise Refused(message)
            thread = json.loads(path.read_text())
            if method == "thread/resume":
                OPEN[thread["id"]] = thread
            return {"thread": thread}, None
        case "thread/delete":
            path = HOME / f"{params['threadId']}.json"
            if not path.exists():
                message = f"no rollout found for thread id {params['threadId']}"
                raise Refused(message)
            path.unlink()
            # Its subagents' threads go with it.
            for other in HOME.glob("*-*.json"):
                saved = json.loads(other.read_text())
                if saved.get("parentThreadId") == params["threadId"]:
                    other.unlink()
            return {}, None
        case "turn/start":
            thread = opened(params)
            text = params["input"][0]["text"]
            turn = begin(thread, text, params["clientUserMessageId"])
            return {"turn": turn}, lambda: play(thread, turn, text)
        case "turn/steer":
            thread = opened(params)
            turn = thread["turns"][-1]
            if turn["status"] != "inProgress" or turn["id"] != params["expectedTurnId"]:
                message = "no active turn to steer"
                raise Refused(message)
            text = params["input"][0]["text"]
            return {"turnId": turn["id"]}, lambda: play(thread, turn, text)
        case "turn/interrupt":
            thread = opened(params)
            turn = thread["turns"][-1]
            if method in listed("early"):
                end(thread, turn, "interrupted")
                return {}, None
            return {}, lambda: end(thread, turn, "interrupted")
        case "model/list":
            efforts = [{"reasoningEffort": name} for name in ("low", "high")]
            model: dict[str, Any] = {
                "id": "gpt-test",
                "displayName": "GPT Test",
                "hidden": False,
            }
            model.update(supportedReasoningEfforts=efforts, inputModalities=["text"])
            model["defaultReasoningEffort"] = "low"
            return {"data": [model], "nextCursor": None}, None
        case "config/read":
            return {
                "config": {"mcp_servers": {"mail": {"url": params.get("cwd")}}}
            }, None
        case "account/rateLimits/read":
            return json.loads((HOME / "limits.json").read_text()), None
        case _:
            return {}, None


def serve(message: dict[str, Any], held: list[dict[str, Any]]) -> None:
    """Deal with one message, or keep it for later."""
    if "method" not in message:
        log("answer", message.get("result"))
        thread, turn = WAITING.pop("ask")
        answer(thread, turn, message["result"]["decision"])
        end(thread, turn, "completed")
        return
    if "id" not in message:
        return
    if message["method"] == "initialize":
        log("environment", sorted(os.environ))
    if message["method"] in listed("hang"):
        log(message["method"], message.get("params"))
        held.append(message)
        return
    if message not in held:
        log(message["method"], message.get("params"))
    try:
        result, then = handle(message["method"], message.get("params") or {})
    except Refused as exc:
        send({"id": message["id"], "error": {"code": -32600, "message": str(exc)}})
        return
    send({"id": message["id"], "result": result})
    if then is not None:
        then()


def main() -> None:
    """Answer requests until the input ends.

    Methods named in the file ``hang`` get no answer until they are taken out.
    """
    held: list[dict[str, Any]] = []
    for line in sys.stdin:
        if held and not listed("hang"):
            for late in held:
                serve(late, held)
            held.clear()
        serve(json.loads(line), held)


if __name__ == "__main__":
    main()
