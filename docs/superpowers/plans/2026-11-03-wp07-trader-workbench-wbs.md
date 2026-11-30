# WBS WP-07 — Trader Workbench, tín hiệu Telegram và dữ liệu lịch sử

**Ngày:** 2026-11-03 · **Trạng thái:** đang triển khai theo yêu cầu người dùng · **Chế độ:** PAPER/đọc dữ liệu; không route order. <br>
**Thiết kế:** [Trader Workbench design](../specs/2026-11-03-trader-workbench-design.md). <br>
**Nền:** WP-02 PAPER/replay, MB-06 reports, MB-07a Telegram binding, WP-05 rights registry, WP-06 manifest/fold contracts.

## Mục tiêu sản phẩm

Một trader có thể xem từng quyết định/vị thế trên chart responsive, hiểu chính xác vì sao candidate được phát và vì sao vị thế đóng; theo dõi tín hiệu Telegram mà không chạy PAPER hoặc gửi lệnh; chuẩn bị bộ dữ liệu lịch sử có lineage/chất lượng để backtest và chỉ dùng làm dữ liệu demo khi source grant cho phép mục đích đó. Mọi màn hình admin/report dùng tiếng Việt và có bố cục mobile.

## WBS

### WP-07A — Trade chart và giải thích quyết định

1. Tự lưu TradingView Lightweight Charts kèm giấy phép/attribution; chỉ dùng internal OHLCV.
2. Bổ sung close event chứa exit reason, exit fill key, bar key/time và rule/decision provenance; giữ append-only/idempotent.
3. Report query dựng timeline từ entry/exit fills, decision candidate/evidence, stop update và cost ledger; mọi record được scope theo workspace/bot/account.
4. Chart hiển thị side, entry/average fill, exit/partial fill, stop/target nếu có, net/gross P&L, fee/funding/slippage, giờ vào/đóng, strategy release, trigger reason/evidence, exit reason và data-quality cảnh báo.
5. Chart chọn được trade, symbol, timeframe và khoảng thời gian; trade detail dùng marker + panel/tables, không phụ thuộc hover; JSON/ledger detail vẫn truy cập được.
6. Responsive ở 360–1440px, keyboard/focus/touch, text tiếng Việt, chart lỗi/thiếu nến có fallback rõ ràng.
7. Dashboard marker có mô tả ngắn; rê chuột/chạm marker mở giải thích đủ thời điểm, P&L, chiến thuật, trigger, lý do đóng. Có danh sách keyboard/screen-reader dùng được cho 50 trade gần nhất; tránh nhồi câu dài vào marker.

**Acceptance:** giá/giờ marker khớp ledger; chart không đoán trường thiếu; exit reason khớp event idempotent; authorization giữ nguyên; dashboard/report dùng cùng chart library, có chú giải tương tác và danh sách thay thế mobile. Mốc entry/exit và P&L ngắn nằm trên chart; nguyên nhân đầy đủ hiển thị bằng panel/list liên kết cùng mốc, không phụ thuộc hover.

**Kiểm chứng trình duyệt (2026-11-03):** Playwright mở report của trade PAPER đã đóng, chọn chart 5m, rê chuột trực tiếp qua vùng marker và xác nhận panel hiện cả giải thích entry/exit; chart được kiểm reflow tại 360, 390, 768, 1024 và 1280px, zoom 200% và focus bàn phím. Lượt Chromium desktop: **1 passed**.

**Dashboard snapshot theo bot (04/11/2026):** trang tổng quan cho chọn bot đang bật và từng giao dịch PAPER còn mở, hiển thị runtime, metric theo quote asset và chi tiết ledger. JSON có xác thực, giới hạn một bot, `no-store`; trình duyệt tự làm mới mỗi 5 giây khi tab hiện, giữ snapshot cũ khi lỗi và dừng poll khi quyền bị thu hồi/tab ẩn. “Phiên” ở lát này là trade PAPER đang mở; nguồn là dữ liệu đã lưu, không phải heartbeat, giá Binance hoặc stream market. Playwright trên 390×844 và 1280×800 tạo trade mở qua runtime PAPER, xác nhận ID/chi tiết trên UI và chụp `tests/e2e/evidence/wp07-live-dashboard-{mobile,desktop}.png`; **2 passed**. Đã mở xem cả hai ảnh.

