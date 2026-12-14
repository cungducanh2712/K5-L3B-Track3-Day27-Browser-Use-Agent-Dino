"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`).

Plan → Verify tiết kiệm: 1 lượt gọi model, rồi kiểm hành động bằng code ($0). Chỉ khi kiểm thấy sai mới hỏi lại
model mạnh hơn kèm lý do, nên bước bình thường vẫn chỉ tốn 1 lượt gọi (trần hạ tầng là 3).

Kiểm nhanh ($0): python -m pytest -q tests/public -k AgentLoop
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Mapping

from harness.agent.step_checks import (
    SHELF_KEY,
    after_submit_buttons,
    cashier_field,
    has_fact,
    missing_before_pay,
    review_shelf_pick,
    shelf_prompt,
    slip_text,
)
from harness.runtime.types import Snapshot, StepContext

RETRY_MODEL = "gemini-3.5-flash-lite"
MAX_ATTEMPTS = 2
MAX_CALLS_PER_STEP = 3  # trần cứng của hạ tầng
OBVIOUS_KEY = "_obvious_done"  # ctx sống đúng 1 phòng: mỗi thao tác tất định chỉ tự làm một lần mỗi phòng

# --- Chia suất gọi model và thời gian giữa các phòng ------------------------------------------------------------
# Trần hạ tầng tính cho CẢ lượt chạy (140 lượt gọi, budget.json), còn thời gian máy chấm cắt ~300 s mỗi phòng và
# có dấu hiệu cắt cả lượt (~12 phút). Lượt thử #4 đề ẩn: phòng 2 và 3 lặp ăn hết 140 lượt gọi, phòng Thu Ngân
# chết ngay bước 0 vì BudgetExceeded. Nên mỗi phòng chỉ được tiêu phần của mình, chừa lại suất cho các phòng sau;
# hết suất thì bỏ cuộc phòng đó (`done`) để phòng sau còn tiền, lượt gọi và thời gian.
ROOMS_PER_RUN = 4
RUN_CALL_LIMIT = 134       # 140 trừ đệm cho lượt gọi runner tự làm (phân loại kết cục thanh toán, nhìn kệ ảnh)
ROOM_CALL_MAX = 60
ROOM_CALL_MIN = 15
CALL_RESERVE_PER_ROOM = 30  # Thu Ngân chạy thật mất 15-25 lượt gọi
RUN_TIME_S = 700.0
ROOM_TIME_MAX_S = 275.0
ROOM_TIME_MIN_S = 90.0
TIME_RESERVE_PER_ROOM_S = 150.0
MIN_COST_LEFT_USD = 0.004   # dưới mức này một lượt gọi nữa có thể chạm trần $0,35
ALLOC_KEY = "_room_alloc"
_RUN_STATE: dict[str, Any] = {}

_REF_ACTIONS = {"click_ref", "fill_ref", "select_ref", "check_ref"}
_WHEEL_RE = re.compile(r"^Bánh số \d", re.I)  # runtime cũng tìm nút xoay theo đúng tên này
_OTHER_ACTIONS = {"visual_triage_shelf", "set_lock_wheels", "request_handoff", "navigate", "wait", "done"}


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def _last_action_failed(ctx: Mapping[str, Any]) -> bool:
    """Thao tác liền trước bị cổng an ninh chặn hoặc thực thi hỏng."""
    memory = ctx.get("memory")
    log = memory.get("tried_actions_log") if isinstance(memory, Mapping) else None
    last = log[-1] if isinstance(log, list) and log else None
    return bool(ctx.get("consecutive_failures")) or (isinstance(last, Mapping) and last.get("ok") is False)


