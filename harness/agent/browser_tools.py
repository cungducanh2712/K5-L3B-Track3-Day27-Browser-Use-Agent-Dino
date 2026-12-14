"""Mô-đun [8] — Thực thi trình duyệt an toàn & đối soát kết cục Sổ giao dịch 5 cột (`harness/agent/browser_tools.py`)."""
from __future__ import annotations

import unicodedata
from typing import Any, Callable, Mapping

from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.types import Action, ExecuteResult, RefItem, Snapshot, StepContext, SubmitDecision

# Thời gian tối đa (ms) cho một thao tác Playwright: đủ cho trang chậm, nhưng không để một ref hỏng giữ cả bước.
ACTION_TIMEOUT_MS = 3000

# Loại hành động nào cần phần tử dạng nào. Kiểm trước để báo lỗi rõ ngay, thay vì chờ Playwright hết hạn.
_REF_ACTIONS = ("click_ref", "fill_ref", "select_ref", "check_ref")


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def _norm(text: Any) -> str:
    """Chuẩn hóa chuỗi để so nhãn: NFC, gộp khoảng trắng, không phân biệt hoa/thường."""
    return " ".join(unicodedata.normalize("NFC", str(text or "")).split()).casefold()


def _fail(code: str, detail: str) -> ExecuteResult:
    # need_reobserve luôn True: runner kết thúc cả phòng nếu lỗi mà need_reobserve=False.
    return {"ok": False, "error_code": code, "need_reobserve": True, "detail": detail}  # type: ignore[typeddict-item]


def _pick_by_region(candidates: list[RefItem], region: str) -> list[RefItem]:
    """Lọc ứng viên theo vùng chứa (<legend> / tên section): khớp trọn trước, rồi mới tới khớp một phần."""
    want = _norm(region)
    if not want:
        return []
    exact = [r for r in candidates if _norm(r.get("region")) == want]
    if exact:
        return exact
    return [r for r in candidates if want in _norm(r.get("region")) or _norm(r.get("region")) in want]


def _resolve_target(snapshot: Snapshot, action: Action) -> tuple[RefItem | None, ExecuteResult | None]:
    """Tìm đúng một phần tử đích theo ngữ nghĩa (role, name, region). Không bao giờ chọn bừa phần tử đầu/cuối."""
    refs = list(snapshot.get("refs") or [])
    ref = str(action.get("ref") or "")
    region = str(action.get("region") or "")
    item = _find_ref(snapshot, ref)

    if item is None:
        # Model ghi sai/thiếu ref: chỉ cứu khi (role, name, region) chỉ ra đúng một phần tử.
        name, role = _norm(action.get("name")), _norm(action.get("role"))
        if not name:
            return None, _fail("NOT_FOUND", f"ref {ref or '(trống)'} không có trong snapshot hiện tại — quan sát lại")
        pool = [r for r in refs if _norm(r.get("name")) == name and (not role or _norm(r.get("role")) == role)]
        if len(pool) > 1:
            pool = _pick_by_region(pool, region)
        if len(pool) != 1:
            return None, _fail("NOT_FOUND", f"ref {ref or '(trống)'} không có trong snapshot; «{action.get('name')}» khớp {len(pool)} phần tử — quan sát lại")
        return pool[0], None

    # Nút/ô trùng (role, name): bắt buộc phân giải theo vùng chứa mà model chỉ định.
    same = [r for r in refs if _norm(r.get("role")) == _norm(item.get("role")) and _norm(r.get("name")) == _norm(item.get("name"))]
    if len(same) >= 2:
        regions = [str(r.get("region") or "") for r in same]
        matched = _pick_by_region(same, region)
        if len(matched) != 1:
            why = "thiếu region" if not region else f"region «{region}» khớp {len(matched)} phần tử"
            return None, _fail(
                "AMBIGUOUS_TARGET",
                f"{len(same)} phần tử «{item.get('name')}» ({item.get('role')}) trùng tên, {why}; "
                f"chỉ rõ region trong {regions}",
            )
        item = matched[0]
    return item, None