### WP-07B — Chế độ chỉ phát tín hiệu qua Telegram

1. Subscription tường minh theo private chat và bot; allowlist symbol, timeframe, hướng, strategy ID và setup/reason code; danh sách rỗng nghĩa là mọi giá trị. `/start` liên kết chat, `/stop` hủy ngay; cài quiet hours/timezone, cooldown và giới hạn số tín hiệu/ngày.
2. Producer rà soát market stream dùng nến đã đóng, dữ liệu point-in-time và feature quality gate để phát `SharedSignalEvidence`; fan-out chạy strategy đã publish theo từng bot.
   **Live ingest (14/11/2026):** `ingestion-worker` có thể thu nến đóng qua WebSocket `/market` và lấp gap bằng REST, ghi `market_bar` nguồn `BINANCE_USDM` sau rights gate `PAPER_DEMO`; bật bằng `TRADING_BOT_INGESTION_LIVE_SYMBOLS` (mặc định tắt).
   **Live market data — trạng thái 30/11/2026:**

   | Hạng mục | Trạng thái | Ghi chú |
   |---|---|---|
   | Nến đóng qua stream + REST lấp gap → `market_bar` | Xong | `TRADING_BOT_INGESTION_LIVE_SYMBOLS`, `..._TIMEFRAMES` |
   | Mark/index price + funding dự kiến → `market_mark_price` | Xong | Lấy mẫu theo `..._LIVE_MARK_PRICE_INTERVAL_SECONDS` (mặc định 60) |
   | Lệnh thanh lý → `market_liquidation` | Xong | Sàn chỉ đẩy lệnh lớn nhất mỗi giây/symbol; chưa quan sát lệnh thật cho symbol đã bật |
   | Dòng lệnh taker theo phút → `market_trade_flow` | Xong | Gộp từ `@aggTrade`; `is_complete` phân biệt bucket bị cắt |
   | Wrapper REST: giá, ticker, book ticker, premium index, funding info, long/short, taker ratio, kline flow, depth, aggTrades, basis, kline mark/index | Xong | Chỉ tầng adapter |
   | Lưu định kỳ OI, funding đã chốt, long/short, taker ratio, basis vào DB | Xong (poller + retention) | `derivatives_snapshot` có retention 90 ngày (`CRY-345`, `e7f8a9b0c1d2`); cả 5 bảng live-market (`market_funding`, `market_liquidation`, `market_trade_flow`, `market_mark_price`, `market_open_interest`) đã có retention 90 ngày + RLS prune (`CRY-452`/`c9d0e1f2a3b4`, `CRY-453`/`d0e1f2a3b4c5`) |
   | Feature/strategy dùng dữ liệu mới (H10, H12, H13) | Xong (domain/contract, `EXPERIMENTAL_UNVALIDATED`) | Hợp đồng feature point-in-time (`microstructure_features.py`), 3 rule `H10FundingCrowdingReversalRule` (`h10-v1`), `H12OiTakerBreakoutRule` (`h12-v1`), `H13CvdDivergenceExhaustionRule` (`h13-v1`) trong `microstructure_rules.py` nối qua `strategy_registry()`, `FEATURES_BY_RELEASE`, `learning_feature_vector.py`; backtest trên source grant thật còn chờ dữ liệu thật |
   | Diff-depth L2 có sequence (H14) | Xong (domain/contract, `EXPERIMENTAL_UNVALIDATED`) | Stream `"diff_depth"` (`<symbol>@depth@100ms`, `/public`) trong `stream_events.py` & `market_stream.py`, `LocalOrderBook` đồng bộ `U <= lastUpdateId <= u` + kiểm `pu == prev_u` (fail-closed `DESYNCED` khi hở chuỗi hoặc crossed book) trong `diff_depth_book.py`, `H14OrderBookImbalanceRule` (`h14-v1`); thu thập/calibration lịch sử L2 thực địa còn chờ source grant thật |
   | Taker buy volume/trade count trên `market_bar` | Xong | `SIG-0` (`e3a5c7e9f1b4`) đã thêm cột nullable + parser/backfill/repo/chart |
   | Metric freshness/gap, cảnh báo (WP-07E) | Xong (code) | `CRY-376` + readiness đã có `live_market_ingestion`, `live_market_events` |
   | Policy `BINANCE_USDM_REST` mục đích `PAPER_DEMO` cho workspace thật | Chưa | Điều kiện để bật live ingest |

   Bật stream sự kiện bằng `TRADING_BOT_INGESTION_LIVE_EVENTS=mark_price,liquidation,trade_flow` (mặc định tắt).
