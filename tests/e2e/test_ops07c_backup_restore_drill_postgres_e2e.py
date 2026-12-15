"""E2E PostgreSQL cho migration snapshot đa workspace và restore mã hóa cô lập."""
# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from scripts.backup_restore_drill import (
    run_encrypted_backup,
    run_isolated_postgres_restore_drill,
)
from scripts.docker_image import build_image_reference, ensure_image_available

from trading_bot.observability.backup_drill import RestoreVerificationError


def _compose(
    root: Path,
    project: str,
    environment: dict[str, str],
    *args: str,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
        *args,
    ]
    result = subprocess.run(
        command,
        cwd=root,
        env=environment,
        input=stdin,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    assert result.returncode == 0, (args, result.stdout[-5000:], result.stderr[-5000:])
    return result


def _snapshot(
    root: Path, project: str, environment: dict[str, str], database: str
) -> dict[str, object]:
    query = """
SELECT jsonb_build_object(
    'alembic_version', (SELECT version_num FROM alembic_version ORDER BY version_num),
    'rows', jsonb_build_object(
        'workspace', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM workspace t), '[]'::jsonb),
        'user_account', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM user_account t), '[]'::jsonb),
        'user_membership', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM user_membership t), '[]'::jsonb),
        'role_binding', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM role_binding t), '[]'::jsonb),
        'trading_account', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM trading_account t), '[]'::jsonb),
        'bot_instance', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM bot_instance t), '[]'::jsonb),
        'workspace_settings_version', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM workspace_settings_version t), '[]'::jsonb),
        'paper_account_seed', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM paper_account_seed t), '[]'::jsonb),
        'paper_execution_checkpoint', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM paper_execution_checkpoint t), '[]'::jsonb),
        'audit_event', COALESCE((SELECT jsonb_agg(to_jsonb(t) ORDER BY workspace_id, seq) FROM audit_event t), '[]'::jsonb)
    ),
    'foreign_key_violations', jsonb_build_object(
        'account_workspace', (SELECT count(*) FROM trading_account a LEFT JOIN workspace w ON w.id = a.workspace_id WHERE w.id IS NULL),
        'bot_account', (SELECT count(*) FROM bot_instance b LEFT JOIN trading_account a ON (a.workspace_id, a.id) = (b.workspace_id, b.trading_account_id) WHERE a.id IS NULL),
        'settings_workspace', (SELECT count(*) FROM workspace_settings_version s LEFT JOIN workspace w ON w.id = s.workspace_id WHERE w.id IS NULL),
        'seed_bot_account', (SELECT count(*) FROM paper_account_seed s LEFT JOIN bot_instance b ON (b.workspace_id, b.id, b.trading_account_id) = (s.workspace_id, s.bot_id, s.trading_account_id) WHERE b.id IS NULL),
        'seed_settings', (SELECT count(*) FROM paper_account_seed s LEFT JOIN workspace_settings_version v ON (v.workspace_id, v.id) = (s.workspace_id, s.source_settings_version_id) WHERE v.id IS NULL),
        'checkpoint_bot_account', (SELECT count(*) FROM paper_execution_checkpoint c LEFT JOIN bot_instance b ON (b.workspace_id, b.id, b.trading_account_id) = (c.workspace_id, c.bot_id, c.account_id) WHERE b.id IS NULL),
        'audit_workspace', (SELECT count(*) FROM audit_event e LEFT JOIN workspace w ON w.id = e.workspace_id WHERE w.id IS NULL),
        'audit_membership', (SELECT count(*) FROM audit_event e LEFT JOIN user_membership m ON (m.workspace_id, m.id) = (e.workspace_id, e.actor_membership_id) WHERE e.actor_membership_id IS NOT NULL AND m.id IS NULL)
    ),
    'rls', (SELECT jsonb_object_agg(c.relname, jsonb_build_array(c.relrowsecurity, c.relforcerowsecurity) ORDER BY c.relname)
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind = 'r'
              AND c.relname = ANY(ARRAY['workspace', 'user_membership', 'trading_account', 'bot_instance', 'workspace_settings_version', 'paper_account_seed', 'paper_execution_checkpoint', 'audit_event']))
)::text;
"""
    result = _compose(
        root,
        project,
        environment,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-t",
        "-A",
        "-U",
        "crypidian_admin",
        "-d",
        database,
        "-c",
        query,
    )
    payload = json.loads(result.stdout.strip())
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"payload": payload, "sha256": hashlib.sha256(canonical).hexdigest()}


def _assert_project_removed(project: str) -> None:
    for resource in ("container", "volume", "network"):
        command = ["docker", resource, "ls"]
        if resource == "container":
            command.append("--all")
        command.extend(
            [
                "--quiet",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ]
        )
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert not result.stdout.strip(), (project, resource, result.stdout)