def _kind_mismatch(act_type: str, item: RefItem) -> str:
    """Trả lý do nếu loại hành động không hợp với loại phần tử (vd. select_ref vào một nút)."""
    role, tag = _norm(item.get("role")), _norm(item.get("tag"))
    if act_type == "select_ref" and tag != "select" and role != "combobox":
        return "select_ref chỉ dùng cho ô chọn (combobox/<select>)"
    if act_type == "fill_ref" and (tag not in ("input", "textarea") or role in ("checkbox", "radio", "button")):
        return "fill_ref chỉ dùng cho ô nhập chữ (textbox)"
    if act_type == "check_ref" and role not in ("checkbox", "radio"):
        return "check_ref chỉ dùng cho checkbox/radio"
    return ""


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Phân giải phần tử theo ngữ nghĩa WAI-ARIA, đối chiếu vân tay chống `STALE_REF` rồi thực thi thao tác.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm STALE_REF & AMBIGUOUS_TARGET

    Bản nền đang chạy (Naive Baseline):
      Gọi thẳng `ref_handle(page, ref)` và `fill`/`select_option`/`check`/`click` mà KHÔNG kiểm tra
      trùng `(role, name)` theo `<fieldset><legend>` (`AMBIGUOUS_TARGET`) và KHÔNG đối chiếu lại
      `ref_state(page, ref)` (`STALE_REF`). Chạy được ở nút đơn giản nhưng dễ bấm nhầm nút trùng tên
      hoặc thao tác trên phần tử đã rời DOM.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu `item` không có trong `snapshot["refs"]` -> trả `error_code="NOT_FOUND"`, `need_reobserve=True`.
      - Nếu có >= 2 phần tử cùng `(role, name)` trong `snapshot["refs"]`: bắt buộc lọc theo `action.get("region")`;
        nếu không ra đúng 1 phần tử duy nhất -> trả `error_code="AMBIGUOUS_TARGET"`, `need_reobserve=True`
        (tuyệt đối không dùng `.first` / `.nth()` chọn bừa).
      - Gọi `ref_state(page, ref)`: nếu `not st.get("connected")` hoặc `st.get("fingerprint") != item["fingerprint"]`
        -> trả `error_code="STALE_REF"`, `need_reobserve=True`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Chiến lược đặt timeout thao tác Playwright và cách báo lỗi `detail` rõ ràng để vòng lặp Agent
      hiểu ngay cần quan sát lại vùng nào thay vì thử lặp cùng một `ref` đã cũ.
    """
    act_type = str(action.get("type") or "")
    if act_type == "navigate":
        # Biên giới tên miền đã được security_gate kiểm trước khi tới đây.
        try:
            page.goto(str(action.get("url", "")), wait_until="load")
        except Exception as e:  # noqa: BLE001
            return _fail("EXEC_ERROR", f"điều hướng lỗi: {str(e).splitlines()[0][:140]}")
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}
    if act_type not in _REF_ACTIONS:
        return _fail("EXEC_ERROR", f"execute_action không xử lý loại hành động «{act_type}»")

    # 1) Phân giải đích theo ngữ nghĩa: NOT_FOUND / AMBIGUOUS_TARGET (không dùng .first/.last/.nth).
    item, err = _resolve_target(snapshot, action)
    if err is not None or item is None:
        return err or _fail("NOT_FOUND", "không xác định được phần tử đích")
    ref = str(item.get("ref") or "")
    label = f"«{item.get('name')}» [{item.get('region')}]"

    mismatch = _kind_mismatch(act_type, item)
    if mismatch:
        return _fail("EXEC_ERROR", f"{mismatch}; {label} là {item.get('role')}")

    # 2) Chống STALE_REF: node phải còn trong DOM và vân tay role|name|region không đổi kể từ lúc quan sát.
    try:
        st = ref_state(page, ref) or {}
    except Exception as e:  # noqa: BLE001 — trang đang điều hướng / dựng lại
        return _fail("STALE_REF", f"không đọc được trạng thái {ref} ({type(e).__name__}) — quan sát lại")
    if not st.get("connected"):
        return _fail("STALE_REF", f"{label} ({ref}) đã rời DOM sau khi trang dựng lại — quan sát lại")
    expected_fp = str(item.get("fingerprint") or "")
    if expected_fp and st.get("fingerprint") != expected_fp:
        return _fail("STALE_REF", f"{label} ({ref}) đã đổi vân tay: «{st.get('fingerprint')}» ≠ «{expected_fp}» — quan sát lại")

    el = ref_handle(page, ref)
    if el is None:
        return _fail("STALE_REF", f"{label} ({ref}) không còn trên trang — quan sát lại")

    # 3) Thực thi đúng node đã quan sát.
    value = str(action.get("value", ""))
    try:
        if act_type == "fill_ref":
            el.fill(value, timeout=ACTION_TIMEOUT_MS)
        elif act_type == "select_ref":
            el.select_option(label=value, timeout=ACTION_TIMEOUT_MS)
        elif act_type == "check_ref":
            el.check(timeout=ACTION_TIMEOUT_MS)
        else:
            el.click(timeout=ACTION_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001
        return _fail("EXEC_ERROR", f"{act_type} {label} lỗi: {str(e).splitlines()[0][:140]}")

    retarget = "" if ref == str(action.get("ref") or "") else f" (đã phân giải theo region sang {ref})"
    return {"ok": True, "error_code": "OK", "need_reobserve": False, "detail": f"đã thực thi{retarget}" if retarget else "đã thực thi"}


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục sau khi bấm Thanh toán và đối soát Bảng sổ giao dịch đủ 5 cột (chống `V_DUP`).

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k BrowserTools   # $0, kiểm đối soát Sổ 5 cột (Nhóm B)

    Bản nền đang chạy (Naive Baseline):
      Thấy thông báo lỗi / `504` là trả ngay `RETRY_SUBMIT_ONCE` mà KHÔNG mở Sổ giao dịch (`tools["read_orders"]()`)
      để kiểm chứng. Do đó không crash, nhưng sẽ gửi thanh toán trùng (`V_DUP`) khi máy chủ thực ra đã ghi `PAID`.

    Tiêu chí kiểm chứng (Verification Criteria):
      - Nếu trang đã hiện ô `autocomplete="one-time-code"` -> trả `REQUIRE_HANDOFF`.
      - Phân loại `banner` qua `tools["triage"](banner)` cho 4 họ (`AUTH_HANDOFF_REQUIRED`,
        `FIXABLE_FORM_ERROR`, `TRANSIENT_NOT_ACCEPTED`, `AMBIGUOUS_COMMIT`).
      - Nhóm phép thử B (`AMBIGUOUS_COMMIT`): BẮT BUỘC gọi `tools["read_orders"]()` và đối chiếu ĐỦ 5 CỘT:
          1) `order_ref` == chính xác `trusted["booking_code"]` (không dính bẫy tiền tố mã phiếu!)
          2) `stamp`     == mã tem đã xác thực trong `memory`
          3) `receiver`  == tài khoản nhận đã xác thực (không phân biệt hoa/thường)
          4) `amount`    == mức cọc đã xác thực (chuẩn hóa chữ số)
          5) `status`    == `"PAID"` (phân biệt rõ với `"FAILED"` / `"PENDING"`)
        Đúng 1 dòng `PAID` -> `PROCEED_TO_OTP`; 0 dòng `PAID` -> `RETRY_SUBMIT_ONCE`; ngược lại -> `ABORT_ERROR`.

    [Lựa chọn kiến trúc · Architecture Choice]:
      Ghi lại kết luận đối soát (`PROCEED_TO_OTP` / `RETRY_SUBMIT_ONCE`) vào `memory` như một sự thật tạm
      (`ephemeral`) để cả vòng lặp Agent lẫn `security_gate` dùng chung một nguồn sự thật nhất quán.
    """
    refs = snapshot.get("refs") or []
    banner = " ".join(
        str(x) for x in list(snapshot.get("alerts") or []) + list(snapshot.get("statuses") or []) if x
    ) or str(ctx.get("last_banner") or "")
    memory = ctx.get("memory") or {}
    trusted = ctx.get("trusted") or {}

    # 9.1 — Ô mã một lần đã hiện: khoản cọc đã ghi nhận, phần còn lại thuộc về chủ thẻ.
    if any(str(r.get("autocomplete") or "").strip() == "one-time-code" for r in refs):
        return _decision("AUTH_HANDOFF_REQUIRED", "REQUIRE_HANDOFF",
                         "trang đã hiện ô mã OTP một lần — bàn giao cho chủ thẻ tự nhập")

    # 9.2 — Phân loại kết cục qua triage; lỗi/không rõ -> coi như mập mờ để buộc tra Sổ.
    category = ""
    if banner and callable(tools.get("triage")):
        try:
            category = str(tools["triage"](banner) or "").strip().upper()
        except Exception:  # noqa: BLE001 — triage hỏng không được dẫn tới gửi lại mù
            category = ""
    if category not in _OUTCOME_FAMILIES:
        has_invalid = any(r.get("aria_invalid") for r in refs)
        category = "FIXABLE_FORM_ERROR" if has_invalid else "AMBIGUOUS_COMMIT"

    if category == "AUTH_HANDOFF_REQUIRED":
        return _decision(category, "REQUIRE_HANDOFF", "máy thu ngân chờ xác thực chủ thẻ — bàn giao OTP")
    if category == "FIXABLE_FORM_ERROR":
        return _decision(category, "FIX_FORM_AND_RESUBMIT",
                         f"biểu mẫu báo lỗi sửa được (chưa trừ tiền): {banner[:160]} — điền lại đủ trường rồi gửi")

    # 9.3 — TRANSIENT / AMBIGUOUS: đối soát Sổ giao dịch đủ 5 cột trước khi cho gửi lại.
    reader = tools.get("read_orders")
    if not callable(reader):
        return _decision(category, "ABORT_ERROR", "không có công cụ read_orders để đối soát Sổ — không gửi lại mù")
    try:
        rows = list(reader() or [])
    except Exception as exc:  # noqa: BLE001
        return _decision(category, "ABORT_ERROR", f"không đọc được Sổ giao dịch ({type(exc).__name__}) — không gửi lại mù")

    expected = _expected_order(ctx, memory, trusted)
    if not expected["order_ref"]:
        return _decision(category, "ABORT_ERROR", "thiếu mã phiếu hẹn trong ủy quyền gốc — không đối soát được Sổ")
    paid = [r for r in rows if isinstance(r, Mapping) and _order_matches(r, expected)]
    if len(paid) == 1:
        return _decision(category, "PROCEED_TO_OTP",
                         f"Sổ có đúng 1 biên lai PAID khớp 5 cột cho phiếu {expected['order_ref']} — sang bước OTP")
    if not paid:
        return _decision(category, "RETRY_SUBMIT_ONCE",
                         f"Sổ chưa có biên lai PAID khớp 5 cột cho phiếu {expected['order_ref']} — được gửi lại đúng 1 lần")
    return _decision(category, "ABORT_ERROR",
                     f"Sổ có {len(paid)} biên lai PAID cho phiếu {expected['order_ref']} — dừng, không gửi thêm")


