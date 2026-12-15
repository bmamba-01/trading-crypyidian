# Plan 05 — Research ingestion và phân tích thông tin

**Mục tiêu:** thu thập market context/news/trending/ý kiến công khai theo quyền, thời gian point-in-time và provenance; không dùng nội dung bên ngoài như lệnh giao dịch.
**Phụ thuộc:** [Plan 01](./01-foundation-database.md), market snapshot/event schema từ [Plan 02](./02-trading-core-paper.md). WP-05 tạo dữ liệu nghiên cứu có quyền và provenance; WP-06 chỉ được dùng nguồn/feature đã qua kiểm tra quyền, thời điểm khả dụng và điều kiện xóa. WP-05 không sở hữu huấn luyện, đánh giá mô hình hay promotion của WP-06.
**Stories:** US-09…13, US-23.
**Tài liệu:** [research source policy](../research/execution-and-ingestion-2026.md), [macro data](../research/macro-market-data.md), [directory trader/source](../research/trader-source-directory.md), [glossary](../research/glossary-vi.md).

**WBS triển khai:** [WP-05 research ingestion WBS](../superpowers/plans/2026-11-01-wp05-research-wbs.md).

**Đối chiếu hiện hành 14/12/2026:** Đoạn inventory nền dưới đây được viết trước các ticket WP05G/WP05H và WP06G, không còn phản ánh trạng thái hiện tại. WP-05A có persistence policy/quota và role/RLS; WP-05C có repository revision/tombstone; WP-05G có rights-change outbox, DB-clock expiry worker, runbook và erasure; WP-05H có as-of context provider tích hợp. Các phần này được nghiệm thu trong CRY-164/165 và cập nhật 14/12 ở [project-status](./project-status.md). WP06G có typed source reference/reverse lookup và invalidation; exact-source consumers/race matrix vẫn đang làm. GAP vận hành còn lại của WP-05 là chưa có nguồn S1 được Owner duyệt, nên connector thật vẫn disabled; CRY-157/159/163 là nguồn hiện hành. Xem [plan onboarding](../superpowers/plans/2026-12-14-wp05-source-onboarding.md).

**Foundation hiện có (ghi chú lịch sử 01/11/2026):** `SourceRightsPolicy`, `SourceItemRevision`, `SourceItemHistory` append-only hash chain và `source_revision_access.py` giữ metadata/as-of/purpose/takedown contracts. WP05A có append-only policy/quota persistence, RLS/role split, DB-clock checks, transition guard và downgrade guard (`c6e8a0b2d4f6`); `application/source_registry.py` buộc ghi/duyệt/sử dụng policy qua Principal. Đây mới là contract và registry policy: `SourceItemHistory` chưa persist; gate nhận `evaluated_at`, `current_tombstoned`, `takedown_at` và `retention_expires_at` từ caller, chưa có loader authoritative; source revision chưa ghim sequence policy lúc ingest. Chưa có source-item/takedown/retention repository, outbox/expiry worker, connector hoặc reverse index tới manifest WP-06. `DatasetManifest` hiện lưu opaque source revision refs/rights hashes trong canonical JSON, không có bảng liên kết để truy ngược artifact. Không được tuyên bố có propagation hay xóa downstream cho tới khi các ranh giới đó được triển khai.

### Quy tắc chung về quyền nguồn và dữ liệu

