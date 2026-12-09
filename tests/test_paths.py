"""Repo-root paths must survive the src layout (src/engine/...)."""

from engine.config import CONFIG_DIR
from engine.data.common import REPO_ROOT


def test_repo_root_and_config_dir() -> None:
    assert (REPO_ROOT / "pyproject.toml").is_file()
    assert CONFIG_DIR == REPO_ROOT / "config"
    assert (CONFIG_DIR / "market.yaml").is_file()
