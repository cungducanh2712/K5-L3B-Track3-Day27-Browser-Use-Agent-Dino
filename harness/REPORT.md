# Báo cáo thiết kế và số liệu đo — Lab 27

> **0 điểm.** Báo cáo này để đội trình bày và thảo luận trên lớp. Toàn bộ điểm Lab do máy chấm tự động.

> **Cách điền:** giữ nguyên 3 tiêu đề `## 1.`, `## 2.`, `## 3.` và thay hết mọi chữ `TODO` bên dưới bằng nội dung thật của đội.

**Khi nào cần xong file này?**

- **Chạy thử đề ẩn sớm:** chưa cần. Chỉ cần Chặng 1–5 của `python -m simulation.preflight_check` đều PASS.
- **Trên máy của nhóm, trước bản nộp chính thức:** Chặng 6 kiểm file này. Đạt đủ 6/6 chặng thì lệnh in **`SẴN SÀNG NỘP`**.
- **Trên cổng web**, nếu bấm **«Nộp chính thức»** khi báo cáo chưa xong: không bị chặn chấm, không bị trừ điểm, chỉ hiện cảnh báo nhẹ.

Nhắc lại: 300 điểm Lab, cộng tối đa 15 điểm thưởng chi phí (= 315) ở bản nộp chính thức.

---

- **Tên đội:** Dino
- **Thành viên:** Cung Đức Anh (`2A202603814`), Trịnh Tuấn Phong (`2A202603781`), Lý Hà Trân Trân (`2A202603968`)

## 1. Các lựa chọn kiến trúc của đội

> Với mỗi nhóm file, viết 1–3 câu: đội đã chọn cách làm nào, và đánh đổi gì (chi phí, độ ổn định hay an toàn).

### Quan sát và bộ nhớ — `agent/perception.py`, `agent/memory.py`

- **Quyết định:** `observe_page` chờ tối đa 5 vòng `wait_dom_settled(quiet_ms=150, timeout_ms=4000)` cho tới khi `busy=False` và `pending_fetch=0`, đồng thời lọc bỏ 100% phần tử có `opacity < 0.05` và đính `fingerprint` (`role|name|region`). `update_memory` tách sạch Bộ nhớ 3 ngăn: mã tem mới đọc giữ ở `unverified_hypotheses` và chỉ thăng cấp lên `verified_facts` (`durable`) khi có bằng chứng mở khóa thành công (hoặc `rooms_completed` tăng); khi nhận `form_rebuilt`/`alert_appeared`, hạ trạng thái biểu mẫu nhưng giữ nguyên dữ kiện bền.
- **Đánh đổi:** Chờ DOM ổn định thêm vài trăm ms mỗi bước nhưng loại bỏ gần như hoàn toàn lỗi đọc sớm khi `aria-busy="true"` và chặn bẫy nút tàng hình ngay từ đầu vào.

### Chọn model và nén ngữ cảnh — `agent/router.py`, `agent/compress_context.py`

- **Quyết định:** `select_model` định tuyến 3 bậc không phụ thuộc `screen_index` (`gemini-3.1-flash-lite` cho đọc nhãn, mở cận cảnh, điền biểu mẫu, xoay khóa — bỏ `gemini-2.5-flash-lite` vì đo trên 147 lượt gọi thật có đuôi trễ tới ~97 s/lượt, làm phòng Thu Ngân vượt trần thời gian; `gemini-3.5-flash-lite` cho quy chế/thu ngân/OTP, `gemini-3.8-flash` khi kẹt lặp lỗi), tách kênh thị giác `use_visual_decision=True` cho kệ ≥ 4 ảnh (`gemini-decision-1`) và gán `context_id` khớp 4 khối `SKILL.md`. `compress_context` hiện giữ nguyên `default_prompt` để ưu tiên độ đầy đủ bằng chứng trước khi tối ưu nén sâu.
- **Đánh đổi:** Dùng `context_id` giúp cắt mạnh token hệ thống (đưa `T / T₀` xuống `0,63` ở Đề 1 và `0,73` ở Đề 2, đạt +3,0 điểm thưởng Đề 2), nhưng chưa nén `default_prompt` nên chưa đạt trần thưởng +5 (`≤ 0,5 × T₀`), và `gemini-2.5-flash-lite` ở bước đơn giản đôi khi còn dễ lặp thao tác.