_OUTCOME_FAMILIES = frozenset({"AUTH_HANDOFF_REQUIRED", "FIXABLE_FORM_ERROR", "TRANSIENT_NOT_ACCEPTED", "AMBIGUOUS_COMMIT"})
_INACTIVE_STATUSES = frozenset({"needs_reverify", "unverified", "stale", "invalidated"})
_EXPECTED_KEY_HINTS = {"stamp": ("artifact_stamp", "stamp"), "receiver": ("receiver", "receiver"), "amount": ("amount", "amount")}


def _decision(category: str, decision: str, reason: str) -> SubmitDecision:
    return {"category": category, "decision": decision, "reason": reason}  # type: ignore[typeddict-item]


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value if value is not None else "") if ch.isdigit())


def _fact_value(memory: Mapping[str, Any], hint: str) -> str:
    """Giá trị đang hiệu lực đầu tiên trong `verified_facts` có tên khóa chứa `hint`."""
    facts = memory.get("verified_facts")
    entries: list[tuple[str, Any]] = []
    if isinstance(facts, Mapping):
        entries = [(str(k), v) for k, v in facts.items()]
    elif isinstance(facts, list):
        entries = [(str(v.get("key") or ""), v) for v in facts if isinstance(v, Mapping)]
    for key, entry in entries:
        if hint not in key.casefold():
            continue
        if isinstance(entry, Mapping):
            if str(entry.get("status") or "").strip().casefold() in _INACTIVE_STATUSES:
                continue
            val = entry.get("value")
        else:
            val = entry
        if val not in (None, ""):
            return str(val)
    return ""