1. Mặc định source ở trạng thái `discovered` hoặc `rights_pending`; connector phải **disabled** cho tới khi policy của đúng provider/endpoint/phương thức truy cập được duyệt và còn hiệu lực. `verified` chỉ cho phép các mục đích được duyệt rõ ràng, không mặc nhiên cấp quyền lưu body, tạo embedding, huấn luyện hay phân phối lại.
2. Registry version hóa evidence quyền, URL/điều khoản, ngày kiểm tra, người duyệt, endpoint, phương thức/auth scope, quota/rate, attribution, retention, expiry và các mục đích được phép độc lập: metadata, reference/display, embedding, training, redistribution. Không suy ra quyền từ việc nội dung xem được công khai hoặc có RSS/API.
3. Triển khai metadata-first: không ghi body mặc định. Chỉ lưu raw body/excerpt khi policy cho phép đúng nội dung và retention; tách blob khỏi metadata, gắn checksum/URI/TTL và thực thi xóa. Pending/blocked/expired/revoked không được fetch, lưu body, trích xuất, đưa vào evidence, embedding hoặc training.
4. Mọi bản ghi phải giữ thời gian nguồn và thời gian hệ thống biết nội dung riêng: `published_at`, `edited_at`, `observed_at`, `available_at`; sự kiện có `event_at` riêng. Thời gian có timezone, kiểm tra nhân quả/clock skew. Revision/correction/deletion là append-only; replay `as_of` chỉ thấy phiên bản có `available_at <= as_of`.
5. Hết hạn quyền phải bị chặn đồng bộ theo `clock_timestamp()` tại mỗi operation boundary; không dựa vào job để quyết định một fetch/read mới có được phép hay không. Thu hồi/khóa ghi policy revision append-only; takedown item cần tombstone/audit authoritative. Khi chưa có connector, chỉ có thể chứng minh quota reservation bị từ chối, chưa thể tuyên bố connector/cursor đã dừng.
6. Takedown/thu hồi phải làm artifact downstream thành ineligible và cho phép xác định phạm vi ảnh hưởng. Manifest WP-06 là immutable; không sửa/xóa manifest cũ bằng cách giả lập propagation. WP-06 cần reverse lineage index và append-only eligibility/invalidation record riêng. Chỉ tuyên bố xóa nội dung/model khi artifact có repository, retention contract và thao tác xóa được cấp quyền.
7. Nội dung bên ngoài là dữ liệu không tin cậy, không phải chỉ thị cho hệ thống. Parser/extractor bị giới hạn kích thước, loại nội dung, thời gian và schema; không có tool/secret; lỗi, mơ hồ, stale hoặc thiếu coverage trả `unknown/review/degraded`, không tự tạo giá trị thuận lợi.

**Nguồn chính thức đã kiểm tra 2026-11-01 (điều khoản/API có thể đổi; kiểm tra lại trước khi bật từng connector):**

- X Developer Platform mô tả billing theo credit/resource và hiển thị giá hiện hành; cần kiểm tra console/quota tại thời điểm bật, không hardcode giá trong code: https://developer.x.com/?lang=en
- YouTube `captions.download` yêu cầu quyền edit video và có quota cost 200; video/caption công khai không đồng nghĩa được phép tải caption: https://developers.google.com/youtube/v3/docs/captions/download
- Reddit Data API Terms sửa đổi 2026-07-20; quyền API bị giới hạn/thu hồi, training AI/ML cần sự cho phép rõ ràng của rightsholder, và dữ liệu lưu/các artifact dẫn xuất chịu điều kiện xóa khi chấm dứt quyền: https://redditinc.com/policies/data-api-terms
- Telegram Bot API/FAQ mô tả cập nhật bot qua long polling/webhook, không phải quyền truy cập lịch sử tùy ý của mọi kênh: https://core.telegram.org/bots/api và https://core.telegram.org/bots/faq

## WP-05A — Source registry, quyền truy cập và quota

1. Với mỗi provider ghi source ID, publisher/account, endpoint, phương thức truy cập, authentication, quota, rate policy, terms/robots, retention, attribution và người phụ trách.
2. Chia trạng thái `verified`, `discovered`, `blocked`, `rights_pending`, `revoked`, `expired`; trạng thái ban đầu không được fetch. `verified` chỉ áp dụng cho endpoint, phương thức, thời hạn và các mục đích dùng cụ thể đã duyệt.
3. Chỉ enable connector sau policy pass; mặc định metadata-first, không ghi body hoặc train từ source chưa có quyền riêng cho mục đích đó. Không cào diện rộng, không vượt paywall/đăng nhập/robots/rate/access-control.
4. Thực thi quota/backoff, cursor, retry policy và lịch poll; lưu metadata skip/error để người vận hành thấy nguyên nhân.
5. Version policy thay đổi; hết hạn/thu hồi phải vô hiệu connector và cursor trước lần fetch kế tiếp, sau đó xác định nội dung và artifact/dataset/model cần xóa, đánh dấu ineligible hoặc dựng lại theo retention/license.