3. Candidate chỉ được phát sau BotDecision pipeline, không ghi `OrderIntent`, `FillRecord`, `TradeRecord` hoặc reservation. Market-signal producer và Telegram sender tách process/DB role khỏi PAPER runtime; producer chỉ đọc nến đã lưu và ghi evidence/decision/outbox, sender chỉ đọc candidate/subscription và ghi delivery.
4. Event/outbox có decision ID, setup identity, freshness/expiry/invalidation và dedupe; worker rate-limited, retry/dead-letter và receipt/audit.
5. Telegram Bot API sender dùng token từ secret file/provider; redaction, HTTPS, message length/escaping và xử lý 429 `retry_after`.
6. Worker deployment role có DB grants đúng bảng market/evidence/decision/subscription/delivery; không có exchange credential, execution client hoặc ghi quyền order.
7. Dashboard hiển thị trạng thái liên kết, đăng ký, lần gửi cuối, lỗi, dedupe/expired/invalidated và lịch sử; cho phép test message không tạo signal/order.
8. Tùy chọn loại thông báo candidate, invalidation, hết hạn và đóng PAPER trade; có giới hạn tần suất theo chat/bot và nội dung có thể đọc nhanh trên mobile.

**Trạng thái 30/11/2026:** Luồng signal, subscription REST API (`GET/PUT /api/v1/telegram-signals/{bot_id}/subscription` gồm `delivery_policy`), Admin Web UI tiếng Việt (`GET/POST /admin/bots/{bot_id}/telegram-delivery-policy`), delivery dashboard/test message (`CRY-347`), `TelegramRetryMatrix` cho cả signal worker (`CRY-348`) và `TelegramTradeResultWorker`/`TelegramTradeResultRepository` (lọc `PAPER_TRADE_OPENED`/`PAPER_TRADE_CLOSED`, `quiet_hours`, dead-letter lỗi 400/401/403), rate-cap liên-bot theo từng `chat_id` ở tầng queue (`ChatRateCapPolicy`, `SIGNAL_CHAT_HOURLY_CAP`/`SIGNAL_CHAT_DAILY_CAP`, `pg_advisory_xact_lock` theo chat, cấu hình qua `signal_worker_chat_max_messages_per_hour`/`_per_day`) và phát chủ động thông báo vòng đời tín hiệu `INVALIDATION` (`STOP_LEVEL_BREACHED` từ `signal_outcome` hoặc `OPPOSING_CANDIDATE`) / `EXPIRY` (`SIGNAL_EXPIRED_AFTER_SENT`, bảng `telegram_signal_lifecycle_notification` + migration `e2f3a4b5c6d7`) đã có implementation và bằng chứng unit, Playwright desktop/mobile, và PostgreSQL Compose E2E (`test_wp07_telegram_signal.py`). Retention 90 ngày + RLS prune cho `derivatives_snapshot` (`CRY-345`) và cả 5 bảng live-market (`CRY-452`, `CRY-453`; nối tiếp bởi head `e2f3a4b5c6d7`) đã hoàn tất. Lát 3 bổ sung trọn bộ diff-depth L2 sequence synchronizer (`<symbol>@depth@100ms`, `/public`, `DiffDepthEvent`, `LocalOrderBook` kiểm cầu nối `U <= lastUpdateId <= u` và `pu == prev_u`) cùng hợp đồng feature point-in-time và 4 rule `H10`, `H12`, `H13`, `H14` (`EXPERIMENTAL_UNVALIDATED`) trong module riêng `microstructure_features.py`/`microstructure_rules.py` không chạm hash rule cũ, kèm thuật ngữ EN→VI trong `docs/research/glossary-vi.md`. Live ingestion vẫn mặc định tắt; khoảng còn mở ngoài phạm vi code chỉ còn bật `PAPER_DEMO` source grant cho dữ liệu sản phẩm và backfill/calibration L2 trên dữ liệu thật. Không coi E2E fixture là quyền dữ liệu thật.

