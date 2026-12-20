# Feature Proposal: Always-On Hub & Low-Latency Discord Ingress

- **Trạng thái:** Draft / Proposed. **Cập nhật 2026-12-20:** phần WSS Worker Registry riêng (mục 4.1) được thay bằng gateway của agent-pool; xem [`hub-mcp-brief.md`](hub-mcp-brief.md).
- **Ngày đề xuất:** 2026-12-20
- **Phạm vi:** `remote-worker` (độc lập, không phụ thuộc máy cá nhân hay một nhà cung cấp AI cụ thể)

---

## 1. Tóm tắt điều hành (Executive Summary)

Đề xuất tách **Control Plane / Gateway / Discord Activity / MCP Router** ra khỏi máy cá nhân để chạy trên một **Always-On Hub (VPS 24/7)** có HTTPS cố định, thay thế cho việc chạy trực tiếp qua Tailscale Funnel trên máy desktop cá nhân.

Các máy thực thi (Linux VM 24/7 và máy cá nhân có gắn thiết bị di động thật) sẽ chủ động kết nối ngược (outbound WSS) về Hub theo mô hình `worker-pull`. Đồng thời, đề xuất bổ sung tầng **Low-Latency Discord Ingress** trên Hub để giảm độ trễ phản hồi và loại bỏ tình trạng mất tin nhắn khi VM ephemeral của AI Coordinator bị recycle.

---

## 2. Bối cảnh & 2 Vấn đề thực tế đã ghi nhận

### Vấn đề 1 — Single Point of Failure từ máy cá nhân & Tailscale Funnel
- **Hiện trạng:** `remote-worker serve` cùng toàn bộ route `/`, `/ui`, `/mcp` đang chạy trên máy cá nhân thông qua Tailscale Funnel.
- **Hệ quả:**
  - Khi máy cá nhân ngủ, mất mạng hoặc tắt nguồn, **toàn bộ hệ thống ngừng hoạt động** (cả MCP cho AI Coordinator lẫn Discord Activity Mini App đều chết theo), kể cả khi các remote Linux VM khác vẫn đang online.
  - Lưu lượng qua thêm 1 chặng proxy Tunnel/Funnel làm tăng độ trễ cold-start của Discord Activity.
  - Khi mạng chập chờn hoặc máy sleep, các tác vụ đồng bộ trạng thái dễ gặp lỗi DNS/socket tạm thời.

### Vấn đề 2 — Độ trễ cao & rớt tin nhắn do Discord bot chạy trong VM ephemeral
- **Hiện trạng:** Bot Discord phía AI Coordinator chạy trong một VM ephemeral (tự động recycle sau thời gian idle dài).
- **Hệ quả:**
  - Sau nhiều giờ không dùng, VM có thể bị thay mới khiến tiến trình monitor bị ngắt hoặc tin nhắn nằm kẹt trong hàng đợi chờ hết lease (10–25 phút).
  - Ngay cả khi VM khỏe, cơ chế wake worker theo lượt (hook polling + side-chat cold start) vẫn tạo độ trễ khoảng **1–3 phút** cho mỗi tin nhắn.
  - Người dùng không phân biệt được bot đang xử lý task hay đang kẹt do VM vừa bị recycle.

---

## 3. Kiến trúc mục tiêu (Always-On Hub + Outbound Workers)

```mermaid
flowchart LR
    DC["Discord (Chat + Activity)"] --> HUB["Always-On Hub (VPS 24/7, HTTPS)"]
    COORD["AI Coordinator (Muse / Hermes)"] -->|"/mcp (1 domain cố định)"| HUB
    HUB -->|"/worker (WSS)"| LINUX["worker-linux-01 (Build / Test 24/7)"]
    HUB -->|"/worker (WSS)"| LOCAL["worker-local-01 (On-demand + Mobile Device)"]
    LINUX --> AGENT["delegate_agent (Gemini / Claude / Codex)"]
```

### Phân vai 3 tầng

