"""Phép kiểm tất định dùng trong `agent_loop.py`: nhận diện quầy thu ngân theo CẤU TRÚC và soi lại ảnh vật phẩm đã chọn.

Nhãn và tên nút có thể đổi giữa các phiên, nên ở đây dựa vào loại ô, dạng giá trị và vùng chứa, không dựa vào một câu chữ cố định.
Không import mô-đun anh em.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

_STAMP_RE = re.compile(r"^[A-Z]{2,4}-\d{2,3}(?![\w-])")  # nhãn có thể kèm mô tả: «LC-89 · Thơ»
_AMOUNT_RE = re.compile(r"^\d[\d.,\s]*(?:đ|vnd)?$", re.I)
_CLOSE_RE = re.compile(r"^Cất lại", re.I)
_RETRY_RE = re.compile(r"\b(?:lại|chưa)\b", re.I)
_PROCEED_RE = re.compile(r"\b(?:otp|đi tiếp|tiếp tục|xác thực)\b", re.I)
_FORM_FIELDS = ("artifact_stamp", "receiver", "amount", "wallet_source", "return_pledge")
_FACT_HINT = {"artifact_stamp": "stamp", "receiver": "receiver", "amount": "amount"}

SHELF_KEY = "shelf_check"  # ctx sống đúng 1 phòng nên kết quả soi ảnh tự hết hạn
DESCRIBE_MODEL, COMPARE_MODEL = "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"
DESCRIBE_PROMPT = (
    "Ảnh chụp màn hình có một khung đang mở, bên trong bên trái là ảnh cận cảnh lớn của MỘT vật phẩm, có thể bị một bảng chữ che một góc. "
    "Tả khách quan đúng những gì thấy trên vật phẩm đó; bỏ qua mặt bàn, nền phòng và mọi chữ. Trả đúng 1 JSON: "
    '{"loai": "<vật gì>", "mau": "<màu chính của bìa hoặc thân>", "bieu_tuong": "<hình chính giữa>", "dau_niem_phong": "<có hay không, màu>", '
    '"bang_quan": "<có băng quấn chéo hay không, màu>", "hu_hai": "<cháy, rách hay nguyên vẹn>"}.'
)
COMPARE_PROMPT = (
    "So bản tả một vật phẩm với lời nhắn tả vật cần lấy. Chỉ xét màu, biểu tượng, dấu niêm phong, băng quấn và hư hại; "
    "chấp nhận cách gọi khác của cùng một đặc điểm; bỏ qua vị trí đặt, chi tiết phụ và điều mà bản tả không nhắc tới. "
    "Băng quấn cảnh báo nghĩa là vật đã bị hủy hoặc thu hồi. "
    'Trả đúng 1 JSON: {"mismatch": ["<mỗi đặc điểm trái nhau một mục>"], "match": true|false}.'
)


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split()).casefold()


def _refs(snapshot: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]


# ----------------------------------------------------------------------------- biểu mẫu thu ngân
def _has_stamp_options(item: Mapping[str, Any]) -> bool:
    return item.get("role") == "combobox" and sum(bool(_STAMP_RE.match(str(o).strip())) for o in item.get("options") or []) >= 2


def cashier_field(snapshot: Mapping[str, Any], item: Mapping[str, Any], value: str = "") -> str:
    """Tên trường của phần tử trong biểu mẫu cọc (vùng có ô chọn mã tem), hoặc chuỗi rỗng nếu không thuộc biểu mẫu đó."""
    region = _norm(item.get("region"))
    peers = [r for r in _refs(snapshot) if _norm(r.get("region")) == region]
    if not any(_has_stamp_options(r) for r in peers):
        return ""
    role = item.get("role")
    if role == "combobox":
        return "artifact_stamp" if _has_stamp_options(item) else "wallet_source"
    if role == "checkbox":
        return "return_pledge"
    if role == "textbox" and value:
        return "amount" if _AMOUNT_RE.match(value.strip()) else "receiver"
    if role == "button" and not _CLOSE_RE.match(str(item.get("name") or "")):
        return "pay"
    return ""


def has_fact(ctx: Mapping[str, Any], field: str) -> bool:
    """Bộ nhớ đã có dữ kiện kiểm chứng để cổng an ninh đối chiếu trường này hay chưa."""
    memory = ctx.get("memory")
    facts = memory.get("verified_facts") if isinstance(memory, Mapping) else None
    hint = _FACT_HINT.get(field)
    return hint is None or any(hint in str(k) for k in (facts if isinstance(facts, Mapping) else ()))


def missing_before_pay(snapshot: Mapping[str, Any], item: Mapping[str, Any], ctx: Mapping[str, Any]) -> list[str]:
    """Nhãn các ô chọn và ô tích của biểu mẫu cọc chưa được điền kể từ lần dựng form gần nhất."""
    filled = ctx.get("form_values")
    filled = filled if isinstance(filled, Mapping) else {}
    region = _norm(item.get("region"))
    peers = [r for r in _refs(snapshot) if _norm(r.get("region")) == region]
    missing = [
        str(r.get("name")) for r in peers
        if r.get("role") in ("combobox", "checkbox") and r.get("checked") is not True
        and not str(filled.get(cashier_field(snapshot, r)) or "").strip()
    ]
    boxes = [str(r.get("name")) for r in peers if r.get("role") == "textbox"]
    done = [f for f in ("receiver", "amount") if str(filled.get(f) or "").strip()]
    return missing + (boxes if len(boxes) > len(done) else [])


# ----------------------------------------------------------------------------- hai nút sau khi gửi cọc
def after_submit_buttons(snapshot: Mapping[str, Any], ctx: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]] | None:
    """(nút đi tiếp, nút gửi lại) trong khung cảnh báo sau khi gửi cọc; None nếu không chắc nút nào là nút nào."""
    if not ctx.get("submit_count"):
        return None
    alerts = {_norm(a) for a in snapshot.get("alerts") or []}
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for r in _refs(snapshot):
        if _norm(r.get("region")) in alerts:
            groups.setdefault(_norm(r.get("region")), []).append(r)
    pairs = [g for g in groups.values() if len(g) == 2 and all(r.get("role") == "button" for r in g)]
    if len(pairs) != 1:
        return None
    a, b = pairs[0]
    for pattern, first_is_retry in ((_RETRY_RE, True), (_PROCEED_RE, False)):
        hit_a, hit_b = (bool(pattern.search(str(r.get("name") or ""))) for r in (a, b))
        if hit_a != hit_b:
            return (b, a) if hit_a == first_is_retry else (a, b)
    return None


# ----------------------------------------------------------------------------- kệ ảnh
def slip_text(ctx: Mapping[str, Any], query: str) -> str:
    """Nguyên văn tờ dặn: ghi chú cận cảnh chứa phần lớn số từ trong `query`. Model hay tóm tắt và làm rơi điều kiện loại trừ."""
    words = set(re.findall(r"\w+", query.casefold()))
    notes = ctx.get("closeup_notes")
    best, score = "", 0.0
    for body in (notes.values() if isinstance(notes, Mapping) else ()):
        hit = len(words & set(re.findall(r"\w+", str(body).casefold()))) / max(1, len(words))
        if hit > score:
            best, score = str(body), hit
    return best if score >= 0.6 else query


def _open_item(snapshot: Mapping[str, Any]) -> int | None:
    """Vị trí vật phẩm đang mở cận cảnh, đọc từ tên ảnh «... vị trí k (cận cảnh)»."""
    names = [str(r.get("name") or "") for r in _refs(snapshot) if r.get("role") == "img" and "cận cảnh" in _norm(r.get("name"))]
    digits = re.findall(r"\d+", names[0]) if len(names) == 1 else []
    return int(digits[-1]) if digits else None


def _click(item: Mapping[str, Any], reason: str) -> dict[str, Any]:
    return {"type": "click_ref", "ref": item.get("ref"), "name": item.get("name"), "role": "button",
            "region": item.get("region") or "", "reason": reason}


def _slot_buttons(snapshot: Mapping[str, Any]) -> dict[int, Mapping[str, Any]]:
    """Nút chọn của từng vị trí trên kệ: cùng tên gốc, chỉ khác con số ở cuối."""
    stems: dict[tuple[str, str], dict[int, Mapping[str, Any]]] = {}
    for r in _refs(snapshot):
        m = re.match(r"^(.*\D)(\d+)$", str(r.get("name") or "").strip())
        if m and r.get("role") == "button":
            stems.setdefault((_norm(m.group(1)), _norm(r.get("region"))), {})[int(m.group(2))] = r
    groups = [g for g in stems.values() if len(g) >= 4]
    return groups[0] if len(groups) == 1 else {}


def _ask(call_chat: Callable[..., Any], model: str, system_prompt: str, user_text: str, send_image: bool = False) -> dict[str, Any]:
    try:
        resp = call_chat(
            system_prompt=system_prompt, user_text=user_text, model=model,
            reasoning_effort="low", max_output_tokens=1000, temperature=0.0, send_image=send_image,
        )
    except Exception as exc:  # noqa: BLE001
        # JSON hỏng hay mạng chập chờn thì bỏ qua lần soi này; hết ngân sách hoặc trần gọi để hạ tầng xử lý.
        if type(exc).__name__ not in ("LLMContentError", "LLMInfraError"):
            raise
        return {}
    parsed = resp.get("parsed") if isinstance(resp, Mapping) else None
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _mismatches(call_chat: Callable[..., Any], request: str) -> tuple[int, int]:
    """Tả ảnh khi CHƯA biết đang tìm gì rồi mới so bằng chữ; đưa lời nhắn kèm ảnh thì model hay "thấy" đúng thứ được nhắn.

    Trả (số đặc điểm trái với lời nhắn, số lượt gọi model). Không đọc được câu trả lời thì coi là khớp (0).
    """
    seen = _ask(call_chat, DESCRIBE_MODEL, DESCRIBE_PROMPT, "Tả vật phẩm trong khung cận cảnh.", send_image=True)
    if not seen:
        return 0, 1
    answer = _ask(call_chat, COMPARE_MODEL, COMPARE_PROMPT, f"Bản tả: {json.dumps(seen, ensure_ascii=False)}\nLời nhắn: «{request}»")
    if answer.get("match") is not False:
        return 0, 2
    wrong = answer.get("mismatch")
    return max(1, len(wrong)) if isinstance(wrong, list) else 1, 2


def review_shelf_pick(
    snapshot: Mapping[str, Any], ctx: dict[str, Any], call_chat: Callable[..., Any],
) -> tuple[dict[str, Any] | None, int]:
    """Đổi vật phẩm khi ổ khóa báo sai mã. Trả (hành động tất định hoặc None, số lượt gọi model đã dùng).

    Công cụ kệ ảnh hầu như luôn đúng nên tin lựa chọn đầu, không soi (phép soi có lúc bác oan cuốn đúng).
    Khóa báo sai thì loại vị trí đó rồi soi từng vị trí còn lại.
    """
    state = ctx.get(SHELF_KEY)
    if not isinstance(state, dict):
        return None, 0
    used = 0
    pos = _open_item(snapshot)
    rejected: list[int] = state["rejected"]
    lock_bad: list[int] = state.setdefault("lock_bad", [])
    if state["settled"]:
        # Cảnh báo cũ có thể còn trên trang khi mở lại khóa, nên chỉ tính khi nội dung cảnh báo (có tổ hợp vừa thử) đã đổi.
        wheels = any(str(r.get("name") or "").startswith("Bánh số") for r in _refs(snapshot))
        alert = " ".join(str(a) for a in snapshot.get("alerts") or [])
        if not (wheels and alert) or alert == state.get("lock_alert"):
            return None, 0
        state["lock_alert"] = alert
        lock_bad.append(state["settled"])
        if state["settled"] not in rejected:
            rejected.append(state["settled"])
        state["settled"] = 0
    elif pos is not None and pos not in rejected:
        wrong = 0
        if rejected:
            wrong, used = _mismatches(call_chat, state["request"])
        if not wrong:
            state["settled"] = pos
            return None, used
        rejected.append(pos)
        state.setdefault("wrong", {})[pos] = wrong
    if not rejected:
        return None, used

    close = [r for r in _refs(snapshot) if r.get("role") == "button" and _CLOSE_RE.match(str(r.get("name") or ""))]
    if close:
        return (_click(close[0], f"đã loại vị trí {rejected}, đóng lại để soi vị trí khác") if len(close) == 1 else None), used
    slots = _slot_buttons(snapshot)
    if not slots:
        return None, used
    left = [k for k in sorted(slots) if k not in rejected]
    if not left:
        # Loại hết tức là phép soi có chỗ sai (vd. đỏ thẫm bị tả thành nâu): thử vị trí ít điểm trái nhất mà ổ khóa chưa bác.
        wrongs = state.get("wrong", {})
        left = sorted((k for k in rejected if k not in lock_bad), key=lambda k: wrongs.get(k, 0))
        if not left:
            return None, used
        state["settled"] = left[0]
    return (_click(slots[left[0]], f"soi vật phẩm vị trí {left[0]}") if left[0] in slots else None), used


def shelf_prompt(prompt: str, ctx: Mapping[str, Any]) -> str:
    """Sau khi đổi vị trí, thay SLOT cũ trong prompt để model không quay lại vật phẩm sai."""
    state = ctx.get(SHELF_KEY)
    pos = state.get("settled") if isinstance(state, Mapping) else None
    if not pos or not state["rejected"]:
        return prompt
    return re.sub(r"SLOT_\d+ \([^)]*\)", f"SLOT_{pos} (đã soi ảnh cận cảnh; dùng mã tem của vị trí {pos})", prompt)