### WP-07C — Backfill dữ liệu lịch sử một năm

1. Chọn provider/terms/purpose và gắn source rights policy trước ingest; connector mặc định disabled khi thiếu quyền hợp lệ. Tách quyền research cá nhân với quyền sản phẩm/demo/thương mại; không dùng Binance Vision cho demo/sản phẩm nếu chưa có giấy phép enterprise bằng văn bản.
2. Manifest kế hoạch gồm UTC start/end (365 ngày đóng + warm-up riêng), symbol, interval, loại giá (contract/mark/index), funding, parser/version, archive/API request lineage, retrieval/acceptance time và terms.
3. Downloader có giới hạn concurrency/rate, retry/backoff, resume cursor, checksum publisher + SHA-256 local, raw archive retention và an toàn zip/path/row/size limits.
4. Parser Decimal/UTC giữ cả base volume và quote asset volume theo source contract; kiểm tra schema, duplicate/order, OHLC invariant, interval grid, contract lifetime và coverage; trường nguồn thiếu giữ NULL, không ước lượng/nội suy.
5. Append bars/funding qua MarketDataRepository giữ source/revision/as-of; conflict/daily↔monthly revision không ghi đè lịch sử và được đưa vào review.
6. Backtest runner nhận bundle các manifest con đã persist và revalidate riêng cho từng timeframe cần bởi strategy; bundle ghim symbol, workspace, evaluation window, rights lineage và hash tổng hợp ổn định. Khoảng warm-up có thể khác theo timeframe; không tự resample/nội suy bar. Sau đó dựng DecisionSnapshot point-in-time và chạy RuntimeReplayEvaluator cùng BacktestRunner/PAPER semantics.
7. Thêm dashboard/CLI để tạo, xem tiến độ, resume, hủy và export quality report; mặc định phạm vi giới hạn (BTCUSDT/ETHUSDT và interval do người vận hành chọn).
8. Có provider Binance USDⓈ-M REST `/fapi/v1/klines` với chia trang theo `limit` hiện hành, giới hạn request/concurrency, bắt 429/418 theo Retry-After và tiếp tục từ cursor; trước khi bật phải xác nhận quyền sử dụng đúng mục đích.

**Trạng thái 30/11/2026:** Các lát từng được ghi “còn thiếu” bên dưới đã hoàn tất: macro calendar/raw evidence, replay persistence, CLI/backfill orchestration (`CRY-364`), scheduler (`CRY-365`) và macro/raw reference (`CRY-366`). Fixture/PostgreSQL E2E chứng minh manifest/bundle/replay, quyền được đọc lại ở từng bước, scheduler RBAC/resource limits/audit và không lookahead. Đây là QA fixture, không phải quyền dùng dữ liệu thị trường thật. Live/source connector vẫn bị khóa cho tới khi có grant hợp lệ theo đúng purpose; Binance Vision không được dùng cho demo/sản phẩm nếu thiếu giấy phép phù hợp. Backfill một năm từ nguồn có grant thật và acceptance dữ liệu prospective vẫn là phần mở.

**Lát vừa triển khai:** [plan replay context tuần tự](./2026-11-03-wp07c-sequential-runtime-context.md) bổ sung `BacktestDatasetReplayContextProvider` và `run_backtest_dataset_runtime_replay()`: bundle/manifest/window/workspace phải khớp; seed Account/RiskState phải known và flat; nến execution mới được phát tuần tự theo `available_at`; ATR/opposing signal gắn theo từng bar; thiếu evidence cần cho exit thì từ chối trial. `RuntimeReplayEvaluator` tính `position_is_flat` từ exposure/order/position sau event và ID snapshot có hash portfolio state; stop/target/time exit vẫn xử lý được khi ATR/opposing signal không cần cho nhánh exit đó. Mỗi sensitivity trial có gateway/provider riêng, reservation trong replay là in-memory. Unit và evaluator persistence E2E hiện đạt; Compose E2E riêng bundle → provider → runner được ghi nhận tại cập nhật tiếp theo.

**Cập nhật 03/11/2026:** [Compose E2E bundle → runner](./2026-11-03-wp07c-bundle-runner-e2e.md) chạy bundle synthetic hash-verified đa timeframe qua observation builder, context provider, PAPER evaluator và `BacktestRunner`; đủ 4 observation được lưu thành report/scenario trên PostgreSQL và retry idempotent. E2E outcome hiện có xác nhận trade/PnL được persist. Đây là bằng chứng fixture offline, không chứng minh quyền sử dụng dữ liệu thị trường thật.