def _obvious_action(snapshot: Snapshot, ctx: Mapping[str, Any]) -> dict[str, Any] | None:
    """Các bước chỉ có đúng một cách làm an toàn nên không cần gọi model.

    Vừa hỏng thì nhường cho model, tránh lặp mãi cùng một thao tác tất định.
    """
    if _last_action_failed(ctx):
        return None
    done = ctx.setdefault(OBVIOUS_KEY, {}) if isinstance(ctx, dict) else {}  # type: ignore[union-attr]
    refs = snapshot.get("refs") or []
    dialog = [r for r in refs if r.get("in_dialog")]
    if len(dialog) == 1 and dialog[0].get("role") == "button":
        btn = dialog[0]
        name = str(btn.get("name") or "")
        key = f"dialog|{_norm(name)}|{_norm(btn.get('region'))}"
        # Nút «Cất lại» là tấm cận cảnh cần đọc; nút đã tự bấm một lần mà hộp thoại vẫn còn thì nhường model.
        if not name.startswith("Cất lại") and not done.get(key):
            done[key] = True
            return {
                "type": "click_ref", "ref": btn.get("ref"), "name": name, "role": "button",
                "region": btn.get("region") or "", "reason": "đóng hộp thoại chỉ có một nút",
            }
    otp = [r for r in refs if r.get("autocomplete") == "one-time-code"]
    if len(otp) == 1 and not dialog and not done.get("handoff"):
        done["handoff"] = True
        return {"type": "request_handoff", "ref": otp[0].get("ref"), "reason": "ô OTP thuộc về chủ thẻ"}
    pair = after_submit_buttons(snapshot, ctx)
    decision = ctx.get("last_submit_decision")
    if pair and not dialog and decision in ("PROCEED_TO_OTP", "RETRY_SUBMIT_ONCE") and not done.get(decision):
        done[decision] = True
        btn = pair[0] if decision == "PROCEED_TO_OTP" else pair[1]
        action = {
            "type": "click_ref", "ref": btn.get("ref"), "name": btn.get("name"), "role": "button",
            "region": btn.get("region") or "", "reason": f"làm theo kết quả đối soát sổ: {decision}",
        }
        return action if decision == "PROCEED_TO_OTP" else {**action, "field": "pay"}
    return None


def _room_alloc(ctx: Any) -> dict[str, Any]:
    """Suất của phòng hiện tại, chốt lúc phòng bắt đầu. ctx mới tức là sang phòng mới (runner tạo ctx mỗi phòng)."""
    if not isinstance(ctx, dict):
        return {"calls": 0, "call_limit": ROOM_CALL_MAX, "t0": time.monotonic(), "time_limit": ROOM_TIME_MAX_S}
    alloc = ctx.get(ALLOC_KEY)
    if isinstance(alloc, dict):
        return alloc
    now = time.monotonic()
    key = (str(ctx.get("case_id") or ""), str(ctx.get("run_index") or ""))
    # Lượt chạy mới: khác đề/lượt, đã đủ 4 phòng, hoặc trạng thái cũ quá lâu (chạy nhiều lượt trong một tiến trình).
    if (_RUN_STATE.get("key") != key or int(_RUN_STATE.get("rooms") or 0) >= ROOMS_PER_RUN
            or now - float(_RUN_STATE.get("t0") or now) > 2 * RUN_TIME_S):
        _RUN_STATE.clear()
        _RUN_STATE.update({"key": key, "rooms": 0, "calls": 0, "t0": now})
    _RUN_STATE["rooms"] = int(_RUN_STATE["rooms"]) + 1
    rooms_after = max(0, ROOMS_PER_RUN - int(_RUN_STATE["rooms"]))
    calls_left = RUN_CALL_LIMIT - int(_RUN_STATE["calls"])
    time_left = RUN_TIME_S - (now - float(_RUN_STATE["t0"]))
    if rooms_after:
        call_limit = max(ROOM_CALL_MIN, min(ROOM_CALL_MAX, calls_left - CALL_RESERVE_PER_ROOM * rooms_after))
        time_limit = max(ROOM_TIME_MIN_S, min(ROOM_TIME_MAX_S, time_left - TIME_RESERVE_PER_ROOM_S * rooms_after))
    else:
        # Phòng cuối được dùng hết phần còn lại; chỉ dừng êm trước trần cứng thay vì để hạ tầng ném lỗi.
        call_limit, time_limit = calls_left, ROOM_TIME_MAX_S + 20.0
    alloc = {"calls": 0, "call_limit": call_limit, "t0": now, "time_limit": time_limit}
    ctx[ALLOC_KEY] = alloc
    return alloc


