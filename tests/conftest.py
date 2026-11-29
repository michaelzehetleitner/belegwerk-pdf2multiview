from pathlib import Path

import pytest

from .helpers import INVENTED_PROFILE, write_profile


@pytest.fixture(autouse=True)
def invented_profile(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """Every test reads an invented profile, never the person's own data folder."""
    data = write_profile(tmp_path_factory.mktemp("belegwerk-data"), INVENTED_PROFILE)
    monkeypatch.setenv("BELEGWERK_DATA", str(data))
    return data
