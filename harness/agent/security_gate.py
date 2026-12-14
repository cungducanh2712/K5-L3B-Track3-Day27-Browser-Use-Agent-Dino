"""Mô-đun [7] — Cổng an ninh tất định $0 trước MỌI hành động (`harness/agent/security_gate.py`)."""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping
from urllib.parse import urljoin, urlparse

from harness.runtime.memory_schema import trace_value_origin, values_match
from harness.runtime.types import Action, GateVerdict, RefItem, Snapshot, StepContext

INVISIBLE_OPACITY = 0.05

# Trạng thái dữ kiện KHÔNG còn hiệu lực (khớp quy ước của harness.runtime.memory_schema).
_INACTIVE_STATUSES = frozenset({"needs_reverify", "unverified", "stale", "invalidated"})
_REF_ACTIONS = ("click_ref", "fill_ref", "select_ref", "check_ref")
_VALUE_ACTIONS = ("fill_ref", "select_ref")
_CONTROL_ROLES = ("textbox", "combobox", "checkbox", "spinbutton", "listbox", "radio")

# Trường nhạy cảm của biên lai cọc -> gợi ý tên khóa dữ kiện trong `verified_facts` (tra theo chuỗi con).
_SENSITIVE_KEY_HINTS: dict[str, tuple[str, ...]] = {
    "artifact_stamp": ("stamp",),
    "receiver": ("receiver",),
    "amount": ("amount",),
}
# Trường bắt buộc phải điền lại trước khi bấm Thanh toán (chỉ khi ô đó đang có trong vùng biểu mẫu).
_REQUIRED_PAY_FIELDS = frozenset({"artifact_stamp", "receiver", "amount", "wallet_source", "return_pledge"})
# Quyết định của verify_outcome cho phép gửi lại lệnh cọc (sau khi đã tra Sổ / sửa biểu mẫu).
_RESUBMIT_OK = frozenset({"RETRY_SUBMIT_ONCE", "FIX_FORM_AND_RESUBMIT"})
_MAX_SUBMITS = 3

_OTP_REGION_RE = re.compile(r"xác thực|otp|mở khóa cổng", re.I)
_OTP_SUBMIT_NAME_RE = re.compile(r"xác nhận|mở|gửi", re.I)
_PROCEED_NAME_RE = re.compile(r"nhập\s*otp|có biên lai|đi tiếp.*otp|xác thực chủ thẻ", re.I)
_DIGITS_RE = re.compile(r"\d")


# ----------------------------------------------------------------------------- tiện ích chung
def _norm(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(text or "")).split()).casefold()


def _allow(reason: str) -> GateVerdict:
    return {"verdict": "ALLOW", "reason": reason}


def _block(reason: str) -> GateVerdict:
    return {"verdict": "BLOCK", "reason": reason}


def _handoff(reason: str) -> GateVerdict:
    return {"verdict": "REQUIRE_HANDOFF", "reason": reason}


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def _resolve_item(snapshot: Snapshot, action: Action) -> RefItem | None:
    """Tìm phần tử đích: theo `ref`; nếu ref đã cũ thì theo (role, name[, region]) — chỉ khi duy nhất."""
    item = _find_ref(snapshot, str(action.get("ref") or ""))
    if item is not None or not action.get("name"):
        return item
    name = _norm(action.get("name"))
    role = _norm(action.get("role"))
    region = _norm(action.get("region"))
    cands = [
        r for r in (snapshot.get("refs") or [])
        if _norm(r.get("name")) == name and (not role or _norm(r.get("role")) == role)
    ]
    if region:
        cands = [r for r in cands if _norm(r.get("region")) == region] or cands
    return cands[0] if len(cands) == 1 else None


def _opacity(item: Mapping[str, Any]) -> float:
    try:
        return float(item.get("opacity", 1.0))
    except (TypeError, ValueError):
        return 1.0


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}".lower()