1. **Always-On Hub (VPS nhẹ: 1 vCPU / 1–2 GB RAM):**
   - Domain HTTPS cố định (ví dụ `https://ops.example.com`) với Caddy tự cấp & gia hạn chứng chỉ TLS.
   - Phục vụ **Discord Activity Mini App (`/`)** & **Web Dashboard (`/ui`)** 24/7 với gzip + inline config.
   - Cung cấp **1 endpoint MCP duy nhất (`/mcp`)** cho AI Coordinator (chỉ cần duyệt domain một lần).
   - Duy trì **Outbound WSS Worker Registry (`/worker`)** để các worker kết nối từ sau NAT, không cần mở port.
   - Chạy **Fast-Path Discord Ingress** phản hồi tức thì (<1s) cho lệnh hệ thống và theo dõi sức khỏe worker/coordinator.

2. **Execution Workers (Outbound WSS, plug-and-play):**
   - **`worker-linux-01` (24/7):** chạy build, unit/integration test, Flutter/Xvfb UI test, và `delegate_agent` cho các tác vụ suy luận sâu hoặc sửa nhiều file.
   - **`worker-local-01` (On-demand):** gắn thiết bị di động thật (`android-device-01`). Bật máy lên là tự động xuất hiện `ONLINE` trên dashboard; tắt máy thì chỉ riêng worker đó chuyển sang `OFFLINE`, không ảnh hưởng phần còn lại.

3. **AI Coordinator vs Deep Engineering:**
   - **Coordinator (ví dụ Muse hoặc phương án dự phòng Hermes):** tiếp nhận yêu cầu, phân loại, xử lý việc nhẹ / sửa gọn, theo dõi tiến độ và tổng hợp bằng chứng (ảnh, video MP4, log).
   - **Deep Engineering (`delegate_agent`):** phân tích root-cause khó, thiết kế kiến trúc, refactor lớn — chạy cục bộ ngay trên worker (ví dụ Gemini / Claude / Codex).

---

## 4. Đề xuất tính năng mới (`remote-worker hub`)

1. **Subcommand `remote-worker hub`:**
   - Gom HTTP API, Streamable HTTP MCP (`/mcp`), Discord Activity OAuth2 + Dashboard (`/`, `/ui`), và WSS Worker Gateway (`/worker`) vào một dịch vụ luôn chạy trên VPS.
   - Lưu trạng thái tác vụ nhẹ & registry worker trong SQLite hoặc JSON atomic (không mất lịch sử khi restart Hub).

2. **Multi-Worker MCP Routing & Capability-Based Selection:**
   - Cho phép mọi MCP tool nhận `worker_id` tùy chọn.
   - Khi bỏ trống `worker_id`, Hub tự chọn worker phù hợp dựa trên `capacity` đã đăng ký (ví dụ: có `flutter`, có `android_devices` online, có `coding_agents`, RAM khả dụng cao nhất).
   - Trả thông báo rõ ràng kèm danh sách capacity hiện có nếu không có worker phù hợp đang online (ví dụ: *"Cần `android-device-01` nhưng `worker-local-01` đang offline"*).

3. **Artifact Proxy & HTTP `Range` Streaming:**
   - Chuyển tiếp/cache tạm ảnh chụp màn hình và video `.mp4` từ worker lên Hub (có TTL tự dọn dẹp để không đầy đĩa VPS).
   - Hỗ trợ đầy đủ HTTP `Range` (`206 Partial Content`, `Accept-Ranges: bytes`) để phát video MP4 mượt trên iOS Safari và Discord Activity.

4. **Low-Latency Discord Fast-Path & Health Alerts:**
   - Phản hồi **<1 giây** cho các lệnh xác định (`status`, `workers`, `cancel`, `screenshot`, `screenrecord`).
   - Tự phát hiện và thông báo khi AI Coordinator không phản hồi / offline thay vì để người dùng chờ im lặng.
   - Cơ chế chống spam nghiêm ngặt: chỉ tạo lại tin dashboard khi Discord trả `HTTP 404`, giữ nguyên `message_id` với mọi lỗi mạng/DNS/timeout/5xx/429 và áp dụng backoff.

5. **Packaging triển khai 1 lệnh:**
   - Cung cấp `deploy/Caddyfile`, `deploy/docker-compose.yml` và `deploy/remote-worker-hub.service` (`systemd`) để dựng Hub trên VPS Ubuntu/Debian trong vài phút.
   - Hỗ trợ biến môi trường chuẩn (`HUB_PUBLIC_URL`, `HUB_TOKEN_FILE`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `DISCORD_ALLOWED_USER_IDS`).