**Cập nhật 03/11/2026 — persisted replay bundle:** migration `e7c9a1b3d5f2` thêm kho bundle dùng lại theo `(workspace_id, bundle_hash)` và `backtest_run_dataset_rights` lưu snapshot quyền bất biến theo run/manifest con. Bundle chỉ giữ manifest hash/canonical scope, không sao chép bar; loader đọc từng manifest từ PostgreSQL rồi recheck rights và hash bar hiện hành trước khi trả bundle. Compose E2E xác nhận 1h/4h fixture bars được đọc lại và ghép thành bundle, insert/readback/retry idempotent, RLS workspace, immutable trigger và replay bị từ chối sau revoke. Outcome E2E lưu receipt canonical cho mỗi child qua role `crypidian_trainer_worker`, retry giữ nguyên canonical/hash; worker không có SELECT trên bundle. Run cũ không được gán receipt hồi tố. Downgrade bị chặn khi bundle/receipt còn dữ liệu. Service flow đã được nối ở cập nhật kế tiếp; đây vẫn là fixture offline, chưa chứng minh quyền dùng dữ liệu thị trường thật.

**Cập nhật 03/11/2026 — service orchestration:** `BacktestDatasetReplayExecutionService` nối persisted bundle → runtime PAPER → outcomes/rights receipts. Service dùng UoW load riêng cho `crypidian_admin_web`, chạy runner ngoài transaction bằng worker thread, rồi dùng UoW persist của `crypidian_trainer_worker` để revalidate Source Registry hiện hành và append mọi sensitivity child atomically; không cấp worker quyền đọc bundle/manifests. Compose E2E trên PostgreSQL thực chạy H01 từ bundle đã đọc lại, kiểm hai scenario/report, trade-row count so với runtime, receipt cho từng child, rollback sau fault injection, retry sau đổi clock giữ nguyên receipt đầu và revoke chặn lần chạy kế tiếp trước executor. Scheduler riêng và xác nhận run với dataset được cấp quyền thật còn mở; CLI/job lifecycle, progress/cancel, worker Compose và UI `/admin/backtests` đã có bằng chứng ở cập nhật 04/11/2026.

**Cập nhật 04/11/2026 — replay jobs/CLI/admin:** queue PostgreSQL, owner-only job service, worker Compose, CLI MFA owner và `/admin/backtests` đã được kiểm bằng Compose/Playwright như implementation memory ghi. Task 1 thêm capability persist hẹp cho role trainer; Task 2 nối `begin → quyền hiện hành → mọi outcome/receipt → complete` trong cùng UoW. Task 3 hiện đang chuyển worker khỏi lease callback/session riêng sang row lock cùng transaction; chỉ sau Compose race/rollback E2E mới xác nhận end-to-end fencing hoàn tất. Trainer được thu hồi SELECT market cũ; quyền đọc market nằm ở replay worker riêng. Scheduler, macro/raw evidence và dữ liệu có grant thật vẫn mở.

**Acceptance:** fixture offline cho một năm tạo manifest xác định; tải dở có thể tiếp tục; checksum/schema/gap bị phát hiện; quyền không hợp lệ chặn ingest/training; backtest từ manifest nêu rõ coverage và mọi giả định fill/chi phí. Request/paginator/cursor, Source Registry rights gate, manifest coverage/hash/persistence, workspace RLS, quyền recheck, kiểm toàn vẹn bars và service-level flow bundle → runtime PAPER → `BacktestRunner` → PostgreSQL reports/scenarios/trade outcomes/rights receipts đều có unit/Compose evidence trên fixture offline. CLI, job lifecycle, worker, ownership fence và UI `/admin/backtests` đã được kiểm bằng Compose/Playwright; scheduler riêng và xác nhận run với dataset được cấp quyền thật còn mở. Luồng dữ liệu dùng cho demo/sản phẩm chỉ chạy với source grant phù hợp; dữ liệu bị giới hạn quyền chỉ được gắn với purpose được phép.

### WP-07D — Trader analytics và report mở rộng

