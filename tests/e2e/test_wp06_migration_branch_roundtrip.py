"""Kiểm tra riêng roundtrip của migration WP06 trên từng nhánh."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available

from tests.e2e.test_learning_fold_outcome_verifier import _compose


def _prepare_stack(root: Path, prefix: str) -> tuple[str, str, dict[str, str]]:
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    project = f"{prefix}-{uuid4().hex[:10]}"
    image = build_image_reference(root)
    environment = os.environ | {
        "CRYPIDIAN_APP_IMAGE": image,
        "CRYPIDIAN_E2E_WORKSPACE_ID": str(uuid4()),
    }
    ensure_image_available(root, image)
    _compose(
        root,
        project,
        environment,
        "up",
        "--detach",
        "--wait",
        "--wait-timeout",
        "180",
        "postgres",
    )
    _compose(root, project, environment, "run", "--rm", "--no-deps", "db-provisioner")
    return project, image, environment


def _run_probe(root: Path, project: str, environment: dict[str, str], mode: str) -> dict:
    output = _compose(
        root,
        project,
        environment | {"WP06_STATE": json.dumps({})},
        "run",
        "--rm",
        "--no-deps",
        "-e",
        "CRYPIDIAN_E2E_WORKSPACE_ID",
        "-e",
        "WP06_STATE",
        "--volume",
        f"{root / 'tests'}:/e2e-tests:ro",
        "--volume",
        f"{root / '.secrets/database_candidate_builder_password'}"
        ":/run/secrets/database_candidate_builder_password:ro",
        "migrator",
        "python",
        "/e2e-tests/e2e/probes/wp06_candidate_universe_proof.py",
        mode,
    )
    return json.loads(output.stdout.strip().splitlines()[-1])


def _migrator(root: Path, project: str, environment: dict[str, str], *args: str):
    return _compose(root, project, environment, "run", "--rm", "--no-deps", "migrator", *args)


def test_manifest_comparator_policy_survives_downgrade_and_upgrade() -> None:
    root = Path(__file__).parents[2]
    project, _, environment = _prepare_stack(root, "crypidian-comparator-roundtrip")
    try:
        _migrator(root, project, environment, "alembic", "upgrade", "f4b6d8e0a2c5")
        installed = _run_probe(root, project, environment, "comparator-state")
        assert installed == {
            "role_secure": True,
            "unsafe_membership": False,
            "policy_workspace_scoped": True,
            "payload_function_owner": "crypidian_manifest_comparator",
        }

        _migrator(root, project, environment, "alembic", "downgrade", "f2a4c6e8b0d3")
        downgraded = _run_probe(root, project, environment, "comparator-state")
        assert downgraded == {
            "role_secure": True,
            "unsafe_membership": False,
            "policy_workspace_scoped": True,
            "payload_function_owner": None,
        }

        _migrator(root, project, environment, "alembic", "upgrade", "f4b6d8e0a2c5")
        upgraded_again = _run_probe(root, project, environment, "comparator-state")
        assert upgraded_again == installed
    finally:
        _compose(root, project, environment, "down", "--volumes", "--remove-orphans")


def test_candidate_proof_migration_empty_downgrade_and_upgrade_roundtrip() -> None:
    root = Path(__file__).parents[2]
    project, _, environment = _prepare_stack(root, "crypidian-candidate-roundtrip")
    try:
        _migrator(root, project, environment, "alembic", "upgrade", "e6c8a0b2d4f7")
        _migrator(root, project, environment, "alembic", "downgrade", "e5b7c9d1f3a6")
        assert _run_probe(root, project, environment, "empty-downgrade") == {
            "locker_role_removed": True
        }

        _migrator(root, project, environment, "alembic", "upgrade", "e6c8a0b2d4f7")
        current = _migrator(root, project, environment, "alembic", "current")
        assert "e6c8a0b2d4f7" in current.stdout
    finally:
        _compose(root, project, environment, "down", "--volumes", "--remove-orphans")


def test_backtest_worker_market_policy_upgrade_and_downgrade_roundtrip() -> None:
    root = Path(__file__).parents[2]
    project, _, environment = _prepare_stack(root, "crypidian-market-policy-roundtrip")
    previous_roles = sorted(
        [
            "crypidian_ingestion_worker",
            "crypidian_trainer_worker",
            "crypidian_trading_runtime",
        ]
    )
    replay_roles = sorted([*previous_roles, "crypidian_backtest_worker"])
    expected_previous = {
        "market_bar_roles": previous_roles,
        "market_instrument_roles": previous_roles,
        "workspace_predicate": True,
    }
    expected_replay = {
        "market_bar_roles": replay_roles,
        "market_instrument_roles": replay_roles,
        "workspace_predicate": True,
    }
    try:
        _migrator(root, project, environment, "alembic", "upgrade", "3b8d5f2a9c14")
        assert (
            _run_probe(root, project, environment, "market-data-policy-state") == expected_previous
        )

        _migrator(root, project, environment, "alembic", "upgrade", "4c9e2a1b7d08")
        assert _run_probe(root, project, environment, "market-data-policy-state") == expected_replay

        _migrator(root, project, environment, "alembic", "downgrade", "3b8d5f2a9c14")
        assert (
            _run_probe(root, project, environment, "market-data-policy-state") == expected_previous
        )

        _migrator(root, project, environment, "alembic", "upgrade", "4c9e2a1b7d08")
        assert _run_probe(root, project, environment, "market-data-policy-state") == expected_replay
    finally:
        _compose(root, project, environment, "down", "--volumes", "--remove-orphans")