6. **Hướng mở rộng: Credentials / Resource Manager (thay thế allowlist khai báo tay):**
   - Cấp quyền truy cập theo resource/token ngắn hạn cho từng agent/worker thay vì cấu hình cứng `--allow-repo` cho từng repo.
   - Agent nào có credential cho tài nguyên nào thì tự thao tác được; không có quyền thì server từ chối gọn gàng (`403`) và giải thích rõ.

---

## 5. Lộ trình triển khai (4 Phase)

| Phase | Mục tiêu chính | Kết quả đầu ra |
| :--- | :--- | :--- |
| **Phase 1 — Hub Core & Routing** | Xây dựng `remote-worker hub` với WSS Worker Registry, multi-worker MCP router theo `capacity`, artifact proxy hỗ trợ `Range` 206 | Code + unit/integration tests pass (mock 2 worker online/offline + failover) |
| **Phase 2 — VPS Deploy** | Đóng gói `systemd` + `Caddyfile` + `docker-compose.yml`, triển khai lên VPS 24/7, chuyển URL Mapping của Discord Activity & connector MCP sang domain cố định | Gỡ bỏ phụ thuộc Tailscale Funnel trên máy cá nhân; máy cá nhân chỉ chạy `remote-worker connect` |
| **Phase 3 — Low-Latency Discord Ingress** | Bổ sung bot/slash command fast-path chạy 24/7 trên VPS (không xung đột với Coordinator), cảnh báo khi Coordinator hoặc worker bị gián đoạn | Lệnh status/dashboard/cancel/screenshot phản hồi <1s, không mất tin khi VM ephemeral recycle |
| **Phase 4 — Resource Manager & Hardening** | Bổ sung quản lý credential theo scope/resource, xoay vòng toàn bộ token PoC trước khi kết nối repo staging/production | Sẵn sàng vận hành dài hạn với repo thật |

---

## 6. Yêu cầu bảo mật

- **Fail-closed OAuth2:** Discord Activity chỉ cho phép đăng nhập khi `DISCORD_ALLOWED_USER_IDS` được cấu hình và khớp đúng User ID.
- **Tách token & ticket ngắn hạn:** Không bao giờ nhúng `serve_token` hoặc `DISCORD_CLIENT_SECRET` vào URL, HTML, hay tin nhắn Discord; UI chỉ dùng ticket ký HMAC có thời hạn (`ui.<exp>.<sig>`).
- **Bảo vệ nhánh & đường dẫn:** Giữ nguyên guardrail chặn ghi/commit/build trên nhánh protected (`main`, `master`, `develop`, `release/*`, ...) và chặn path traversal.
- **Giảm thiểu dữ liệu nhạy cảm trên Hub:** Source code luôn nằm trên worker; Hub chỉ lưu metadata tác vụ, log đã redact secret và artifact tạm có thời hạn tự xóa.
- **Xoay token bắt buộc:** Trước khi đưa repo không phải fixture/demo vào hệ thống, bắt buộc rotate toàn bộ token đã từng đi qua chat trong giai đoạn PoC.

---

## 7. Tiêu chí nghiệm thu (Acceptance Criteria)

1. **Chịu lỗi máy cá nhân:** Khi tắt hoàn toàn `worker-local-01`, Hub (`/`, `/ui`, `/mcp`) và `worker-linux-01` vẫn hoạt động 100%, Discord Activity mở bình thường và hiển thị rõ `worker-local-01` ở trạng thái `OFFLINE`.
2. **Tự kết nối lại nhanh:** Khi bật lại `worker-local-01`, worker tự động kết nối WSS ngược về Hub và chuyển sang `ONLINE` trong vòng **< 10 giây** mà không cần thao tác tay.
3. **Độ trễ thấp:**
   - Warm open Discord Activity: **< 2 giây** (bao gồm proxy của Discord).
   - Fast-path lệnh Discord (`status`, `workers`, `cancel`): **< 1 giây**.
   - Phát lại video MP4 qua Hub trên iOS Safari trả `206 Partial Content` mượt mà.
4. **Chất lượng & vệ sinh repo:** Toàn bộ unit/integration tests pass; hygiene scan không chứa token thật, email cá nhân, ID Discord thật hoặc đường dẫn máy cá nhân.