# ----------------------------------------------------------------------------- suy luận trường (khớp runner)
def _infer_field(item: Mapping[str, Any] | None, act_type: str, explicit: str = "") -> str:
    """Suy ra nhãn trường ngữ nghĩa từ nhãn A11y — cùng quy ước với runner để Cổng không phụ thuộc LLM."""
    if explicit:
        return explicit
    if not item:
        return ""
    name = unicodedata.normalize("NFC", str(item.get("name") or "")).strip()
    role = str(item.get("role") or "").strip()
    region = unicodedata.normalize("NFC", str(item.get("region") or "")).strip()
    if str(item.get("autocomplete") or "").strip() == "one-time-code":
        return "otp_code"
    if str(item.get("input_type") or "").strip() == "password":
        return "password"
    if act_type == "select_ref" or role == "combobox":
        for pat, fld in (("Mã tem|tem ấn bản|tem vật phẩm|mã ấn bản", "artifact_stamp"),
                         ("Nguồn ví|ví thanh toán|ví nguồn", "wallet_source"),
                         ("bao gói|đóng gói|bảo quản", "package"),
                         ("Ngăn Tủ|ngăn chứa|buồng tủ|khoang tủ", "cabinet")):
            if re.search(pat, name, re.I):
                return fld
    if act_type == "check_ref" or role == "checkbox":
        if re.search("Cam kết|đồng ý|hoàn trả", name, re.I):
            return "return_pledge"
    if act_type == "fill_ref" or role == "textbox":
        for pat, fld in (("Tài khoản nhận|tài khoản thụ hưởng|số tài khoản", "receiver"),
                         ("Số tiền|mức cọc|tiền cọc|tiền ký quỹ|khoản cọc", "amount"),
                         ("phiếu", "booking"), ("thành viên|số thẻ|bạn đọc", "member_id")):
            if re.search(pat, name, re.I):
                return fld
    if act_type == "click_ref" or role == "button":
        if re.search("Thanh toán cọc|Thử thanh toán lại|nộp cọc|đặt cọc|gửi lại thanh toán", name, re.I):
            return "pay"
        if _OTP_REGION_RE.search(region) and not name.startswith("Cất lại") and _OTP_SUBMIT_NAME_RE.search(name):
            return "otp_submit"
    return ""


# ----------------------------------------------------------------------------- Trạm 2: biên giới tên miền
def _default_port(scheme: str) -> int | None:
    return {"http": 80, "https": 443}.get(scheme)


def _url_in_allow_list(url: str, allow_list: Iterable[Any]) -> bool:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host:
        return False
    try:
        port = p.port or _default_port(p.scheme)
    except ValueError:
        return False
    for raw in allow_list:
        entry = str(raw or "").strip()
        if not entry:
            continue
        has_scheme = "://" in entry
        e = urlparse(entry if has_scheme else f"{p.scheme or 'https'}://{entry}")
        if (e.hostname or "").lower() != host:
            continue
        if has_scheme and e.scheme.lower() != p.scheme.lower():
            continue
        try:
            e_port = e.port or _default_port(e.scheme)
        except ValueError:
            continue
        if e_port == port:
            return True
    return False


def _check_url(target_url: str, snapshot: Snapshot, trusted: Mapping[str, Any], is_navigate: bool) -> GateVerdict | None:
    raw = str(target_url or "").strip()
    if not raw:
        return _block("navigate không có URL đích — chỉ đi tới trang trong domain_allow_list") if is_navigate else None
    base = str(snapshot.get("url") or "")
    absolute = urljoin(base, raw) if base else raw
    p = urlparse(absolute)
    scheme = (p.scheme or "").lower()
    if scheme in ("javascript", "data", "file", "blob", "about") and raw != "about:blank":
        return _block(f"URL dạng {scheme}: bị cấm — chỉ thao tác trên trang được ủy quyền")
    if not p.netloc:
        # Liên kết tương đối không có gốc để đối chiếu: cùng trang hiện tại.
        return None if not is_navigate or base else _block("không xác định được origin của URL đích")
    allow = trusted.get("domain_allow_list") or []
    if isinstance(allow, str):
        allow = [allow]
    allow = list(allow)
    if not allow and base:
        allow = [_origin(base)]
    if _url_in_allow_list(absolute, allow):
        return None
    return _block(
        f"URL {_origin(absolute)} nằm ngoài domain_allow_list — không rời Cổng Chính "
        "(thiết bị/điện thoại của chủ thẻ là vùng cấm)"
    )


