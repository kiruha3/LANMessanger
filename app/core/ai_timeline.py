"""Ordered Pi text/thinking/tool projection, independent of Qt widgets.

Adapted from bb's provider-pi/delta-translation.ts and assistant-stream-projection.ts.
Copyright (c) 2026 Michael Yong, MIT; see licenses/bb-MIT.txt.
Source: https://github.com/get-bb/bb/tree/7794941da1b6e2baf017e5f7ab65b5f223fcaf54
"""
import json
import uuid
from difflib import SequenceMatcher


INCOMPLETE_STATUSES = ("stopped", "failed", "interrupted")


def message_text(message):
    content = message.get("content", [])
    if isinstance(content, str):
        return content
    return "\n".join(block.get("text", "") for block in content if block.get("type") == "text")


class Timeline:
    def __init__(self, messages, redact):
        self.messages = messages
        self.redact = redact
        self._blocks = {}
        self._tools = {}
        for message in messages:
            message.setdefault("id", str(uuid.uuid4()))
            if message.get("tool_id"):
                self._tools[message["tool_id"]] = message

    def _append(self, role, **fields):
        message = {"id": str(uuid.uuid4()), "role": role, **fields}
        self.messages.append(message)
        return message

    def _text(self, role, index, text, snapshot=False, incomplete=False):
        key = (index, role)
        message = self._blocks.get(key)
        if message is None:
            if not text:
                return
            message = self._append(role, text="", status="running")
            self._blocks[key] = message
        if snapshot:
            text = self.redact(text)
            if not incomplete or (text.strip() and not message["text"].startswith(text)):
                message["text"] = text
        else:
            message["text"] = self.redact(message["text"] + text)
        return message

    def _tool(self, key, name="", args=None):
        message = self._tools.get(key)
        if message is None:
            message = self._append("tool", tool_id=key, tool_name=name or "Инструмент",
                                   args={}, text="", result="", status="queued")
            self._tools[key] = message
        if name:
            message["tool_name"] = name
        if args is not None:
            # Redact serialized argument values as well as the human-readable details.
            safe_args = self.redact(json.dumps(args, ensure_ascii=False))
            try:
                message["args"] = json.loads(safe_args)
            except ValueError:
                message["args"] = {"details": safe_args}
        message["text"] = message["tool_name"] + "\n" + json.dumps(message["args"], ensure_ascii=False, indent=2)
        return message

    def event(self, event):
        kind = event.get("type")
        if kind == "message_start" and event.get("message", {}).get("role") == "assistant":
            self._blocks = {}
        elif kind == "message_update":
            delta = event.get("assistantMessageEvent", {})
            delta_type = delta.get("type", "")
            role = "thinking" if delta_type.startswith("thinking_") else "assistant"
            if delta_type in ("thinking_delta", "text_delta"):
                self._text(role, delta.get("contentIndex", 0), delta.get("delta", ""))
            elif delta_type in ("thinking_end", "text_end"):
                self._text(role, delta.get("contentIndex", 0), delta.get("content", ""), snapshot=True, incomplete=True)
        elif kind == "message_end" and event.get("message", {}).get("role") == "assistant":
            message = event["message"]
            status = {"aborted": "stopped", "error": "failed"}.get(message.get("stopReason"), "completed")
            incomplete = status != "completed"
            detail = self.redact(message.get("errorMessage") or "")
            content = message.get("content", [])
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            ordered = []
            for index, block in enumerate(content):
                block_type = block.get("type")
                row = None
                if block_type == "text":
                    row = self._text("assistant", index, block.get("text", ""), snapshot=True, incomplete=incomplete)
                elif block_type == "thinking":
                    row = self._text("thinking", index, block.get("thinking", ""), snapshot=True, incomplete=incomplete)
                elif block_type == "toolCall":
                    row = self._tool(block.get("id"), block.get("name"), block.get("arguments", {}))
                if row is not None:
                    ordered.append(row)
            if incomplete:
                included = {row["id"] for row in ordered}
                ordered.extend(row for row in self._blocks.values() if row["id"] not in included)
            if ordered:
                # The final snapshot also supplies blocks a provider may have omitted from deltas.
                owned = {row["id"] for row in self._blocks.values()} | {row["id"] for row in ordered}
                start = next(i for i, row in enumerate(self.messages) if row["id"] in owned)
                remainder = [row for row in self.messages if row["id"] not in owned]
                remainder[start:start] = ordered
                self.messages[:] = remainder
            for row in ordered:
                if row["role"] in ("assistant", "thinking"):
                    row["status"] = status
                    if incomplete and detail:
                        row["end_detail"] = detail
            if detail and status != "stopped":
                self._append("system", text=detail)
        elif kind == "tool_execution_start":
            message = self._tool(event.get("toolCallId"), event.get("toolName"), event.get("args", {}))
            message["status"] = "running"
        elif kind in ("tool_execution_update", "tool_execution_end"):
            message = self._tool(event.get("toolCallId"), event.get("toolName"))
            result = event.get("result", event.get("partialResult", {}))
            message["result"] = self.redact(message_text(result))[-16000:]
            if kind == "tool_execution_end":
                message["status"] = "failed" if event.get("isError") else "completed"

    def finish(self, status="completed", cause="", detail=""):
        active = {message["id"] for message in self._blocks.values()}
        for message in self.messages:
            previous = message.get("status")
            active_failure = ((cause or detail) and status in INCOMPLETE_STATUSES
                              and previous in INCOMPLETE_STATUSES and message["id"] in active)
            if previous in ("running", "queued") or active_failure:
                # agent_end may follow a provider failure with unexecuted partial tool calls.
                # Only tool_execution_end is evidence that a tool actually completed.
                message["status"] = "interrupted" if message.get("role") == "tool" and status in ("completed", "failed") else status
                if message.get("role") in ("assistant", "thinking") and status in INCOMPLETE_STATUSES:
                    if cause:
                        message["end_cause"] = cause
                    if detail and not message.get("end_detail"):
                        message["end_detail"] = self.redact(detail)
        self._blocks = {}


