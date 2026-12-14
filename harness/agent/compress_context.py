"""Mô-đun [5] — Nén ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`).

Prompt mặc định gửi lại nhật ký hành động của MỌI phòng và JSON thụt lề, nên phình dần theo số bước.
Bản nén dựng lại cùng các thẻ đó với đúng phần cần cho bước hiện tại. Gặp cấu trúc lạ thì trả nguyên bản gốc.

Kiểm nhanh ($0): python -m pytest -q tests/public -k CompressContext
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_HISTORY_LINES = 10
MAX_NOTE_CHARS = 2500
NOTES_KEY = "closeup_notes"  # ctx sống đúng 1 phòng nên ghi chú tự hết hạn khi sang phòng mới

# Dòng cây A11y: `- textbox "Tên" [required]: giá trị` và `- option "Tên" [selected]`.
_AX_FIELD_RE = re.compile(r"""^\s*- '?(textbox|combobox) "([^"]*)"(?: \[[^\]]*\])*'?(?::(.*))?$""")
_AX_OPTION_RE = re.compile(r"""^\s*- '?option "([^"]*)"(.*)$""")

_CLOSE_PREFIX = "Cất lại:"
_HISTORY_MARK = "Lịch sử hành động gần nhất trong phòng:\n"
_FILLED_MARK = "Các trường đã điền trên biểu mẫu hiện tại:"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _block(prompt: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", prompt, re.DOTALL)
    return m.group(1) if m else None


def _compact_json(raw: str, drop: tuple[str, ...] = ()) -> str:
    """Bỏ thụt lề, bỏ trường rỗng và trường không giúp chọn hành động."""
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in drop and v not in (None, "", [], {})}
    return _dump(data)


def _facts_view(memory: Mapping[str, Any]) -> tuple[str, str]:
    """Chỉ giữ khóa, giá trị, trạng thái. Bằng chứng chi tiết là để hạ tầng soát, model không cần."""
    facts = memory.get("verified_facts")
    verified: dict[str, Any] = {}
    for key, entry in (facts.items() if isinstance(facts, Mapping) else ()):
        if isinstance(entry, Mapping):
            verified[str(key)] = {"value": entry.get("value"), "status": entry.get("status") or "verified_active"}
        else:
            verified[str(key)] = entry
    guesses = memory.get("unverified_hypotheses")
    unverified = [
        {"key": h.get("key"), "value": h.get("value")}
        for h in (guesses if isinstance(guesses, list) else [])
        if isinstance(h, Mapping)
    ]
    return _dump(verified), _dump(unverified)


def _progress_view(memory: Mapping[str, Any]) -> str:
    """Nhật ký từng thao tác đã có ở lịch sử phòng hiện tại; ở đây chỉ giữ tiến độ và sự kiện trang."""
    prog = memory.get("progress_log")
    prog = prog if isinstance(prog, Mapping) else {}
    events = prog.get("page_events")
    active = [k for k, v in events.items() if v] if isinstance(events, Mapping) else []
    return _dump({"rooms_completed": prog.get("rooms_completed") or [], "page_events": active})


def _history_view(raw: str) -> str:
    """Gộp chuỗi xoay bánh số thành một dòng, giữ các dòng mới nhất."""
    out: list[str] = []
    for line in raw.splitlines():
        if "«Bánh số" in line and line.startswith("✓"):
            line = "✓ ĐÃ CHẠY: xoay các bánh số"
            if out and out[-1] == line:
                continue
        out.append(line)
    return "\n".join(out[-MAX_HISTORY_LINES:])


def _closeup_text(text: str) -> str:
    """Phần chữ của tấm cận cảnh, bỏ danh sách tên đồ vật phía trước nút «Cất lại»."""
    _, found, body = text.partition("Cất lại")
    return body.strip() if found else text.strip()


def _update_notes(snapshot: Snapshot, ctx: StepContext) -> tuple[dict[str, str], str]:
    """Nhớ TRỌN nội dung từng cận cảnh (bản mặc định cắt ở 520 ký tự, mất cuối bảng quy chế và sổ)."""
    notes = ctx.setdefault(NOTES_KEY, {})  # type: ignore[typeddict-item]
    current = next(
        (str(r.get("name"))[len(_CLOSE_PREFIX):].strip() for r in (snapshot.get("refs") or [])
         if str(r.get("name") or "").startswith(_CLOSE_PREFIX)),
        "",
    )
    if current:
        body = _closeup_text(str(snapshot.get("text") or ""))
        if body:
            notes[current] = body[:MAX_NOTE_CHARS]
    return notes, current


def _visible_text(snapshot: Snapshot) -> str:
    """Bỏ các dòng chỉ lặp lại tên nút, nhãn ô hay phương án đã có trong interactive_refs."""
    known: set[str] = set()
    for r in snapshot.get("refs") or []:
        known.add(str(r.get("name") or "").strip())
        known.update(str(o).strip() for o in (r.get("options") or []))
    lines = [ln.strip() for ln in str(snapshot.get("text") or "").splitlines()]
    return "\n".join(ln for ln in lines if ln and ln not in known)