def test_ops07c_mult_workspace_migration_snapshot_and_isolated_restore_drill(
    tmp_path: Path,
) -> None:
    """Đối chiếu checksum, FK/RLS, audit và PAPER ledger trước/sau restore cô lập."""
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=root,
        capture_output=True,
        timeout=30,
    )
    image = build_image_reference(root)
    ensure_image_available(root, image)
    source_project = f"crypidian-mb09-source-{uuid.uuid4().hex[:10]}"
    restore_project = f"crypidian-mb09-restore-{uuid.uuid4().hex[:10]}"
    environment = os.environ | {"CRYPIDIAN_APP_IMAGE": image}

    try:
        _compose(root, source_project, environment, "up", "-d", "--wait", "postgres")
        _compose(
            root,
            source_project,
            environment,
            "run",
            "--rm",
            "--no-deps",
            "db-provisioner",
        )
        _compose(
            root,
            source_project,
            environment,
            "run",
            "--rm",
            "--no-deps",
            "migrator",
            "alembic",
            "upgrade",
            "head",
        )
        _compose(root, restore_project, environment, "up", "-d", "--wait", "postgres")
        _compose(
            root,
            restore_project,
            environment,
            "run",
            "--rm",
            "--no-deps",
            "db-provisioner",
        )
        _compose(
            root,
            restore_project,
            environment,
            "run",
            "--rm",
            "--no-deps",
            "migrator",
            "alembic",
            "upgrade",
            "head",
        )

        identities = [
            {
                key: str(uuid.uuid4())
                for key in (
                    "workspace",
                    "user",
                    "membership",
                    "account",
                    "settings",
                    "seed",
                    "checkpoint",
                    "audit",
                    "request",
                )
            }
            for _ in range(2)
        ]
        seed_statements: list[str] = []
        for index, ids in enumerate(identities, start=1):
            hash_value = f"{index:x}" * 64
            seed_statements.extend(
                [
                    "INSERT INTO workspace (id, name, slug, mode, status) "
                    f"VALUES ('{ids['workspace']}', 'Synthetic workspace {index}', "
                    f"'mb09-synthetic-{index}-{ids['workspace'][:8]}', 'PAPER', 'ACTIVE');",
                    "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                    f"VALUES ('{ids['user']}', 'mb09-{index}@example.test', 'synthetic-placeholder', 'ACTIVE');",
                    "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                    f"VALUES ('{ids['membership']}', '{ids['workspace']}', '{ids['user']}', 'ACTIVE');",
                    "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                    f"VALUES ('{uuid.uuid4()}', '{ids['workspace']}', '{ids['membership']}', 'owner');",
                    "INSERT INTO trading_account "
                    "(id, workspace_id, name, venue, mode, environment, status, max_notional) "
                    f"VALUES ('{ids['account']}', '{ids['workspace']}', 'Synthetic account {index}', "
                    "'binance_usdm', 'PAPER', 'local', 'ENABLED', 10000);",
                    "INSERT INTO workspace_settings_version "
                    "(id, workspace_id, version, schema_version, settings_json, settings_hash, "
                    "status, revision, created_by) "
                    f"VALUES ('{ids['settings']}', '{ids['workspace']}', 1, 1, '{{}}'::jsonb, "
                    f"'{hash_value}', 'DRAFT', 1, '{ids['membership']}');",
                    "INSERT INTO paper_account_seed "
                    "(id, bot_id, workspace_id, trading_account_id, quote_asset, initial_equity, "
                    "source_settings_version_id, source_settings_hash, idempotency_key) "
                    f"VALUES ('{ids['seed']}', (SELECT id FROM bot_instance WHERE workspace_id = "
                    f"'{ids['workspace']}' AND trading_account_id = '{ids['account']}'), "
                    f"'{ids['workspace']}', "
                    f"'{ids['account']}', 'USDT', {10000 * index}, '{ids['settings']}', "
                    f"'{hash_value}', 'mb09-synthetic-seed-{index}');",
                    "INSERT INTO paper_execution_checkpoint "
                    "(id, bot_id, workspace_id, account_id, mode, revision, event_key, event_hash, "
                    "event_at, schema_version, policy_hash, snapshot_hash, snapshot_payload) "
                    f"VALUES ('{ids['checkpoint']}', (SELECT id FROM bot_instance WHERE workspace_id = "
                    f"'{ids['workspace']}' AND trading_account_id = '{ids['account']}'), "
                    f"'{ids['workspace']}', "
                    f"'{ids['account']}', 'PAPER', 1, 'mb09-synthetic-checkpoint-{index}', "
                    f"'{hash_value}', now(), 2, '{hash_value}', '{hash_value}', "
                    f'\'{{"schema_version":2,"fixture":{index}}}\');',
                    "INSERT INTO audit_event "
                    "(id, workspace_id, actor_membership_id, action, target_type, target_id, "
                    "reason, request_id, occurred_at) "
                    f"VALUES ('{ids['audit']}', '{ids['workspace']}', '{ids['membership']}', "
                    "'MB09_SYNTHETIC_MIGRATION_DRILL', 'workspace', "
                    f"'{ids['workspace']}', 'synthetic anonymized fixture', '{ids['request']}', now());",
                ]
            )
        seed_sql = "\n".join(seed_statements)
        _compose(
            root,
            source_project,
            environment,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "crypidian_admin",
            "-d",
            "crypidian",
            stdin=seed_sql,
        )

        source_snapshot = _snapshot(root, source_project, environment, "crypidian")
        snapshot_payload = source_snapshot["payload"]
        assert isinstance(snapshot_payload, dict)
        row_counts = {name: len(rows) for name, rows in snapshot_payload["rows"].items()}
        assert row_counts == {
            "workspace": 2,
            "user_account": 2,
            "user_membership": 2,
            "role_binding": 2,
            "trading_account": 2,
            "bot_instance": 2,
            "workspace_settings_version": 2,
            "paper_account_seed": 2,
            "paper_execution_checkpoint": 2,
            "audit_event": 2,
        }
        assert set(snapshot_payload["foreign_key_violations"].values()) == {0}
        assert snapshot_payload["rls"] == {
            "workspace": [False, False],
            "user_membership": [True, True],
            "trading_account": [True, True],
            "bot_instance": [True, True],
            "workspace_settings_version": [True, True],
            "paper_account_seed": [True, True],
            "paper_execution_checkpoint": [True, True],
            "audit_event": [True, True],
        }

        backup_dir = tmp_path / "backups"
        restore_dir = tmp_path / "restore"
        object_manifest = tmp_path / "object_store_manifest.json"
        object_manifest.write_text(
            '{"artifacts": ["synthetic-model.bin"], "sha256": "deadbeef"}', encoding="utf-8"
        )
        passphrase = "e2e-mb09-drill-passphrase-2026"
        backup_id = f"bkp-mb09-{uuid.uuid4().hex[:8]}"
        manifest_path = run_encrypted_backup(
            source_project=source_project,
            postgres_service="postgres",
            db_user="crypidian_admin",
            db_name="crypidian",
            output_dir=backup_dir,
            backup_id=backup_id,
            operator_id="synthetic-e2e-operator",
            passphrase=passphrase,
            object_manifest_path=object_manifest,
            secret_canaries=("CANARY_BINANCE_SECRET_999",),
            min_free_bytes=10 * 1024 * 1024,
        )
        assert manifest_path.is_file()
        assert not (backup_dir / f"{backup_id}.pgdump.sql").exists()

        report_path = run_isolated_postgres_restore_drill(
            manifest_path=manifest_path,
            backup_dir=backup_dir,
            restore_dir=restore_dir,
            target_environment="isolated-drill",
            source_project=source_project,
            target_project=restore_project,
            postgres_service="postgres",
            db_user="crypidian_admin",
            isolated_db_name="crypidian_restore_drill",
            passphrase=passphrase,
            max_rpo_seconds=900,
            max_rto_seconds=300,
            min_free_bytes=10 * 1024 * 1024,
        )
        assert report_path.is_file()
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["verified"] is True
        assert report["rpo_within_sla"] is True
        assert report["rto_within_sla"] is True
        assert report["rto_seconds"] >= 0.0
        assert report["db_verification"]["isolated_database"] == "crypidian_restore_drill"
        assert report["db_verification"]["alembic_version"] == snapshot_payload["alembic_version"]

        restored_snapshot = _snapshot(root, restore_project, environment, "crypidian_restore_drill")
        assert restored_snapshot == source_snapshot
        assert restored_snapshot["sha256"] == source_snapshot["sha256"]
        _compose(
            root,
            restore_project,
            environment,
            "run",
            "--rm",
            "--no-deps",
            "-e",
            "TRADING_BOT_DATABASE_NAME=crypidian_restore_drill",
            "db-provisioner",
        )
        restored = _compose(
            root,
            restore_project,
            environment,
            "run",
            "--rm",
            "--no-deps",
            "-e",
            "TRADING_BOT_DATABASE_NAME=crypidian_restore_drill",
            "migrator",
            "alembic",
            "check",
        )
        assert "No new upgrade operations detected" in restored.stdout

        with pytest.raises(RestoreVerificationError, match="Giải mã"):
            run_isolated_postgres_restore_drill(
                manifest_path=manifest_path,
                backup_dir=backup_dir,
                restore_dir=tmp_path / "restore_bad_pass",
                target_environment="isolated-drill",
                source_project=source_project,
                target_project=restore_project,
                postgres_service="postgres",
                db_user="crypidian_admin",
                isolated_db_name="crypidian_restore_drill_bad",
                passphrase="wrong-passphrase",
                min_free_bytes=10 * 1024 * 1024,
            )
    finally:
        for project in (restore_project, source_project):
            _compose(root, project, environment, "down", "-v", "--remove-orphans")
            _assert_project_removed(project)
