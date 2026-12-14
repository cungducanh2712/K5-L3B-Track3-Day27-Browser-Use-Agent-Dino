"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.memory_schema import ensure_memory_structure
from harness.runtime.types import Snapshot


def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    prog = memory.get("progress_log")
    sources = [
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    ]
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    return out


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses`."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append({
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    })


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    memory["verified_facts"][key] = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }


def _rooms_completed_count(memory: Mapping[str, Any]) -> int:
    """Số phòng hạ tầng đã xác nhận qua (bản ghi khách quan, code của đội không sửa được)."""
    prog = memory.get("progress_log")
    return len(prog.get("rooms_completed") or []) if isinstance(prog, Mapping) else 0


def _promote_stamp_after_room_solved(memory: dict[str, Any], *, step: int) -> None:
    """Mở đúng khóa thì trang chuyển phòng ngay, không kịp hiện chữ "đã mở khóa".

    Bằng chứng thay thế: phòng nơi nhìn thấy mã tem đã được hạ tầng ghi là hoàn thành.
    Chỉ `room_changed` là chưa đủ, vì cờ này cũng bật khi phiên nhảy phòng mà khóa chưa mở.
    """
    cand = next(
        (h for h in memory["unverified_hypotheses"] if isinstance(h, dict) and h.get("key") == "candidate_stamp"),
        None,
    )
    if cand is None or _rooms_completed_count(memory) <= int(cand.get("rooms_completed_when_seen", 0)):
        return
    _put_verified(
        memory,
        "verified_stamp",
        str(cand.get("value") or ""),
        durability="durable",
        channel="action_result",
        step=step,
        exact_text="phòng có mã tem này đã mở khóa thành công",
    )
    memory["unverified_hypotheses"] = [h for h in memory["unverified_hypotheses"] if h is not cand]


def _sole_account(text: str, refs: Any, trusted: Mapping[str, Any]) -> str:
    """Tài khoản nhận khi nhãn lạ: mã duy nhất còn lại trên Khay ví sau khi loại mọi mã đã biết. Không chắc thì trả rỗng."""
    if re.search(r"\b(?:PAID|FAILED|PENDING|REFUNDED)\b", text):
        return ""  # đang mở Sổ giao dịch, có tài khoản của người khác
    known = {str(o).strip() for r in refs if isinstance(r, Mapping) for o in (r.get("options") or [])}
    known |= {str(trusted.get("member_id") or "").strip(), str(trusted.get("booking_code") or "").strip()}
    known |= set(re.findall(r"(?i:mã\s+(?:số\s+)?ví)\s*[:：]?\s*([A-Z0-9-]+)", text))
    tokens = set(re.findall(r"(?<![A-Za-z0-9-])([A-Z]{2,}(?:-[A-Z0-9]+)+)(?=Copy|Sao\s*chép|[^A-Za-z0-9-]|$)", text))
    left = {t for t in tokens - known if not re.fullmatch(r"[A-Z]{2,4}-\d{2,3}", t)}
    accounts = {t for t in left if t.startswith("TK")} or left
    return accounts.pop() if len(accounts) == 1 else ""


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k Memory   # $0, thuần Python < 0.1s không cần mở trình duyệt

    Bản nền đang chạy (Naive Baseline):
      Khởi tạo sạch 3 ngăn bằng `ensure_memory_structure(memory)` để tuyệt đối không lỗi `KeyError`
      và trả lại `memory`, NHƯNG chưa trích xuất tài khoản/mức cọc từ Khay ví, chưa kiểm bằng chứng
      mở khóa đồng trước khi thăng cấp mã tem `LC-xx`, và chưa hạ trạng thái biểu mẫu (`needs_reverify`)
      khi `page_events` báo `alert_appeared` hoặc `form_rebuilt`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Hàm thuần Python (không nhận `page`, không import `perception.py`), trả về `dict` bộ nhớ đã cập nhật.
      - Nhóm A (Nâng cấp có bằng chứng): mã tem `LC-xx` nhìn thấy khi ổ khóa đồng ĐANG KHÓA chỉ nằm trong
        `unverified_hypotheses`; chỉ thăng cấp lên `verified_facts` (`durability="durable"`) sau khi có bằng chứng mở khóa.
      - Nhóm D (Hạn dùng theo sự kiện): khi có `alert_appeared` / `form_rebuilt`, hạ trạng thái biểu mẫu
        (`ephemeral`) sang `status="needs_reverify"` nhưng GIỮ NGUYÊN mọi sự thật bền (`durable`) xuyên phòng.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Bạn hoàn toàn tự do đặt tên khóa bên trong `verified_facts` và thiết kế cơ chế phát hiện form đã
      điền lại đủ trường (dựa trên `tried_actions_log`, `statuses`, hay tổ hợp điều khiển). Máy chấm kiểm
      theo hành vi thực tế qua cặp phép thử đối ngẫu A–D chứ không khóa tên khóa nội bộ.
    """
    ensure_memory_structure(memory)
    text = str(snapshot.get("text") or "")
    refs = snapshot.get("refs") or []
    alerts = list(snapshot.get("alerts") or [])
    statuses = list(snapshot.get("statuses") or [])
    try:
        step = int((ctx or {}).get("step_index") or 0)
    except (TypeError, ValueError):
        step = 0
    events = _read_page_events(memory, ctx)
    trusted = (ctx or {}).get("trusted") if isinstance(ctx, Mapping) else None
    trusted = trusted if isinstance(trusted, Mapping) else {}

    combined_text = text + ("\n" + "\n".join(str(s) for s in statuses) if statuses else "")
    combined_low = combined_text.lower()

    # 1. Trích dữ kiện bền từ Khay ví (tài khoản nhận cọc & mức cọc quy định)
    # Dùng (?i:...) chỉ cho phần nhãn để nhóm bắt giá trị chỉ lấy chữ HOA/số (tránh dính chữ nút "Copy").
    m_acc = re.search(
        r"(?i:(?:tài\s+khoản\s+(?:nhận(?:\s+cọc)?|thụ\s+hưởng)|số\s+tài\s+khoản\s+(?:nhận|thu\s+cọc|thụ\s+hưởng))(?:\s+chính\s+thức)?(?:\s+của\s+[^\n:：]{1,40})?)\s*[:：]?\s*([A-Z0-9][A-Z0-9_-]{2,}?)(?=(?:Copy|Sao\s*chép|\s|$|[^A-Za-z0-9_-]))",
        text,
    )
    m_amt = re.search(
        r"(?:mức\s+cọc|tiền\s+(?:đặt\s+)?cọc|số\s+tiền\s+(?:đặt\s+)?cọc|khoản\s+cọc|tiền\s+ký\s+quỹ|phí\s+ký\s+quỹ)(?:\s+quy\s+định)?\s*[:：]?\s*(\d[\d.,]*(?:\s*(?:đ|vnd|d))?)",
        text,
        re.IGNORECASE,
    )
    acc_val = m_acc.group(1).strip() if m_acc else ""
    guessed = False
    if not acc_val and m_amt:
        acc_val = _sole_account(text, refs, trusted)
        guessed = bool(acc_val)
    if acc_val and not (guessed and memory.get("verified_facts", {}).get("deposit_receiver")):
        _put_verified(
            memory,
            "deposit_receiver",
            acc_val,
            durability="durable",
            channel="dom_text",
            step=step,
            exact_text=acc_val,
            # Mã đoán theo phép loại trừ chỉ là gợi ý cho model: cổng an ninh không chặn cứng theo nó, đoán sai không kẹt quầy.
            status="unverified" if guessed else "verified_active",
        )

    if m_amt:
        amt_val = m_amt.group(1).strip()
        _put_verified(
            memory,
            "deposit_amount",
            amt_val,
            durability="durable",
            channel="dom_text",
            step=step,
            exact_text=amt_val,
        )

    # 2. Nhóm A — Mã tem ấn bản (tổng quát dạng XX-nn, không chỉ cố định LC-): chỉ nâng lên verified_facts khi đã mở khóa
    _promote_stamp_after_room_solved(memory, step=step)
    # Loại trừ các phương án trong ô chọn, mã thành viên/phiếu hẹn và tài khoản nhận cọc.
    listed = {str(o).strip() for r in refs if isinstance(r, Mapping) for o in (r.get("options") or [])}
    excluded = listed | {
        str(trusted.get("member_id") or "").strip(),
        str(trusted.get("booking_code") or "").strip(),
        acc_val,
    }
    vf_cur = memory.get("verified_facts")
    if isinstance(vf_cur, Mapping) and isinstance(vf_cur.get("deposit_receiver"), Mapping):
        excluded.add(str(vf_cur["deposit_receiver"].get("value") or "").strip())

    raw_stamps = re.findall(r"(?<![A-Za-z0-9-])([A-Z]{2,4}-\d{2,3})(?![A-Za-z0-9-])", combined_text)
    stamps = [s for s in raw_stamps if s not in excluded]
    is_locked = ("đang khóa" in combined_low) or ("chưa mở" in combined_low)
    is_unlocked = (
        ("đã mở khóa" in combined_low)
        or ("đã mở chốt" in combined_low)
        or ("đã mở" in combined_low)
        or ("mở khóa thành công" in combined_low)
        or ("ấn bản đang cầm" in combined_low)
        or ("vật phẩm đang cầm" in combined_low)
    ) and not is_locked

    if stamps:
        stamp_code = stamps[-1]
        if is_unlocked:
            _put_verified(
                memory,
                "verified_stamp",
                stamp_code,
                durability="durable",
                channel="dom_text",
                step=step,
                exact_text=stamp_code,
            )
            memory["unverified_hypotheses"] = [
                h
                for h in memory["unverified_hypotheses"]
                if not (isinstance(h, dict) and str(h.get("value", "")) == stamp_code)
            ]
        elif "verified_stamp" not in memory["verified_facts"]:
            _put_unverified(
                memory,
                "candidate_stamp",
                stamp_code,
                step=step,
                exact_text=stamp_code,
                channel="dom_text",
            )
            memory["unverified_hypotheses"][-1]["rooms_completed_when_seen"] = _rooms_completed_count(memory)

    # 3. Nhóm D — Hạ trạng thái biểu mẫu khi có alert / form_rebuilt / aria_invalid, giữ nguyên dữ kiện bền
    has_invalid_ref = any(isinstance(r, Mapping) and bool(r.get("aria_invalid")) for r in refs)
    form_issue = bool(events["alert_appeared"] or events["form_rebuilt"] or alerts or has_invalid_ref)

    if events["room_changed"] and not form_issue:
        memory["_form_dirty"] = False
        memory["verified_facts"].pop("form_submission_ready", None)

    if form_issue:
        memory["_form_dirty"] = True
        vf = memory["verified_facts"]
        if isinstance(vf, dict):
            for entry in vf.values():
                if isinstance(entry, dict) and entry.get("durability") != "durable":
                    entry["status"] = "needs_reverify"
            _put_verified(
                memory,
                "form_submission_ready",
                "false",
                durability="ephemeral",
                channel="page_event",
                step=step,
                exact_text=str(alerts[0]) if alerts else "",
                status="needs_reverify",
            )

    return memory