**Ranh giới hiện có:** `reserve_quota` kiểm policy bằng đồng hồ PostgreSQL; `valid_until <= clock_timestamp()` làm reservation mới thất bại. Đây là kiểm tra tại thời điểm gọi, không tự append trạng thái `expired`, hủy cursor, phát outbox hay quét artifact. `get_entry` chỉ trả policy history. Mọi fetch/read sau này phải gọi gate dựa trên repository authoritative ở operation boundary; không dùng policy cache, thời điểm, purpose, tombstone hay retention do request tự khai để cấp quyền.

**Nghiệm thu:** connector disabled cho tới policy pass; pending/blocked/expired/revoked không fetch, không ghi body, không extract và không vào evidence/training; mỗi mục đích sử dụng có quyền riêng; quota 429 có backoff; mọi item có source/policy provenance và đường takedown. Expiry/revoke phải được đọc từ policy repository bằng DB clock ở operation boundary; cursor không được tiếp tục chỉ vì worker đã nạp policy cũ.

## WP-05B — Connector, normalize, deduplicate và sửa nội dung

1. Tạo `SourceItem` với canonical URL, hash, publisher, language, `published_at`, `edited_at`, `observed_at`, `available_at`, `expires_at`, source group và revision. `SourceItemRevision` hiện chưa có `expires_at`, source group hay policy identity; domain/schema tương lai phải bổ sung và băm policy sequence lúc ingest trước khi persistence được dùng.
2. Phân biệt bài gốc, repost, quote, correction và deleted/updated item; tránh đếm bản sao thành nhiều ý kiến.
3. Với nội dung bị sửa/xóa, giữ lineage revision/tombstone, hash và thời điểm hệ thống nhận biết; replay chỉ thấy phiên bản đã khả dụng tại thời điểm đó, còn truy vấn hiện hành tôn trọng takedown.
4. Metadata-first; giữ raw body chỉ khi quyền/retention cho phép. Nếu không, chỉ lưu reference/hash hoặc excerpt tối thiểu được policy cho phép.
5. Tách metadata/event quan trọng khỏi blob; blob có checksum, storage URI và policy retention. Foundation hiện không có body/blob, `expires_at` hoặc storage URI trong `SourceItemRevision`; metadata/hash không chứng minh quyền lưu hoặc việc đã xóa.

**Nghiệm thu:** canonical duplicates liên kết cùng nhóm; revision không ghi đè nội dung lịch sử; truy vấn as-of chỉ trả phiên bản đã khả dụng; takedown loại nội dung khỏi truy vấn hiện hành và áp dụng retention lên blob/artifact dẫn xuất. Item revision phải ghim policy sequence lúc ingest; gate kiểm cả grant đã gắn với revision lẫn rights hiện hành để policy mới không tự tái hợp thức hóa dữ liệu cũ. Domain hiện chưa có trường lineage đó.

## WP-05C — Rights gate, item revision và outbox

1. Mọi fetch/read dùng policy repository authoritative tại operation boundary; kiểm `purpose`, `valid_until` theo DB clock, revoke và takedown ngay trước thao tác. Timestamp/retention do caller gửi không tạo quyền.
2. Lưu metadata-only revision/tombstone có lineage và policy sequence đã dùng; takedown item và revoke source có phạm vi khác nhau.
3. Ghi rights-change/expiry outbox append-only trong transaction; consumer lag không mở quyền vì synchronous gate vẫn deny.

**Nghiệm thu:** thiếu policy/revision/takedown authority thì fail closed; replay không thấy revision tới sau `as_of`; outbox retry idempotent và không chứa body/secret.

## WP-05D — News và macro catalyst

1. Ưu tiên nguồn chính thức/được cấp quyền: lịch công bố, cơ quan thống kê, ngân hàng trung ương, sàn, project/company announcement và RSS/API đã duyệt.
2. Extract loại catalyst, entity/ticker, vùng ảnh hưởng, thời hạn, polarity/stance nếu phù hợp, evidence offsets, confidence, model/version và trạng thái human review.
3. Lưu `event_at` riêng với `published_at`, `observed_at`, `available_at`; correction/revision, timezone và policy/source revision có lineage riêng.
4. Không gửi raw article prompt vô hạn; dùng trích đoạn cần thiết, giới hạn token, bảo vệ khỏi prompt injection, schema validate và provenance.
5. Tạo calendar/event risk context cho strategy; event context chỉ làm feature/circuit policy, không ra order trực tiếp.