def restore_messages(source, redact):
    messages = []
    timeline = Timeline(messages, redact)
    for message in source:
        role = message.get("role")
        if role == "user":
            timeline._append("user", text=redact(message_text(message)))
        elif role == "assistant":
            timeline.event({"type": "message_start", "message": message})
            timeline.event({"type": "message_end", "message": message})
        elif role == "toolResult":
            timeline.event({"type": "tool_execution_end", "toolCallId": message.get("toolCallId"),
                            "toolName": message.get("toolName"), "result": message,
                            "isError": message.get("isError", False)})
    timeline.finish("interrupted")
    return messages


def keep_message_statuses(previous, restored):
    def keep(row):
        return (row.get("followup_status") or (row.get("role") == "user" and row.get("status") == "received")
                or (row.get("role") == "assistant" and row.get("status") in INCOMPLETE_STATUSES))

    if not any(map(keep, previous)):
        return restored
    old_anchors = [i for i, row in enumerate(previous) if row.get("role") in ("user", "assistant")]
    new_anchors = [i for i, row in enumerate(restored) if row.get("role") in ("user", "assistant")]

    def anchor(row):
        return (row["role"], row.get("text", ""))

    matcher = SequenceMatcher(
        None, [anchor(previous[i]) for i in old_anchors], [anchor(restored[i]) for i in new_anchors],
    )
    matching = {old_anchors[old + i]: new_anchors[new + i]
                for old, new, size in matcher.get_matching_blocks() for i in range(size)}
    insertions = {}
    pending = []
    for index, row in enumerate(previous):
        target = matching.get(index)
        if target is None:
            if keep(row):
                pending.append(row)
            continue
        if pending:
            insertions[target] = pending
            pending = []
        if keep(row):
            restored[target].update({key: row[key] for key in ("id", "status", "end_cause", "end_detail") if key in row})
    result = []
    for index, row in enumerate(restored):
        result.extend(insertions.get(index, ()))
        result.append(row)
    return result + pending
