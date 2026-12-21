from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_agent_provider_import_graph_has_no_circular_dependency() -> None:
    """Import the production modules in a fresh interpreter, like systemd does."""
    repository_root = Path(__file__).resolve().parents[1]
    source_root = repository_root / "src"
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(source_root) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import linux_mcp_agent.agent; "
                "import linux_mcp_agent.autonomous_analysis; "
                "import linux_mcp_agent.provider_gateway"
            ),
        ],
        cwd=repository_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
