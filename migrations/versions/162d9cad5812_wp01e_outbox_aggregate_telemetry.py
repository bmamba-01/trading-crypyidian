"""CRY-238: tổng hợp telemetry outbox an toàn theo workspace."""

from collections.abc import Sequence

from alembic import op

revision: str = "162d9cad5812"
down_revision: str | None = "t3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FUNCTION = "wp01e_outbox_telemetry"
FUNCTION_SIGNATURE = "uuid, text[]"
TELEMETRY_OWNER = "crypidian_outbox_telemetry_owner"
REPORT_READER = "crypidian_admin_report_reader"
ADMIN = "crypidian_admin_web"
OUTBOX_POLICY = "wp01e_report_scope_outbox_select"


def upgrade() -> None:
    """Chỉ công bố bộ đếm outbox theo workspace, không lộ payload hoặc mã sự kiện."""
    op.execute(
        f"CREATE ROLE {TELEMETRY_OWNER} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
        "NOCREATEROLE NOREPLICATION NOBYPASSRLS"
    )
    op.execute(f"GRANT USAGE ON SCHEMA public TO {TELEMETRY_OWNER}")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.wp06_admin_report_reader_can_read_workspace(uuid) "
        f"TO {TELEMETRY_OWNER}"
    )
    op.execute(
        "GRANT SELECT (workspace_id, event_type, status, available_at, attempts) "
        "ON TABLE public.outbox_event TO " + TELEMETRY_OWNER
    )
    op.execute(
        f"CREATE POLICY {OUTBOX_POLICY} ON public.outbox_event FOR SELECT "
        f"TO {TELEMETRY_OWNER} USING (workspace_id = NULLIF("
        "pg_catalog.current_setting('app.workspace_id', true), '')::uuid)"
    )
    op.execute(
        f"""
        CREATE FUNCTION public.{FUNCTION}(
            target_workspace uuid,
            managed_event_types text[]
        ) RETURNS TABLE (
            pending bigint,
            oldest_pending_at timestamptz,
            unclassified_pending bigint,
            retrying bigint,
            processing bigint,
            dead_lettered bigint
        )
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        SET row_security = on
        AS $function$
        BEGIN
            IF target_workspace IS NULL OR target_workspace IS DISTINCT FROM NULLIF(
                pg_catalog.current_setting('app.workspace_id', true), ''
            )::uuid OR NOT public.wp06_admin_report_reader_can_read_workspace(
                target_workspace
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'OUTBOX_TELEMETRY_SCOPE_DENIED';
            END IF;

            RETURN QUERY
            SELECT
                count(*) FILTER (WHERE event.status = 'PENDING')::bigint,
                min(event.available_at) FILTER (WHERE event.status = 'PENDING'),
                count(*) FILTER (
                    WHERE event.status = 'PENDING'
                      AND NOT (event.event_type = ANY(
                          coalesce(managed_event_types, ARRAY[]::text[])
                      ))
                )::bigint,
                count(*) FILTER (
                    WHERE event.status = 'PENDING' AND event.attempts > 0
                )::bigint,
                count(*) FILTER (WHERE event.status = 'PROCESSING')::bigint,
                count(*) FILTER (WHERE event.status = 'DEAD')::bigint
            FROM public.outbox_event AS event
            WHERE event.workspace_id = target_workspace;
        END;
        $function$
        """
    )
    op.execute(f"ALTER FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE}) OWNER TO {TELEMETRY_OWNER}")
    op.execute(f"REVOKE ALL ON FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE}) FROM PUBLIC")
    op.execute(
        f"GRANT EXECUTE ON FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE}) TO {REPORT_READER}"
    )
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE}) TO {ADMIN}")


def downgrade() -> None:
    """Thu hồi function, row policy và các cột tổng hợp trước khi xóa function."""
    op.execute(f"REVOKE EXECUTE ON FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE}) FROM {ADMIN}")
    op.execute(
        f"REVOKE EXECUTE ON FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE}) FROM {REPORT_READER}"
    )
    op.execute(f"DROP FUNCTION public.{FUNCTION}({FUNCTION_SIGNATURE})")
    op.execute(f"DROP POLICY {OUTBOX_POLICY} ON public.outbox_event")
    op.execute(
        "REVOKE SELECT (workspace_id, event_type, status, available_at, attempts) "
        "ON TABLE public.outbox_event FROM " + TELEMETRY_OWNER
    )
    op.execute(
        "REVOKE EXECUTE ON FUNCTION public.wp06_admin_report_reader_can_read_workspace(uuid) "
        f"FROM {TELEMETRY_OWNER}"
    )
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {TELEMETRY_OWNER}")
    op.execute(f"DROP ROLE {TELEMETRY_OWNER}")
