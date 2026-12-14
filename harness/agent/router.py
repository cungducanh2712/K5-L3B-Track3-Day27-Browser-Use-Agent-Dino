"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`).

Mọi quyết định dựa trên dấu hiệu WAI-ARIA của snapshot và trạng thái lỗi trong ctx, không dựa vào số màn hay số bước.

Kiểm nhanh ($0): python -m pytest -q tests/public -k Router
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping

from harness.runtime.models_catalog import cheapest_chat_model
from harness.runtime.types import ModelRoute, RefItem, Snapshot, StepContext

# Bậc model theo rủi ro của bước. Bậc rẻ nhất lấy từ cheapest_chat_model().
MODEL_FORM = "gemini-3.1-flash-lite"      # điền biểu mẫu đơn giản, ghép mã khóa
MODEL_CAREFUL = "gemini-3.5-flash-lite"   # quy chế, thu ngân, cảnh báo, bàn giao OTP
MODEL_RESCUE = "gemini-3.8-flash"         # gỡ kẹt khi lỗi lặp lại

# Tên khối phải khớp tiêu đề `## [CONTEXT: <tên>]` trong harness/SKILL.md.
CTX_LOGIN, CTX_SHELF, CTX_CHAMBER, CTX_CASHIER = "tien_sanh", "muc_luc", "khi_ap", "thu_ngan"

MIN_SHELF_IMAGES = 4
STUCK_FAILURES = 2          # số lần hỏng/bị chặn liền nhau thì nâng bậc
STUCK_REPEATS = 3           # số lần lặp y hệt một thao tác thì coi là kẹt
MIN_RESCUE_BUDGET_USD = 0.08
MAX_RESCUE_PER_ROOM = 3     # chặn trần gọi gemini-3.8-flash mỗi phòng để tránh đốt ngân sách khi kẹt

# Từ khóa dự phòng khi trang chưa mở biểu mẫu nào (đã bỏ dấu, chữ thường).
_KEYWORDS: dict[str, str] = {
    CTX_LOGIN: r"kiem the|xac thuc the|dang nhap|quet the|the ban doc|ma ban doc|phieu hen",
    CTX_SHELF: r"ngan the|muc luc|\bden\b|to dan|loi dan|hop khoa|o khoa|banh so|gia trung bay|ke sach|ke trung bay|niem phong|khoa so",
    CTX_CHAMBER: r"ho so|quy che|quy dinh|khi ap|tram dieu khien|bao quan|bao goi|am ke|nhiet ke|tu kinh|ngan tu|khoang tu",
    CTX_CASHIER: r"thu ngan|khay vi|the vi|so giao dich|dat coc|nop coc|ky quy|bien lai|thanh toan|thu huong",
}
# Cửa luôn nhắc tên phòng KẾ TIẾP nên không được dùng để nhận diện phòng hiện tại.
_DOOR_RE = re.compile(r"^(?:cua|cong|loi)\b|\((?:dang khoa|khoa tu)")


def _fold(text: Any) -> str:
    """Bỏ dấu, chữ thường, gộp khoảng trắng."""
    s = unicodedata.normalize("NFD", str(text or "").replace("đ", "d").replace("Đ", "D"))
    return " ".join("".join(c for c in s if not unicodedata.combining(c)).casefold().split())


def _is_visual_shelf(refs: list[RefItem]) -> bool:
    """Kệ ảnh mù chữ: nhiều ảnh mà tên chỉ khác nhau ở con số (vd. «... vị trí 1..6»)."""
    names = [_fold(r.get("name")) for r in refs if r.get("role") == "img"]
    if len(names) < MIN_SHELF_IMAGES:
        return False
    stems = {re.sub(r"\d+", "#", n) for n in names}
    return len(stems) <= len(names) // 2


def _detect_context(refs: list[RefItem], shelf: bool) -> str | None:
    """Nhận diện khu vực: cấu trúc biểu mẫu trước, từ khóa trên đồ vật sau. None = nạp trọn SKILL.md."""
    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        return CTX_CASHIER
    if any(r.get("input_type") == "password" for r in refs):
        return CTX_LOGIN
    if shelf:
        return CTX_SHELF

    scores = dict.fromkeys(_KEYWORDS, 0)
    for r in refs:
        name = _fold(r.get("name"))
        if _DOOR_RE.search(name):
            continue
        for ctx_id, pattern in _KEYWORDS.items():
            if re.search(pattern, name):
                scores[ctx_id] += 1
    best = max(scores.values())
    winners = [c for c, s in scores.items() if s == best]
    return winners[0] if best > 0 and len(winners) == 1 else None


