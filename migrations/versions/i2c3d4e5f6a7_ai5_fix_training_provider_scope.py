"""Vá lỗi gán nhầm provider = source_id trong wp06_authorize_replay_training_bundle (CRY-236).

Trong migration b7d9f1a3c5e8, hàm `public.wp06_authorize_replay_training_bundle` gán
`source_id := bundle_row.rights_provider` (ví dụ `BINANCE_USDM_REST`) đồng thời gán luôn
`provider := bundle_row.rights_provider`, rồi so `policy_row.provider <> provider` và
`policy_row.license_scope->>'provider' IS DISTINCT FROM provider`.

Điều này khiến mọi nguồn dữ liệu thật có `source_id != provider` (như `BINANCE_USDM_REST` với
`provider = 'BINANCE'`) luôn bị từ chối với `WP06_TRAINING_REPLAY_CURRENT_POLICY_DENIED`, dù
policy đã `verified`, có `license_evidence_id` và `license_scope` phủ đủ `training`.

Migration này sửa chính xác điều kiện kiểm tra:
- Bắt buộc `policy_row.provider` không rỗng (`IS NOT NULL` và `btrim(...) <> ''`).
- Dùng `policy_row.provider` khi dựng `use_scope` và kiểm tra chặt
  `policy_row.license_scope->>'provider' IS NOT DISTINCT FROM policy_row.provider`.
- Giữ nguyên toàn bộ kiểm tra `evidence_row`, dual-control, `source_policy_observation`,
  outbox receipt và cột trả về tương thích ngược với downstream SQL callers.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "i2c3d4e5f6a7"
down_revision: str | None = "h1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GATE_SIGNATURE = "public.wp06_authorize_replay_training_bundle(uuid,text,text)"

OLD_POLICY_PROVIDER_CHECK = (
    "                IF NOT FOUND OR policy_row.state <> 'verified'\n"
    "                   OR policy_row.provider <> provider OR policy_row.product IS NULL"
)
NEW_POLICY_PROVIDER_CHECK = (
    "                IF NOT FOUND OR policy_row.state <> 'verified'\n"
    "                   OR policy_row.provider IS NULL\n"
    "                   OR pg_catalog.length(pg_catalog.btrim(policy_row.provider)) = 0\n"
    "                   OR policy_row.product IS NULL"
)

OLD_USE_SCOPE_PROVIDER = (
    "                use_scope := pg_catalog.json_build_object(\n"
    "                    'source_id', source_id, 'provider', provider,"
)
NEW_USE_SCOPE_PROVIDER = (
    "                use_scope := pg_catalog.json_build_object(\n"
    "                    'source_id', source_id, 'provider', policy_row.provider,"
)

OLD_LICENSE_SCOPE_PROVIDER = (
    "                IF policy_row.license_scope->>'source_id' IS DISTINCT FROM source_id\n"
    "                   OR policy_row.license_scope->>'provider' IS DISTINCT FROM provider"
)
NEW_LICENSE_SCOPE_PROVIDER = (
    "                IF policy_row.license_scope->>'source_id' IS DISTINCT FROM source_id\n"
    "                   OR policy_row.license_scope->>'provider' "
    "IS DISTINCT FROM policy_row.provider"
)

PATCHES = (
    (OLD_POLICY_PROVIDER_CHECK, NEW_POLICY_PROVIDER_CHECK),
    (OLD_USE_SCOPE_PROVIDER, NEW_USE_SCOPE_PROVIDER),
    (OLD_LICENSE_SCOPE_PROVIDER, NEW_LICENSE_SCOPE_PROVIDER),
)


def _dollar(tag: str, value: str) -> str:
    if f"${tag}$" in value:
        raise RuntimeError("AI5_PROVIDER_SCOPE_DOLLAR_TAG_COLLISION")
    return f"${tag}${value}${tag}$"


def _patch_function_sql(*, forward: bool) -> str:
    statements: list[str] = []
    for idx, (old_text, new_text) in enumerate(PATCHES):
        source = old_text if forward else new_text
        target = new_text if forward else old_text
        src_lit = _dollar(f"ai5_src_{idx}", source)
        dst_lit = _dollar(f"ai5_dst_{idx}", target)
        statements.append(
            f"""
            IF pg_catalog.length(updated_def) - pg_catalog.length(
                pg_catalog.replace(updated_def, {src_lit}, '')
            ) <> pg_catalog.length({src_lit}) THEN
                RAISE EXCEPTION 'AI5_TRAINING_PROVIDER_SCOPE_PATCH_MISMATCH_{idx}';
            END IF;
            updated_def := pg_catalog.replace(updated_def, {src_lit}, {dst_lit});
            """
        )
    return f"""
    DO $ai5_patch$
    DECLARE
        updated_def text;
    BEGIN
        SELECT pg_catalog.pg_get_functiondef('{GATE_SIGNATURE}'::regprocedure)
          INTO updated_def;
        {"".join(statements)}
        EXECUTE updated_def;
    END
    $ai5_patch$;
    """


def upgrade() -> None:
    op.execute(_patch_function_sql(forward=True))


def downgrade() -> None:
    op.execute(_patch_function_sql(forward=False))
