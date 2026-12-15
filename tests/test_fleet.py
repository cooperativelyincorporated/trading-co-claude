import json
import os
import stat

from conftest import make_core
from tradingco.fleet import FLEET, seed_fleet


def test_seed_fleet(market, sim, now, tmp_path):
    c = make_core(market, sim, now)
    keys = tmp_path / "keys.json"
    seed_fleet(c, keys)
    assert len(FLEET) == 16
    assert len(c.portfolios_for()) == 48
    data = json.loads(keys.read_text())
    assert set(data) == set(FLEET)
    assert stat.S_IMODE(os.stat(keys).st_mode) == 0o600
    assert c.authenticate(data["claude"]).id == "claude"
    # Running again changes nothing and keeps keys valid.
    seed_fleet(c, keys)
    assert len(c.portfolios_for()) == 48
    assert c.authenticate(data["claude"]).id == "claude"