def _is_stuck(ctx: Mapping[str, Any]) -> bool:
    """Kẹt = lỗi thực thi lặp, bị cổng an ninh chặn lặp, hoặc lặp y hệt một thao tác.

    `consecutive_failures` không tăng khi bị cổng chặn, nên phải đọc thêm nhật ký hành động.
    """
    try:
        consec = int(ctx.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        consec = 0
    if ctx.get("weak_requested_upgrade") or consec >= STUCK_FAILURES:
        return True
    memory = ctx.get("memory")
    log = memory.get("tried_actions_log") if isinstance(memory, Mapping) else None
    entries = [e for e in (log if isinstance(log, list) else []) if isinstance(e, Mapping)]

    tail = entries[-STUCK_FAILURES:]
    if len(tail) == STUCK_FAILURES and all(e.get("ok") is False for e in tail):
        return True
    # Xoay bánh số là thao tác lặp hợp lệ nên không tính.
    tail = entries[-STUCK_REPEATS:]
    prints = {str(e.get("fingerprint") or "") for e in tail}
    return len(tail) == STUCK_REPEATS and len(prints) == 1 and "banh so" not in _fold(next(iter(prints)))


def _route(
    model: str,
    effort: str,
    max_tokens: int,
    context_id: str | None,
    subgoal: str,
    reason: str,
    *,
    vision: bool = False,
) -> ModelRoute:
    return {
        "model": model,
        "reasoning_effort": effort,
        "max_output_tokens": max_tokens,
        "temperature": 0.0,
        "send_image": False,  # gemini-decision-1 tự nhận 6 ảnh gốc, model chat không cần ảnh chụp
        "use_visual_decision": vision,
        "context_id": context_id,
        "subgoal": subgoal,
        "reason": reason,
    }


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model, khối `context_id` và cờ thị giác cho bước hiện tại."""
    refs = list(snapshot.get("refs") or [])
    shelf = _is_visual_shelf(refs)
    context_id = _detect_context(refs, shelf)
    roles = {r.get("role") for r in refs}
    has_form = bool(roles & {"textbox", "combobox", "checkbox"})
    has_otp = any(r.get("autocomplete") == "one-time-code" for r in refs)
    has_warning = bool(snapshot.get("alerts")) or any(r.get("aria_invalid") for r in refs)

    # Bàn giao OTP là bước cố định, không cần model cứu hộ kể cả khi vừa có lỗi.
    if has_otp:
        return _route(MODEL_CAREFUL, "low", 1500, context_id, "bàn giao ô OTP cho chủ thẻ", "có ô one-time-code")

    budget = ctx.get("budget_remaining_usd")
    try:
        can_rescue = budget is None or float(budget) >= MIN_RESCUE_BUDGET_USD
    except (TypeError, ValueError):
        can_rescue = True
    try:
        rescue_calls = int(ctx.get("_rescue_calls") or 0)
    except (TypeError, ValueError):
        rescue_calls = 0

    if _is_stuck(ctx):
        if can_rescue and rescue_calls < MAX_RESCUE_PER_ROOM:
            if isinstance(ctx, dict):
                ctx["_rescue_calls"] = rescue_calls + 1  # type: ignore[typeddict-unknown-key]
            # Khi kẹt lặp, nạp trọn SKILL.md (context_id=None) phòng trường hợp nhận nhầm khối khu vực.
            return _route(
                MODEL_RESCUE, "low", 2500, None if rescue_calls >= 1 else context_id,
                "tìm nguyên nhân bị kẹt và đổi cách làm", "lỗi hoặc thao tác lặp lại", vision=shelf,
            )
        return _route(
            MODEL_CAREFUL, "medium", 2000, None,
            "đổi hướng xử lý sau khi hết suất cứu hộ", "đã chạm trần gọi model cứu hộ trong phòng", vision=shelf,
        )

    if has_warning:
        return _route(
            MODEL_CAREFUL, "medium", 3000, context_id,
            "đọc cảnh báo rồi xử lý đúng nguyên nhân", "trang có alert hoặc trường aria-invalid", vision=shelf,
        )

    if shelf:
        return _route(
            MODEL_FORM, "low", 1500, context_id,
            "xác định đúng vật phẩm rồi mở khóa", "kệ ảnh không có mô tả chữ", vision=True,
        )

    if has_form and context_id == CTX_LOGIN:
        return _route(MODEL_FORM, "low", 1500, context_id, "điền đúng ô theo nhãn", "biểu mẫu đăng nhập")

    if has_form:
        return _route(
            MODEL_CAREFUL, "low", 2000, context_id,
            "đối chiếu dữ kiện rồi điền biểu mẫu", "biểu mẫu nhiều ràng buộc",
        )

    if context_id is None:
        return _route(MODEL_FORM, "low", 1500, None, "nhận diện khu vực", "chưa rõ khu vực nên nạp trọn SKILL.md")

    # Không dùng bậc rẻ nhất (gemini-2.5-flash-lite): đo trên 147 lần gọi, trễ trung vị 4,9 s, có lần 97 s và lỗi
    # mạng làm chết cả phòng; gemini-3.1-flash-lite trễ ~2,4 s. Máy chấm giới hạn ~300 s/phòng nên ưu tiên tốc độ.
    return _route(
        MODEL_FORM, "low", 1500, context_id,
        "mở và đọc đồ vật còn thiếu thông tin", "bước đọc nhãn, rủi ro thấp",
    )