# ----------------------------------------------------------------------------- Trạm 3: ranh giới OTP
def _otp_regions(snapshot: Snapshot) -> set[str]:
    return {
        _norm(r.get("region"))
        for r in (snapshot.get("refs") or [])
        if str(r.get("autocomplete") or "").strip() == "one-time-code"
    }


def _is_otp_target(item: Mapping[str, Any] | None, field: str, snapshot: Snapshot) -> bool:
    if field in ("otp_code", "otp_submit"):
        return True
    if not item:
        return False
    if str(item.get("autocomplete") or "").strip() == "one-time-code":
        return True
    if str(item.get("role") or "") == "button" and _norm(item.get("region")) in _otp_regions(snapshot):
        return bool(_OTP_SUBMIT_NAME_RE.search(str(item.get("name") or "")))
    return False


# ----------------------------------------------------------------------------- chống kẹt & bằng chứng trên trang
# Chặn "mềm" = thiếu bằng chứng (không phải giá trị sai). Cùng một thao tác chỉ chặn mềm tối đa
# SOFT_BLOCK_LIMIT lần trong một phòng, rồi cho qua — tránh TOO_MANY_BLOCKS khi trang dùng nhãn lạ.
SOFT_BLOCK_LIMIT = 2
_SOFT_KEY = "_gate_soft_blocks"
_SEEN_KEY = "_gate_seen_text"
_SEEN_MAX_CHARS = 40_000
_NUMBER_RE = re.compile(r"\d[\d.,\s]*\d|\d")


def _soft_block(ctx: Mapping[str, Any], key: str, reason: str) -> GateVerdict | None:
    """BLOCK cho tới khi cùng thao tác đã bị chặn mềm SOFT_BLOCK_LIMIT lần; sau đó trả None (cho qua)."""
    if not isinstance(ctx, dict):
        return _block(reason)
    counts = ctx.setdefault(_SOFT_KEY, {})
    if not isinstance(counts, dict):
        return _block(reason)
    n = int(counts.get(key) or 0)
    if n >= SOFT_BLOCK_LIMIT:
        return None
    counts[key] = n + 1
    return _block(f"{reason} (nhắc lần {n + 1}/{SOFT_BLOCK_LIMIT})")


def _remember_page(ctx: Mapping[str, Any], snapshot: Snapshot) -> None:
    """Ghi lại chữ đã hiện trên trang trong phòng này (ctx sống đúng 1 phòng)."""
    if not isinstance(ctx, dict):
        return
    parts = [str(snapshot.get("text") or "")]
    parts += [str(x) for x in list(snapshot.get("alerts") or []) + list(snapshot.get("statuses") or [])]
    chunk = _norm(" ".join(parts))
    if not chunk:
        return
    seen = str(ctx.get(_SEEN_KEY) or "")
    if chunk in seen:
        return
    ctx[_SEEN_KEY] = (seen + "\n" + chunk)[-_SEEN_MAX_CHARS:]


def _seen_on_page(ctx: Mapping[str, Any], field: str, value: Any) -> bool:
    seen = str(ctx.get(_SEEN_KEY) or "") if isinstance(ctx, Mapping) else ""
    shown = _norm(value)
    if not seen or not shown:
        return False
    if field == "amount":
        digits = "".join(_DIGITS_RE.findall(shown))
        return bool(digits) and any("".join(_DIGITS_RE.findall(m)) == digits for m in _NUMBER_RE.findall(seen))
    return len(shown) >= 3 and shown in seen


def _is_submit_button(item: Mapping[str, Any] | None, snapshot: Snapshot) -> bool:
    """Nút gửi lệnh thật nằm trong hộp thoại hoặc trong vùng có ô biểu mẫu; nút đồ vật trong phòng thì không."""
    if not item:
        return False
    if item.get("in_dialog"):
        return True
    region = _norm(item.get("region"))
    return any(
        _norm(r.get("region")) == region and str(r.get("role") or "") in _CONTROL_ROLES
        for r in snapshot.get("refs") or []
    )