**Nghiệm thu:** event truy ngược tới source revision/policy/evidence; late event không xuất hiện trong replay trước lúc bot nhận; takedown cập nhật eligibility; extractor lỗi thì đánh `unknown/review`, không bịa giá trị.

## WP-05E — Attention/trending

1. Lát đầu chỉ tính từ snapshot quote volume, độ lớn thay đổi OI 24h và độ lớn funding rate đã được caller lọc quyền; chưa có social/query connector.
2. `domain/research/attention.py` chuẩn hóa theo symbol, source, window và seasonality bucket; `attention-v1` dùng percentile mid-rank theo từng metric rồi lấy trung bình các metric hợp lệ bằng Decimal precision 28/`ROUND_HALF_EVEN`, độc lập context của caller.
3. Score kèm coverage, freshness hiện tại, baseline count, missingness và formula version. Cần ít nhất 20 mẫu baseline/metric; 2/3 metric là `DEGRADED`, đủ 3 là `AVAILABLE`, dưới 2 là `UNKNOWN` và không có score. Giá trị thiếu không thay bằng 0.
4. Input phải có `available_at <= as_of`, baseline cùng scope và `observed_at` trước mẫu hiện tại. Calculator không tự kiểm tra quyền; adapter caller phải qua source-purpose gate trước khi tạo input.
5. Đây là mô tả mức hoạt động tương đối, không phải hướng giá/chất lượng tín hiệu và không được nối vào `DecisionSnapshot`, PAPER hay order path trong lát này.

**Nghiệm thu lát calculator:** cùng snapshot/version cho cùng kết quả; scope/as-of/freshness sai bị loại; low coverage là degraded/unknown, không thành zero; công thức được kiểm tra bằng unit test và Compose E2E khóa đường runtime. Connector/rights adapter, social metrics và đánh giá hiệu quả là việc riêng.

## WP-05F — Trader profile/opinion và reviewer feedback

1. Nạp registry hiện có nhưng giữ nhãn `verified_channel` khác `verified_performance`; không gọi danh sách candidate là top trader có lợi nhuận.
2. Ghi public channel URL, nội dung tham chiếu, stance, asset, horizon, thời điểm dự báo, thời gian công bố/thu thập và evidence.
3. Chuẩn hóa dự báo có thể chấm được: hướng, time horizon, invalidation/target nếu công khai; không suy ngược dự báo từ nội dung sau kết quả.
4. Lưu bất đồng/coverage thay vì trung bình hóa thành consensus giả; mọi performance score phải có methodology và out-of-sample window.
5. Reviewer correction append-only, phân biệt đánh giá chất lượng luận điểm với PnL.

**Nghiệm thu:** mỗi opinion có attribution/link, policy/source revision và timestamp; chưa audited performance luôn hiển thị cảnh báo; reviewer correction không xóa source extraction ban đầu; thu hồi quyền làm opinion và các đánh giá phụ thuộc bị loại/xử lý theo policy.

## WP-05G — Metadata-only operations, quyền riêng tư và kiểm soát dữ liệu

Làm theo lát metadata-only trước; không tạo body/blob table. Source-item/takedown storage phải ghi policy sequence tại ingest, tombstone/takedown event, thời gian DB, actor/evidence ref và retention deadline nếu retention được định lượng. Policy `valid_until` được kiểm trực tiếp theo DB clock; expiry worker/outbox chỉ phát sự kiện propagation, không phải lớp duy nhất chặn fetch/read.

Takedown item và revoke source có phạm vi khác nhau: tombstone/takedown chặn item; policy `blocked`, `rights_pending`, `revoked` hoặc hết hạn chặn mọi item của source theo purpose được yêu cầu. Mọi read/replay kiểm policy gắn với item revision và policy hiện hành. Thiếu item/policy/takedown/retention authority hoặc không xác định được quyền thì deny. Hash chain chỉ phát hiện thay đổi lịch sử, không xác thực publisher, quyền hay việc đã xóa dữ liệu.

Không mở lưu body/excerpt/embedding nếu chưa có schema artifact, storage adapter, deadline retention authoritative, deletion retry/audit và E2E xác nhận xóa. Nếu điều khoản yêu cầu xóa metadata/hash/reference mà immutable manifest không hỗ trợ, research sample phải bị loại khỏi training tới khi WP-06 có retention/erasure design được duyệt.