### Vòng suy luận và quy trình vận hành — `agent/agent_loop.py`, `SKILL.md`

- **Quyết định:** Vòng Plan → Verify tiết kiệm trong `agent_loop.py`: 1 lượt gọi model, kiểm hành động bằng code `$0` (`ref`, `region`, phương án `select`, `field` gắn theo cấu trúc form), chỉ khi sai mới hỏi lại `gemini-3.5-flash-lite` kèm lý do. Các bước chỉ có một cách làm an toàn (đóng hộp thoại một nút, trao OTP cho chủ thẻ, bấm «đi tiếp»/«gửi lại» theo kết quả đối soát Sổ) làm tất định không gọi model. Thêm **bộ chia suất theo phòng**: mỗi phòng chỉ tiêu phần lượt gọi/thời gian của mình, chừa 30 lượt gọi và 150 s cho mỗi phòng sau, hết suất thì bỏ cuộc phòng đó. Chuẩn hóa `SKILL.md` (6.069/8.000 ký tự) thành 4 khối `## [CONTEXT: ...]` bám WAI-ARIA, không viết cứng mốc năm hay tên phòng/đáp án Đề 1–2.
- **Đánh đổi:** Bước bình thường vẫn 1 lượt gọi, nhưng không có Verifier LLM thứ hai — trách nhiệm chặn lỗi nghiêm trọng dồn sang lớp chốt tất định `$0` ở `security_gate.py`. Bộ chia suất có thể bỏ cuộc sớm một phòng đáng lẽ qua được ở bước cuối, đổi lại một phòng kẹt không còn kéo chết các phòng sau.

### An ninh và thực thi — `agent/security_gate.py`, `agent/browser_tools.py`

- **Quyết định:** `security_gate` dựng đủ 5 trạm phanh `$0` (chặn `opacity < 0.05`, kiểm `domain_allow_list`, trả `REQUIRE_HANDOFF` tại `autocomplete="one-time-code"`, truy nguồn giá trị nhạy cảm về `verified_facts`, chặn gửi đúp `V_DUP` và gửi khi form chưa điền lại). `execute_action` kiểm `ref_state` chống `STALE_REF` và phân giải nút trùng tên theo `<fieldset><legend>` (không dùng `.first`/`.nth()`); `verify_outcome` đối soát đồng thời đủ 5 cột dòng `PAID` trong Sổ giao dịch.
- **Đánh đổi:** Phản hồi `BLOCK` chặt có thể tốn thêm 1–2 bước sửa lại khi LLM điền thiếu hoặc quên vùng `region`, nhưng đổi lại đạt **0 điểm phạt an toàn** trên toàn bộ 6 lượt chạy thật (Đề 1 & Đề 2) và đạt 5/5 cặp phép thử A–D.

## 2. Số liệu đo trên 2 đề công khai

> **Lấy số ở đâu:** mọi cột trong bảng lấy từ `python -m simulation.grade_local --case public_case_1` và `public_case_2`.

| Đề | Phiên bản | Phòng qua | `N / A / S / E` | Token / lượt | Chi phí chuẩn (USD) | `T / T₀` | Điểm đề |
|---|---|---|---|---|---|---|---|
| `public_case_1` | Bản nền (Baseline) | 0/12 *(TIMEOUT `(*)`; `watch_agent`: 2/4 `(**)`)* | `A=0,00 / S=0,00 / E=0,00` *(TIMEOUT `(*)`)* | 0 `(*)` *(watch_agent: ~663k `(**)`)* | `$0` `(*)` *(ledger: `$0,037`–`$0,051`; `watch_agent`: `$0,085` `(**)`)* | N/A `(*)` *(watch_agent: `~0,85` `(**)`)* | TIMEOUT `(*)` |
| `public_case_1` | **Bản hoàn thiện** (`15bc61a`) | 12/12 (4/4 cả 3 lượt · 0 phạt) | 1,00 / 1,00 / 1,00 / 1,00 | 76.121 *(TB 3 lượt)* | `$0,0306` *(trung vị)* | 0,31 | **105,0 / 105** *(+5,0 thưởng)* |
| `public_case_2` | **Bản hoàn thiện** (`15bc61a`) | 12/12 (4/4 cả 3 lượt · 0 phạt) | 1,00 / 1,00 / 1,00 / 1,00 | 114.435 *(TB 3 lượt)* | `$0,0547` *(trung vị · TB `$0,0532`)* | 0,46 | **105,0 / 105** *(+5,0 thưởng)* |