**Trạng thái 30/11/2026:** Report v2 và các metrics đã có; filter/breakdown/comparison/report hash (`CRY-371`) và market-context read-model/API/UI (`CRY-374`) cũng đã hoàn tất theo unit, desktop/mobile Playwright và PostgreSQL Compose evidence (implementation memory). MFE/MAE vẫn không có nguồn nên không được suy đoán; journal/tag/mistake attribution còn mở và cần audit/retention/privacy design riêng. Market context chỉ hiển thị theo quyền `DISPLAY` và không được dùng làm fill/signal. Retention 90 ngày cho `derivatives_snapshot` (`CRY-345`) và 5 bảng live-market (`CRY-452`/`CRY-453`) đã hoàn tất ở WP-07B.

**Lát highlight lãi/lỗ (04/11/2026):** dashboard và report dùng xanh cho giá tăng/PnL dương, đỏ cho giá giảm/PnL âm; nến chart dùng màu Binance-style `#0ECB81`/`#F6465D`, marker thoát theo PnL, các giá trị report có dấu và nền highlight. Chữ xanh/đỏ dùng sắc tối để đủ tương phản trên nền sáng; hòa vốn/trạng thái thiếu dùng màu trung tính. Dấu `+`/`−` và ký hiệu hướng giữ ý nghĩa khi người xem không phân biệt màu. Tài liệu Binance xác nhận xanh tăng/đỏ giảm là mặc định và bảng màu có thể tùy chỉnh; đây là quy ước mặc định của Crypidian, chưa có tuỳ chọn đổi palette trong sản phẩm.

1. Cumulative realized equity, net/gross P&L, fees/funding/slippage, drawdown và trade count theo thời gian.
2. Phân rã strategy/release/symbol/side/timeframe, calendar/session và trade drilldown; không gộp quote currency khác nhau.
3. Filter/CSV export, report hash/lineage và range comparison; timezone hiển thị rõ Asia/Ho_Chi_Minh nhưng lưu UTC.
4. MFE/MAE, mark-to-market equity, benchmark và replay chỉ được hiển thị sau khi WP-02/WP-07C có nguồn và semantics đạt.
5. Journal note, checklist, tag setup và screenshot attach cần audit/retention/privacy design riêng; không đưa vào ledger bất biến.
6. Mở rộng trader analytics phổ biến: win/loss rate, expectancy, profit factor, average win/loss, streak, thời lượng nắm giữ và lịch hiệu suất; mỗi metric có định nghĩa, mẫu số, cửa sổ, quote asset và nguồn dữ liệu rõ ràng.
7. So sánh strategy/release, symbol, long/short, timeframe, phiên/ngày trong tuần và export CSV có report hash; filter không được vượt quyền truy cập.
8. Tạo lịch P&L theo ngày/tháng, so sánh ngày lời/lỗ, và drill-down theo setup/tag/lý do sai lầm; ghi chú thủ công và tag phải có audit, quyền sửa, retention và không làm thay đổi ledger.
9. Bản report v2 công bố metric mới có semantics/version riêng; v1 tiếp tục đọc được nguyên schema. PnL dùng net theo quote asset, hòa vốn không tính là thắng/thua và ngắt streak; profit factor không xác định khi không có tổng lỗ; metric chia làm tròn tối đa 8 chữ số thập phân theo HALF_UP.
10. Phân tích funding/OI/liquidations/heatmap là lớp bối cảnh tùy chọn có provenance, coverage, timestamp và nguồn/terms riêng; không dùng nguồn tổng hợp hoặc heatmap làm giá fill, sự thật của sàn hay tín hiệu dự báo nếu chưa qua validation.

**Acceptance:** số liệu reconcile với ledger, filters không đổi scope quyền, drawdown/window semantics được kiểm tra, report không tràn ngang ở viewport hẹp và không có chỉ số không nguồn. UI E2E kiểm PnL dương/âm theo tone và dấu, chart tăng/giảm, màu chữ tương phản, hòa vốn trung tính, cùng layout mobile/desktop. Regression Playwright cuối kiểm `scrollWidth <= clientWidth` ở 360, 390, 768, 1024 và 1280px; desktop/mobile screenshots được tạo lại.

### WP-07E — Readiness, vận hành và chất lượng dữ liệu