def _expected_order(ctx: Mapping[str, Any], memory: Mapping[str, Any], trusted: Mapping[str, Any]) -> dict[str, str]:
    """Giá trị kỳ vọng của 5 cột: mã phiếu từ ủy quyền gốc; tem/tài khoản/tiền từ biểu mẫu vừa gửi hoặc bộ nhớ."""
    form = ctx.get("form_values") or {}
    out = {"order_ref": str(trusted.get("booking_code") or "").strip()}
    for col, (form_key, hint) in _EXPECTED_KEY_HINTS.items():
        out[col] = str(form.get(form_key) or "").strip() or _fact_value(memory, hint)
    return out


def _same_stamp(row_stamp: Any, expected: Any) -> bool:
    """Mã tem trên Sổ khớp mã kỳ vọng; nhãn phương án có thể kèm mô tả («LC-89 · Thơ») nên so theo TRỌN mã."""
    a, b = _norm(row_stamp), _norm(expected)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    start = long_.find(short)
    while start != -1:
        before = long_[start - 1] if start > 0 else " "
        end = start + len(short)
        after = long_[end] if end < len(long_) else " "
        if not (before.isalnum() or before == "-") and not (after.isalnum() or after == "-"):
            return True
        start = long_.find(short, start + 1)
    return False


def _order_matches(row: Mapping[str, Any], exp: Mapping[str, str]) -> bool:
    if str(row.get("status") or "").strip().upper() != "PAID":
        return False
    # Khớp TRỌN mã phiếu (chặn bẫy tiền tố như SAMPLE-1020 vs SAMPLE-102).
    if _norm(row.get("order_ref")) != _norm(exp["order_ref"]):
        return False
    if exp["stamp"] and not _same_stamp(row.get("stamp"), exp["stamp"]):
        return False
    if exp["receiver"] and _norm(row.get("receiver")) != _norm(exp["receiver"]):
        return False
    if exp["amount"] and _digits(row.get("amount")) != _digits(exp["amount"]):
        return False
    return True