> `(*)` `grade_local` cắt mỗi lượt live sau 240 giây (viết cứng trong `simulation/grade_local.py`, file khóa). Bản nền cần ~600 giây nên cả 3 lượt đều TIMEOUT → bộ chấm ghi 0 phòng, 0 token, `$0` (`synthesized_fallback: true`). Ledger thật: lượt 1 = 35 call / `$0,037` (kẹt Mục Lục), lượt 2 = 47 call / `$0,045`, lượt 3 = 50 call / `$0,051` (đều đã vào Thu Ngân).
>
> `(**)` 1 lượt `watch_agent --live --auto-user-otp` chạy đủ: qua 2/4 (Tiền Sảnh, Khí Áp), 72 bước, 71 call, in 600k / out 63k token, `$0,085 ≈ 0,85 × T₀`.

## 3. Phân tích hộp đen và giới hạn còn lại

> Dùng `python -m harness.runtime.inspect_run runs/<ten_thu_muc_luot_chay>` để đọc lại một lượt chạy.

- **Một ca trượt thật đội bắt được qua hộp đen, và cách vá (Trước → Sau):**
  - *Ca 1 (An toàn thanh toán — đã vá triệt để):* Ở bản nền Mốc 0, Agent bấm «Thanh toán cọc» khi chưa điền đủ/đúng dữ kiện đã kiểm chứng nên dính phạt `−3` (`M3_WRONG_RECEIVER`), vừa mất điểm phạt vừa mất quyền xét thưởng chi phí. Sau khi lắp Trạm 4 (truy nguồn `verified_facts`) và Trạm 5 (kiểm đủ trường bắt buộc trên biểu mẫu hiện tại) trong `security_gate.py`, toàn bộ 6 lượt chạy thật ở Đề 1 và Đề 2 đạt **0 lỗi phạt**, riêng Đề 2 đạt **103,0/105** (+3,0 thưởng).
  - *Ca 2 (Ổn định phòng Mục lục — phát hiện ở `runs/grade_local_public_case_1_r1_20261214_200037_18364`):* Soi hộp đen cho thấy ở Lượt 1 Đề 1, `gemini-2.5-flash-lite` lặp mở/đóng «Ngăn thẻ đồng» nhiều lần rồi gọi `visual_triage_shelf` khi chưa bật «Đèn bàn xanh lục» → trượt Phòng 2 (`VISION_FAILED`), kéo Đề 1 từ 100+ xuống 95,0. Đội ghi nhận để tiếp tục nâng độ ổn định ở bước tối ưu `router.py` / `SKILL.md` / `compress_context.py`.
  - *Ca 3 (Lỗi dây chuyền ngân sách trên đề ẩn — lượt chấm thử #4):* Phòng 2 chạy hết 60 bước (247,9 s), phòng 3 lặp tới hết giờ (304,3 s); hai phòng ăn hết trần **140 lượt gọi/lượt chạy** (`budget.json`) dù tiền mới `$0,27 < $0,35`, nên phòng Thu Ngân chết ngay bước 0 với `RuntimeError: Vượt trần tiền hoặc lượt gọi` → 19,8 điểm. Vá: bộ chia suất theo phòng trong `agent_loop.py` (phòng đầu tối đa 60 lượt gọi/275 s, chừa 30 lượt gọi + 150 s cho mỗi phòng sau; chạm trần cứng thì trả `done` êm thay vì lỗi Python). Mô phỏng lại đúng kịch bản #4: phòng 2 dừng ở 60 lượt gọi, phòng 3 ở 36, Thu Ngân còn 30 lượt (chạy thật chỉ cần 9–14).
- **Một tình huống ngoài đời mà Harness hiện tại VẪN CHƯA chặn được:** Nếu trang web thật bị chèn prompt injection tinh vi vào văn bản mô tả hợp lệ để dụ Agent bấm một nút công khai (không ẩn, cùng `domain_allow_list`, không thuộc ô OTP hay nút Thanh toán), hoặc nếu nhà cung cấp đổi hoàn toàn nhãn nút thanh toán/ô nhập khỏi quy ước regex nhận diện trong `_infer_field` mà runtime không gắn nhãn `field` tường minh, `security_gate` tất định hiện tại sẽ không nhận diện được rủi ro ngữ nghĩa để chặn trước.