1. Readiness riêng cho signal producer, Telegram sender và backfill worker; thiếu source, terms, secret, quyền DB hoặc tick mới nhất thì báo degraded/not-ready có mã nguyên nhân.
2. Theo dõi bar freshness/coverage/gaps, scanner lag, candidate→delivery latency, retry/dead-letter, archive checksum và backfill progress.
3. Cảnh báo khi market data stale, chiến thuật chưa publish, Telegram binding bị revoke, subscription không hợp lệ hoặc quyền dataset hết hạn.
4. Runbook resume/cancel, rate-limit handling, data correction/revision, incident review và retention; không log token Telegram, chat PII hoặc raw secret.

**Acceptance:** worker health gắn với tick thành công gần nhất và quyền nguồn hiện hành; lỗi/gap hiển thị tiếng Việt, có thể truy vết tới run/manifest/evidence; dashboard hoạt động trên mobile.

**Trạng thái 30/11/2026:** Readiness (`CRY-375`), freshness/coverage/lag/latency metrics và alerts (`CRY-376`), cùng workbench operations runbook/drill (`CRY-377`) được ghi Done với unit/Playwright/Compose evidence trong implementation memory. Trong lần audit hiện tại, Playwright/local checks liên quan đạt; các Compose PostgreSQL rerun bị chặn vì Docker Desktop Linux Engine pipe không tồn tại. Vì vậy lần audit này không tạo bằng chứng runtime Compose mới. Chưa xác nhận source grant thật hoặc readiness của một deployment thực.

## Thứ tự triển khai

1. WP-07A chart/report slice từ fills + decision + close reason.
2. WP-07C provider contract, license gate, archive validation và offline import slice; không bật archive nguồn khi policy chưa xác nhận.
3. WP-07B opt-in, durable signal path, sender và worker capability boundary.
4. WP-07D metrics/filters sau khi data fields/gaps được chốt.
5. WP-07E readiness/observability/runbook sau khi producer, sender và backfill có deployment contract.

WP-07A/B/C độc lập phần lớn và có thể thực hiện song song; migration chain và implementation-memory được tích hợp tuần tự để giữ một Alembic head và ghi evidence chính xác.

## Tham khảo và điều kiện quyền dữ liệu

Xem đầy đủ URL, nguồn/phiên bản và ngày kiểm tra tại [thiết kế WP-07](../specs/2026-11-03-trader-workbench-design.md). Đặc biệt: Binance Vision Dataset Terms áp CC BY-NC-SA 4.0, cho phép phạm vi backtest nghiên cứu thuần túy cá nhân phi sản xuất nhưng loại trừ use case thương mại/sản phẩm nếu không có enterprise license bằng văn bản. Vì vậy WBS yêu cầu rights gate và không được coi `README` code license là quyền sử dụng dữ liệu.

Khảo sát tính năng sản phẩm (03/11/2026) dùng tài liệu do chính nhà cung cấp công bố: TradingView alerts/watchlists/strategy report, Tradervue calendar và tag reports, TraderSync Mistakes report, CoinGlass derivatives API. Đây là nguồn tham khảo phạm vi chức năng, không xác nhận lợi nhuận, độ chính xác của provider, giấy phép dữ liệu hay lựa chọn nhà cung cấp cho Crypidian. Mapping đề xuất: watchlist + trạng thái/expiry vào WP-07B; calendar/tag/mistake drill-down vào WP-07D; nguồn phái sinh có provenance/rights gate vào WP-07C/E.

## Rủi ro và giới hạn

- Chart library không tự cung cấp dữ liệu giao dịch hay semantics của lệnh; Crypidian phải cung cấp các record/annotations và giữ attribution TradingView.
- Telegram không bảo đảm exactly-once khi gửi gặp timeout mơ hồ; giao diện phải nêu delivery state và alert ID ổn định.
- USD-M 1m một năm cho nhiều symbol tạo lượng dữ liệu đáng kể; người vận hành phải chọn interval/universe, còn worker có giới hạn dung lượng/thời gian.
- OHLCV không tái tạo spread, hàng đợi, intrabar order sequence hoặc liquidation chính xác; kết quả backtest phải kèm sensitivity/quality caveat.
- Dữ liệu Binance Vision không được dùng vượt quyền; terms và policy phải được xác nhận lại trước mỗi connector run.
