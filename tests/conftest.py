import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helpers import make_config  # noqa: E402


@pytest.fixture
def cfg_factory(tmp_path):
    def factory(**overrides):
        return make_config(tmp_path, **overrides)

    return factory


@pytest.fixture
def transcripts_dir(tmp_path):
    d = tmp_path / "transcripts"
    d.mkdir()
    return d