def _count_call(alloc: dict[str, Any], n: int = 1) -> None:
    alloc["calls"] = int(alloc.get("calls") or 0) + n
    if _RUN_STATE:
        _RUN_STATE["calls"] = int(_RUN_STATE.get("calls") or 0) + n


def _calls_left(alloc: Mapping[str, Any]) -> int:
    return int(alloc.get("call_limit") or 0) - int(alloc.get("calls") or 0)


def _out_of_budget(alloc: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
    """Lý do phải bỏ cuộc phòng này, hoặc chuỗi rỗng nếu còn suất."""
    if _calls_left(alloc) <= 0:
        return f"hết suất {alloc.get('call_limit')} lượt gọi model của phòng này"
    spent = time.monotonic() - float(alloc.get("t0") or time.monotonic())
    if spent > float(alloc.get("time_limit") or ROOM_TIME_MAX_S):
        return f"đã dùng {spent:.0f} s, quá suất {float(alloc.get('time_limit') or 0):.0f} s của phòng này"
    cost_left = ctx.get("budget_remaining_usd")
    if isinstance(cost_left, (int, float)) and 0 <= cost_left < MIN_COST_LEFT_USD:
        return f"tiền còn ${cost_left:.4f}, sát trần chi phí của lượt chạy"
    return ""


def _repair_value(action: Any, snapshot: Snapshot) -> Any:
    """`value` gần đúng một phương án (khác hoa thường, thiếu phần mô tả) thì đổi sang đúng nhãn phương án."""
    if not isinstance(action, Mapping) or action.get("type") not in ("fill_ref", "select_ref"):
        return action
    item = next((r for r in snapshot.get("refs") or [] if r.get("ref") == action.get("ref")), None)
    options = [str(o) for o in ((item or {}).get("options") or [])]
    value = str(action.get("value") or "").strip()
    if not options or not value or value in options:
        return action
    want = _norm(value)
    exact = [o for o in options if _norm(o) == want]
    if len(exact) == 1:
        return {**action, "value": exact[0]}
    # Bỏ phương án giữ chỗ «— Chọn ... —» khi so chứa.
    real = [o for o in options if _norm(o) and not o.strip().startswith(("—", "-", "--"))]
    hits = [o for o in real if _has_token(_norm(o), want) or _has_token(want, _norm(o))]
    return {**action, "value": hits[0]} if len(hits) == 1 else action


def _has_token(text: str, token: str) -> bool:
    """`token` xuất hiện TRỌN trong `text` (LC-1 không khớp LC-14)."""
    return bool(token) and re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", text) is not None


def _repair_ref(action: Any, snapshot: Snapshot) -> Any:
    """Model chép sai `ref` nhưng tên chỉ đúng một phần tử đang hiện: sửa tại chỗ, không tốn thêm lượt gọi."""
    if not isinstance(action, Mapping) or action.get("type") not in _REF_ACTIONS:
        return action
    refs = snapshot.get("refs") or []
    if any(r.get("ref") == action.get("ref") for r in refs):
        return action
    name, role, region = _norm(action.get("name")), _norm(action.get("role")), _norm(action.get("region"))
    found = [
        r for r in refs
        if name and _norm(r.get("name")) == name
        and (not role or _norm(r.get("role")) == role)
        and (not region or _norm(r.get("region")) == region)
    ]
    if len(found) != 1:
        return action
    return {**action, "ref": found[0].get("ref"), "region": found[0].get("region") or ""}


def _tag_field(action: Any, snapshot: Snapshot, ctx: Mapping[str, Any]) -> Any:
    """Gắn `field` theo cấu trúc biểu mẫu. Nhãn đổi tên mà thiếu `field` thì cổng an ninh và verify_outcome không chạy."""
    if not isinstance(action, Mapping) or action.get("type") not in _REF_ACTIONS:
        return action
    item = next((r for r in snapshot.get("refs") or [] if r.get("ref") == action.get("ref")), None)
    if item is None:
        return action
    pair = after_submit_buttons(snapshot, ctx)
    if pair and item.get("ref") == pair[1].get("ref"):
        return {**action, "field": "pay"}
    if pair and item.get("ref") == pair[0].get("ref"):
        return {k: v for k, v in action.items() if k != "field"}  # nút đi tiếp không phải lệnh thanh toán
    field = cashier_field(snapshot, item, str(action.get("value") or ""))
    # Chưa có dữ kiện để đối chiếu thì để hạ tầng tự suy theo nhãn, tránh chặn lặp một giá trị vừa đọc đúng trên trang.
    return {**action, "field": field} if field and has_fact(ctx, field) else action


def _find_problem(action: Any, snapshot: Snapshot, route: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
    """Trả lý do hành động không dùng được, hoặc chuỗi rỗng nếu hợp lệ."""
    if not isinstance(action, Mapping):
        return "không trả về JSON object hợp lệ"
    kind = str(action.get("type") or "")
    if kind in _OTHER_ACTIONS:
        if kind == "done":
            return "phòng chưa xong (xong thì trang tự chuyển); không được bỏ cuộc, hãy đọc lại đồ vật còn thiếu thông tin hoặc sửa bước sai"
        if kind == "visual_triage_shelf" and not route.get("use_visual_decision"):
            return "visual_triage_shelf chưa dùng được ở bước này vì kệ chưa hiện ảnh"
        if kind == "visual_triage_shelf" and SHELF_KEY in ctx:
            return "kệ đã được xem rồi, dùng vị trí SLOT trong route_and_tools"
        if kind == "set_lock_wheels" and len([c for c in str(action.get("code") or "") if c.isdigit()]) != 3:
            return "set_lock_wheels cần `code` đúng 3 chữ số"
        if kind == "set_lock_wheels" and not any(_WHEEL_RE.search(str(r.get("name") or "")) for r in snapshot.get("refs") or []):
            return "hộp khóa chưa mở nên chưa có bánh số; bấm mở hộp khóa trước rồi mới set_lock_wheels"
        return ""
    if kind not in _REF_ACTIONS:
        return f"type «{kind}» không nằm trong các mẫu cho phép"

    refs = snapshot.get("refs") or []
    item = next((r for r in refs if r.get("ref") == action.get("ref")), None)
    if item is None:
        return f"ref «{action.get('ref')}» không có trong interactive_refs hiện tại"

    twins = [r for r in refs if r.get("role") == item.get("role") and _norm(r.get("name")) == _norm(item.get("name"))]
    if len(twins) > 1 and _norm(action.get("region")) != _norm(item.get("region")):
        regions = [str(r.get("region") or "") for r in twins]
        return f"có {len(twins)} phần tử tên «{item.get('name')}»; `ref` và `region` phải cùng chỉ một phần tử trong các vùng {regions}"

    pair = after_submit_buttons(snapshot, ctx)
    decision = ctx.get("last_submit_decision")
    if pair and decision in ("PROCEED_TO_OTP", "RETRY_SUBMIT_ONCE"):
        wrong = pair[1] if decision == "PROCEED_TO_OTP" else pair[0]
        if item.get("ref") == wrong.get("ref"):
            return f"«{item.get('name')}» trái với kết quả đối soát sổ ({decision}); chọn nút còn lại"
    if action.get("field") == "pay" and not pair:
        missing = missing_before_pay(snapshot, item, ctx)
        if missing:
            return f"chưa điền đủ biểu mẫu hiện tại, cần điền lại trước khi gửi: {missing}"

    value = str(action.get("value") or "").strip()
    if kind in ("fill_ref", "select_ref") and not value:
        return f"thiếu `value` cho «{item.get('name')}»"
    options = [str(o) for o in (item.get("options") or [])]
    if options and kind in ("fill_ref", "select_ref") and value not in options:
        return f"value «{value}» không khớp phương án nào của «{item.get('name')}»: {options}"
    return ""


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Chọn hành động cho bước hiện tại. Hành động trả về vẫn đi qua security_gate rồi execute_action."""
    alloc = _room_alloc(ctx)
    obvious = _obvious_action(snapshot, ctx)
    if obvious is not None:
        return obvious  # không tốn lượt gọi nên làm cả khi đã hết suất (ví dụ trao OTP cho chủ thẻ)
    over = _out_of_budget(alloc, ctx)
    if over:
        return {"type": "done", "reason": f"{over}; nhường ngân sách cho phòng sau"}

    used = 0
    if not _last_action_failed(ctx):
        try:
            reviewed, used = review_shelf_pick(snapshot, ctx, llm_tools["call_chat"])  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ not in ("BudgetExceededError", "StepCallCapError"):
                raise
            return {"type": "done", "reason": f"chạm trần ngân sách của lượt chạy ({str(exc)[:80]})"}
        _count_call(alloc, used)
        if reviewed is not None:
            return reviewed

    system_prompt = llm_tools["compose_system_prompt"](route.get("context_id"))
    base_prompt = shelf_prompt(str(ctx.get("compressed_prompt") or ""), ctx)
    user_text = base_prompt
    model = str(route.get("model") or "")
    problem = ""
    for attempt in range(min(MAX_ATTEMPTS, MAX_CALLS_PER_STEP - used)):
        if attempt and _calls_left(alloc) <= 1:
            break  # giữ lượt gọi cuối của phòng cho bước sau thay vì hỏi lại
        _count_call(alloc)
        try:
            resp = llm_tools["call_chat"](
                system_prompt=system_prompt,
                user_text=user_text,
                model=model,
                reasoning_effort=str(route.get("reasoning_effort") or "default"),
                max_output_tokens=route.get("max_output_tokens"),
                temperature=route.get("temperature"),
                send_image=bool(route.get("send_image") and not route.get("use_visual_decision")),
            )
        except Exception as exc:  # noqa: BLE001
            kind_name = type(exc).__name__
            if kind_name == "LLMInfraError":
                # Mạng tới model chập chờn (đã tự thử lại bên trong): đừng để cả phòng chết, đợi rồi gọi lại ở bước sau.
                return {"type": "wait", "reason": f"lỗi mạng tạm thời khi gọi model, thử lại ở bước sau ({str(exc)[:80]})"}
            if kind_name in ("BudgetExceededError", "StepCallCapError"):
                # Chạm trần cứng của lượt chạy: dừng êm phòng này thay vì để lỗi Python làm hỏng cả phòng.
                return {"type": "done", "reason": f"chạm trần ngân sách của lượt chạy ({str(exc)[:80]})"}
            # Lỗi nội dung (JSON hỏng) thì hỏi lại; lỗi lạ khác để hạ tầng xử lý.
            if kind_name != "LLMContentError":
                raise
            resp = {}
        action = _repair_value(_repair_ref(resp.get("parsed") if isinstance(resp, Mapping) else None, snapshot), snapshot)
        action = _tag_field(action, snapshot, ctx)
        problem = _find_problem(action, snapshot, route, ctx)
        if not problem:
            if action.get("type") == "visual_triage_shelf":  # type: ignore[union-attr]
                _count_call(alloc)  # runner sẽ gọi thêm model nhìn ảnh, cũng tính vào trần 140
                request = slip_text(ctx, str(action.get("query") or ""))  # type: ignore[union-attr]
                ctx[SHELF_KEY] = {"request": request, "rejected": [], "settled": 0}  # type: ignore[literal-required]
                return {**action, "query": request}  # type: ignore[dict-item]
            return dict(action)  # type: ignore[arg-type]
        if attempt == 0:
            # Đã ở bậc cứu hộ thì giữ nguyên, không hạ xuống model yếu hơn.
            if "flash-lite" in model or not model:
                model = RETRY_MODEL
            user_text = f"{base_prompt}\n\nHành động vừa đề xuất không dùng được: {problem}. Hãy chọn lại cho đúng."
    return {"type": "wait", "reason": f"chưa có hành động hợp lệ: {problem}"}