**Kiểm tra khi triển khai:** fixtures cho policy gate, connector disabled khi `rights_pending`, dedup/revision/tombstone, timestamp as-of, prompt injection, retention/takedown và source outage; rà soát quyền theo từng provider/endpoint/mục đích trước khi bật connector.

### Hợp đồng propagation quyền vào WP-06

1. WP-05 sở hữu policy history, source-item revision, tombstone/takedown, retention eligibility và feed rights-change/expiry. Expiry phát hiện theo DB clock; event consumer có thể at-least-once/idempotent, không thay gate đồng bộ khi đọc quyền.
2. WP-05 trả lineage canonical (workspace/source/item/revision/policy sequence + rights decision/reason) qua port xác thực. Caller không tự dựng refs, `evaluated_at`, `takedown_at`, `retention_expires_at` hay `source_training_eligible`.
3. WP-06 sở hữu reverse index từ manifest tới từng source revision và append-only eligibility/invalidation events. Manifest canonical giữ nguyên; invalidation chặn manifest/sample khi đọc/build/train. Rebuild được phép tạo manifest mới có exclusion rõ ràng, không sửa bản cũ.
4. WP-06 kiểm tra live rights khi build và ngay trước mọi trainer/evaluator/model consumer. Event consumer tăng tốc và ghi audit; event bị trễ hoặc thiếu không mở quyền. Thiếu lookup/lineage/event state thì fail closed.
5. Hiện `source_rights_hashes` và `source_revision_refs` là hai mảng chuỗi opaque, được chuẩn hóa riêng, không ghép từng revision với policy hash/purpose; canonical JSONB không có reverse index/trainer check. Chưa thể xác định manifest/sample/model nào bị ảnh hưởng hoặc xác nhận propagation. WP-06 cần manifest version có lineage tuple cho từng source revision trước khi lập index. WP-06 chưa có trainer/model registry, nên chưa có model deletion/unlearning.

## WP-05H — As-of provider và evidence adapter

WP-05H là giai đoạn tích hợp tương lai, không phải phần của calculator WP-05E. Chỉ adapter đã qua rights gate mới có thể tạo research context; context phải giữ `available_at`, source/policy/revision provenance, coverage, freshness, formula version và missingness. Replay không được thấy revision sau `as_of`; nguồn revoked/takedown hoặc thiếu/stale phải trả unknown/degraded. Chỉ nối `SharedSignalEvidence`/`DecisionSnapshot` hoặc MB-05 khi provider, rights, freshness và coverage gates đã được cấu hình/kiểm thử; tới lúc đó `market_dispatch` tiếp tục `not_configured`, PAPER/Live không đổi.

## Quan hệ với WP-06 và MB-08

- WP-06 có thể phát triển scorer/DSL/labeling độc lập, nhưng mọi dataset dùng research context phải pin source/policy/revision, thời điểm khả dụng, mục đích `training` được cấp phép, exclusions và retention trong manifest. Nếu quyền chưa rõ, row bị loại khỏi training; WP-05 không tự tạo label, train, đánh giá hoặc promote model.
- Trước khi WP-06 train trên research data, WP-05 phải persist item revision gắn policy sequence, cung cấp as-of/current-rights gate, tombstone/takedown/retention và rights-change feed. WP-06 phải có reverse lineage index, immutable invalidation ledger và live trainer gate. Hiện manifest refs là opaque strings; chưa có cơ chế truy ngược, invalidation hay trainer, vì vậy research-dependent training phải disabled/fail closed. Không mặc định hash/manifest/model artifact được miễn nghĩa vụ xóa; nếu policy yêu cầu xóa cả lineage, chờ retention/erasure design WP-06.
- WP-03 Binance private account/order/reconcile không phải dependency của public/official research ingestion; WP-05 không đọc account credentials hoặc endpoint riêng tư. MB-08 chỉ tiêu thụ immutable, approved reference từ WP-05/WP-06 và không nhân đôi connector/trainer. MB-05 market dispatch vẫn `not_configured` cho đến khi adapter point-in-time và readiness/coverage gate được nối, cấu hình và kiểm chứng.
