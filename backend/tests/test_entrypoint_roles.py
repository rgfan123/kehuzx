import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).parents[1]


@pytest.mark.parametrize(
    ("command", "configured_role", "required_role"),
    [
        ([sys.executable, "-c", "import app.main"], "migrate", "api"),
        ([sys.executable, "-m", "app.mcp_server"], "api", "mcp"),
        ([sys.executable, "-m", "app.bootstrap_admin"], "api", "bootstrap"),
        ([sys.executable, "-m", "alembic", "current"], "api", "migrate"),
    ],
)
def test_entrypoints_reject_the_wrong_app_role(command, configured_role, required_role):
    environment = os.environ.copy()
    environment.update(
        {
            "APP_ENVIRONMENT": "production",
            "APP_ROLE": configured_role,
            "DATABASE_URL": "sqlite:///:memory:",
            "SECRET_KEY": "entrypoint-test-secret-key-32-bytes",
        }
    )

    completed = subprocess.run(
        command,
        cwd=BACKEND_DIR,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert completed.returncode != 0
    assert f"requires APP_ROLE={required_role}" in completed.stderr