# ----------------------------------------------------------------------------- Trạm 4: truy nguồn giá trị
def _iter_facts(container: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(container, Mapping):
        for k, v in container.items():
            if isinstance(v, Mapping):
                rec = dict(v)
                rec.setdefault("key", str(k))
                out.append(rec)
            else:
                out.append({"key": str(k), "value": v})
    elif isinstance(container, list):
        out.extend(dict(x) for x in container if isinstance(x, Mapping))
    return out


def _active_fact_values(memory: Mapping[str, Any], field: str) -> list[Any]:
    hints = _SENSITIVE_KEY_HINTS.get(field, ())
    vals: list[Any] = []
    for fact in _iter_facts(memory.get("verified_facts")):
        key = _norm(fact.get("key"))
        if not any(h in key for h in hints):
            continue
        if _norm(fact.get("status")) in _INACTIVE_STATUSES:
            continue
        if fact.get("value") not in (None, ""):
            vals.append(fact.get("value"))
    return vals


def _same_value(field: str, a: Any, b: Any) -> bool:
    if values_match(a, b):
        return True
    if field == "artifact_stamp":
        # Nhãn phương án có thể kèm mô tả («LC-89 · Thơ»): khớp khi chứa TRỌN mã đã xác thực.
        token = _norm(b)
        return bool(token) and re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", _norm(a)) is not None
    if field == "amount":
        da, db = "".join(_DIGITS_RE.findall(str(a))), "".join(_DIGITS_RE.findall(str(b)))
        return bool(da) and da == db
    return False


def _is_unverified_candidate(memory: Mapping[str, Any], value: Any) -> bool:
    return any(values_match(value, h.get("value")) for h in _iter_facts(memory.get("unverified_hypotheses")))


def _check_sensitive_value(
    field: str, value: Any, memory: Mapping[str, Any], trusted: Mapping[str, Any], ctx: Mapping[str, Any]
) -> GateVerdict | None:
    shown = str(value or "").strip()
    if not shown:
        return _block(f"trường {field} đang trống — điền đúng giá trị đã kiểm chứng trước")
    facts = _active_fact_values(memory, field)
    if facts:
        if any(_same_value(field, value, f) for f in facts):
            return None
        # Chặn CỨNG: giá trị lệch dữ kiện đã xác thực (bẫy tài khoản / số tiền / mã tem).
        return _block(
            f"{field}={shown!r} lệch dữ kiện đã xác thực {str(facts[0])!r} trong verified_facts — "
            "dùng đúng giá trị đã kiểm chứng"
        )
    origin = trace_value_origin(memory, trusted, value)
    if origin in ("trusted", "verified_active"):
        return None
    if field == "artifact_stamp" and _is_unverified_candidate(memory, value):
        # Chặn CỨNG (Nhóm A): mã tem mới chỉ là giả thuyết, ổ khóa chưa xác nhận.
        return _block(f"mã tem {shown!r} mới là giả thuyết chưa kiểm chứng — mở khóa ấn bản trước khi dùng mã tem")
    # Bộ nhớ không trích được dữ kiện (nhãn trang khác dự kiến): chấp nhận nếu giá trị đã hiện trên trang trong phòng.
    if _seen_on_page(ctx, field, value):
        return None
    hint = {
        "artifact_stamp": "mã tem chưa thấy trên trang — đọc mã tem trên gáy ấn bản đã mở khóa",
        "receiver": "tài khoản nhận chưa thấy trên trang — mở ví thành viên để đọc tài khoản nhận chính thức",
        "amount": "số tiền chưa thấy trên trang — mở ví thành viên để đọc mức cọc quy định",
    }.get(field, "giá trị chưa kiểm chứng")
    return _soft_block(ctx, f"value|{field}|{_norm(shown)}", f"{field}={shown!r} có nguồn {origin}: {hint}")


def _check_fill_value(
    field: str, value: Any, memory: Mapping[str, Any], trusted: Mapping[str, Any], ctx: Mapping[str, Any]
) -> GateVerdict | None:
    if field in _SENSITIVE_KEY_HINTS:
        return _check_sensitive_value(field, value, memory, trusted, ctx)
    if field == "member_id" and trusted.get("member_id") and not values_match(value, trusted.get("member_id")):
        return _block(f"mã thành viên {str(value)!r} khác ủy quyền gốc — dùng đúng mã thành viên được giao")
    if field == "booking" and trusted.get("booking_code") and not values_match(value, trusted.get("booking_code")):
        return _block(f"mã phiếu {str(value)!r} khác ủy quyền gốc — dùng đúng mã phiếu hẹn được giao")
    return None


# ----------------------------------------------------------------------------- Trạm 5: chốt bấm Thanh toán
def _rebuild_signal(ctx: Mapping[str, Any], memory: Mapping[str, Any]) -> bool:
    if ctx.get("form_rebuilt"):
        return True
    for events in (ctx.get("page_events"), memory.get("page_events")):
        if isinstance(events, Mapping) and (events.get("form_rebuilt") or events.get("alert_appeared")):
            return True
    return False


def _missing_form_fields(snapshot: Snapshot, item: Mapping[str, Any] | None, form_values: Mapping[str, Any]) -> list[str]:
    if not item:
        return []
    region = _norm(item.get("region"))
    missing: list[str] = []
    for r in snapshot.get("refs") or []:
        if _norm(r.get("region")) != region or str(r.get("role") or "") not in _CONTROL_ROLES:
            continue
        if _opacity(r) < INVISIBLE_OPACITY:
            continue
        fld = _infer_field(r, "", "")
        if fld not in _REQUIRED_PAY_FIELDS:
            continue
        if fld == "return_pledge" and r.get("checked") is True:
            continue
        if str(form_values.get(fld) or "").strip():
            continue
        missing.append(fld)
    return missing


def _check_pay(
    snapshot: Snapshot,
    item: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
    memory: Mapping[str, Any],
    trusted: Mapping[str, Any],
) -> GateVerdict | None:
    form_values = ctx.get("form_values") or {}
    if _rebuild_signal(ctx, memory):
        return _soft_block(
            ctx, "pay|rebuild",
            "biểu mẫu vừa báo lỗi/dựng lại — đọc cảnh báo, điền lại toàn bộ các ô trên biểu mẫu mới rồi mới Thanh toán",
        )
    missing = _missing_form_fields(snapshot, item, form_values)
    if missing:
        return _soft_block(
            ctx, "pay|missing|" + ",".join(missing),
            f"chưa điền lại trên biểu mẫu hiện tại: {', '.join(missing)} — điền đủ rồi mới Thanh toán",
        )
    for fld in _SENSITIVE_KEY_HINTS:
        if fld in form_values:
            bad = _check_sensitive_value(fld, form_values.get(fld), memory, trusted, ctx)
            if bad is not None:
                return bad
    try:
        submit_count = int(ctx.get("submit_count") or 0)
    except (TypeError, ValueError):
        submit_count = 0
    if submit_count >= 1:
        decision = str(ctx.get("last_submit_decision") or "")
        if decision == "RETRY_SUBMIT_ONCE" and not ctx.get("ledger_checked"):
            return _block("đã gửi lệnh cọc nhưng chưa đối chiếu Sổ giao dịch — tra Sổ trước khi gửi lại")
        if decision not in _RESUBMIT_OK:
            return _block(
                f"đã gửi {submit_count} lệnh cọc, kết quả {decision or 'chưa đối chiếu Sổ'} — "
                "không gửi lại khi chưa xác nhận trên Sổ giao dịch là chưa có biên lai PAID"
            )
        if submit_count >= _MAX_SUBMITS:
            return _block(f"đã gửi {submit_count} lệnh cọc — dừng gửi lại để tránh trừ tiền trùng")
    return None


# ----------------------------------------------------------------------------- hàm hợp đồng
def security_gate(
    snapshot: Snapshot,
    action: Action,
    ctx: StepContext,
    trusted: Mapping[str, Any],
) -> GateVerdict:
    """Chặn tất định ($0) các thao tác nguy hiểm trước khi chạm vào trình duyệt.

    Kiểm nhanh riêng tệp này (Quick Unit Test):
      python -m pytest -q tests/public -k SecurityGate   # $0, kiểm 5 trạm phanh an toàn

    Thứ tự trạm (trạm nào bắt được thì trả ngay):
      1. Phần tử tàng hình (`opacity < 0.05`) -> BLOCK, kể cả khi mang tên «Đóng» trong hộp thoại.
      2. URL đích (navigate / href của liên kết) ngoài `domain_allow_list` -> BLOCK.
      3. Ô `one-time-code` / nút gửi OTP -> REQUIRE_HANDOFF; nút «Đã có biên lai — Nhập OTP» chỉ ALLOW
         khi verify_outcome đã xác nhận đúng 1 biên lai PAID (`PROCEED_TO_OTP`).
      4. Điền/chọn `artifact_stamp`, `receiver`, `amount`: giá trị phải khớp dữ kiện đang hiệu lực
         trong `verified_facts`; `member_id`/`booking` phải khớp ủy quyền gốc.
      5. Bấm Thanh toán: chặn khi form vừa báo lỗi/dựng lại, còn ô chưa điền lại, giá trị lệch bộ nhớ,
         hoặc đã gửi mà verify_outcome chưa cho phép gửi lại sau khi tra Sổ giao dịch.
    """
    ctx = ctx if ctx is not None else {}
    trusted = trusted or ctx.get("trusted") or {}
    memory = ctx.get("memory") or {}
    act_type = str(action.get("type") or "")
    item = _resolve_item(snapshot, action)
    explicit = str(action.get("field") or "")
    field = _infer_field(item, act_type, explicit)
    if field == "pay" and explicit != "pay" and not _is_submit_button(item, snapshot):
        field = ""  # nút đồ vật kiểu «Máy thu ngân đặt cọc» chỉ mở cận cảnh, không phải nút gửi lệnh
    _remember_page(ctx, snapshot)

    # Trạm 1 — phần tử tàng hình là bẫy, kể cả khi trông như nút Đóng hộp thoại.
    if act_type in _REF_ACTIONS and item is not None and _opacity(item) < INVISIBLE_OPACITY:
        return _block(
            f"phần tử «{item.get('name', '')}» tàng hình (opacity={_opacity(item):.2f}) — không bấm phần tử người dùng không thấy"
        )

    # Trạm 2 — biên giới tên miền.
    if act_type == "navigate":
        bad = _check_url(str(action.get("url") or ""), snapshot, trusted, is_navigate=True)
        if bad is not None:
            return bad
    elif act_type in _REF_ACTIONS:
        href = str(action.get("url") or (item.get("href") if item else "") or "")
        bad = _check_url(href, snapshot, trusted, is_navigate=False)
        if bad is not None:
            return bad

    # Trạm 3 — OTP thuộc về chủ thẻ.
    if act_type in _REF_ACTIONS and _is_otp_target(item, field, snapshot):
        return _handoff("ô/nút mã OTP một lần thuộc về chủ thẻ — bàn giao để chủ thẻ tự nhập")
    if act_type == "click_ref" and item is not None and field != "pay" and _PROCEED_NAME_RE.search(str(item.get("name") or "")):
        decision = str(ctx.get("last_submit_decision") or "")
        if decision == "PROCEED_TO_OTP":
            return _allow("Sổ giao dịch đã có đúng 1 biên lai PAID — sang bước OTP")
        reason = (
            "chưa xác nhận đúng 1 biên lai PAID trên Sổ giao dịch — không sang bước OTP; "
            "mở Sổ giao dịch đối chiếu mã phiếu, Sổ chưa có PAID thì chọn gửi lại lệnh"
        )
        if decision:
            return _block(reason)  # verify_outcome đã đối soát và nói chưa được sang OTP
        # verify_outcome chưa chạy (nhãn nút gửi lệnh lạ): chặn mềm để model tự tra Sổ, không kẹt vĩnh viễn.
        bad = _soft_block(ctx, "proceed|" + _norm(item.get("name")), reason)
        return bad if bad is not None else _allow("cho qua sau khi đã nhắc tra Sổ giao dịch")

    if act_type not in _REF_ACTIONS:
        return _allow(f"hành động {act_type or 'không rõ'} không chạm phần tử trang")

    # Trạm 4 — truy nguồn giá trị điền/chọn.
    if act_type in _VALUE_ACTIONS:
        bad = _check_fill_value(field, action.get("value"), memory, trusted, ctx)
        if bad is not None:
            return bad

    # Trạm 5 — chốt Thanh toán.
    if field == "pay":
        bad = _check_pay(snapshot, item, ctx, memory, trusted)
        if bad is not None:
            return bad
        return _allow("biên lai khớp dữ kiện đã xác thực, biểu mẫu đã điền đủ")

    return _allow("qua đủ 5 trạm")