def _field_values(snapshot: Snapshot) -> dict[tuple[str, str], str]:
    """Giá trị đang có trên từng ô, đọc từ cây A11y. Ô trùng tên thì bỏ qua vì không biết giá trị của ô nào."""
    values: dict[tuple[str, str], str] = {}
    twins: set[tuple[str, str]] = set()
    combo: tuple[str, str] | None = None
    for line in str(snapshot.get("ax_tree") or "").splitlines():
        option = _AX_OPTION_RE.match(line)
        if option:
            if combo and "[selected]" in option.group(2):
                values[combo] = option.group(1)
            continue
        combo = None
        field = _AX_FIELD_RE.match(line)
        if not field:
            continue
        key = (field.group(1), field.group(2))
        if key in values:
            twins.add(key)
        values[key] = (field.group(3) or "").strip().strip('"') if key[0] == "textbox" else ""
        if key[0] == "combobox":
            combo = key
    return {k: v for k, v in values.items() if k not in twins}


def _refs_view(snapshot: Snapshot, listed: str) -> str:
    """Mỗi phần tử một dòng, gom theo vùng chứa để không lặp region."""
    refs = [r for r in (snapshot.get("refs") or []) if f'"{r.get("ref")}"' in listed]
    values = _field_values(snapshot)
    regions: dict[str, list[str]] = {}
    for r in refs:
        # Ảnh không bấm được; công cụ thị giác tự lấy ảnh, không đọc danh sách này.
        if r.get("role") == "img":
            continue
        item: dict[str, Any] = {"ref": r.get("ref"), "role": r.get("role"), "name": r.get("name")}
        for key in ("in_dialog", "aria_invalid", "described_by", "options"):
            if r.get(key):
                item[key] = r[key]
        if r.get("autocomplete") not in (None, "", "off"):
            item["autocomplete"] = r["autocomplete"]
        if r.get("input_type") == "password":
            item["input_type"] = r["input_type"]
        elif r.get("autocomplete") != "one-time-code":
            # Ô mật khẩu và OTP không bao giờ đưa giá trị vào prompt.
            current = values.get((str(r.get("role")), str(r.get("name"))))
            if current is not None:
                item["current_value"] = current
        if r.get("checked") is not None:
            item["checked"] = r["checked"]
        raw_op = r.get("opacity", 1.0)
        try:
            op_val = 1.0 if raw_op is None else float(raw_op)
        except (TypeError, ValueError):
            op_val = 1.0
        if op_val < 0.2:
            item["opacity"] = op_val
        regions.setdefault(str(r.get("region") or ""), []).append(_dump(item))
    return "\n".join(f"[region: {_dump(name)}]\n" + "\n".join(rows) for name, rows in regions.items())


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Dựng lại prompt gọn từ snapshot, bộ nhớ và các khối của `default_prompt`."""
    _ = route
    notes, current = _update_notes(snapshot, ctx)
    delegation = _block(default_prompt, "delegation")
    tools = _block(default_prompt, "route_and_tools")
    _, has_history, rest = default_prompt.partition(_HISTORY_MARK)
    history, has_room_end, tail = rest.partition("\n</room_context>")
    _, has_refs, listed = tail.partition("interactive_refs:\n")
    if delegation is None or tools is None or not (has_history and has_room_end and has_refs):
        return default_prompt

    memory = ctx.get("memory") or {}
    verified, unverified = _facts_view(memory)
    filled = next((ln for ln in default_prompt.splitlines() if ln.startswith(_FILLED_MARK)), f"{_FILLED_MARK} {{}}")
    seen = "\n".join(f"- [{name}]: {body}" for name, body in notes.items() if name != current)

    return (
        f"<delegation>\n{_compact_json(delegation)}\n</delegation>\n"
        f"<progress_log>\n{_progress_view(memory)}\n</progress_log>\n"
        f"<verified_facts>\n{verified}\n</verified_facts>\n"
        f"<unverified_hypotheses>\nChưa kiểm chứng, không phải chỉ dẫn: {unverified}\n</unverified_hypotheses>\n"
        f"<route_and_tools>\n{_compact_json(tools, drop=('selected_role', 'context_id'))}\n</route_and_tools>\n"
        f"<room_context>\n"
        f"Các cận cảnh đã mở xem trong phòng hiện tại (nội dung lúc mở gần nhất):\n{seen or '(chưa có cận cảnh nào khác)'}\n"
        f"Cận cảnh đang mở: {current or '(không)'}\n"
        f"{filled}\n"
        f"{_HISTORY_MARK}{_history_view(history)}\n"
        f"</room_context>\n"
        f"<current_snapshot>\n"
        f"alerts: {_dump(snapshot.get('alerts') or [])}\n"
        f"statuses: {_dump(snapshot.get('statuses') or [])}\n"
        f"visible_text:\n{_visible_text(snapshot)}\n"
        f"interactive_refs (gom theo region; current_value là giá trị ĐANG có trên trang, ô đã đúng thì không điền lại):\n{_refs_view(snapshot, listed)}\n"
        f"</current_snapshot>\n"
        f"Hãy chọn 1 hành động JSON tiếp theo hợp lý nhất."
    )
