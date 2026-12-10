"""The extension in the user's own Edge: Wise keeps a pairing code in extension/wisp.json and opens Edge when the
paired extension is offline. Wise no longer starts a separate Edge (it logged the user out of their own)."""
import asyncio
import json

from wisp import edge


class Bridge:
    def __init__(self, paired=False, online=False):
        self.paired, self.online, self.sites, self.codes = paired, online, set(), 0

    def status(self):
        return {"online": self.online, "paired": self.paired}

    def available(self, site):
        return self.online and site["domain"] in self.sites

    def make_code(self):
        self.codes += 1
        return {"code": f"CODE{self.codes}", "expires_in": 300}


def test_pairing_file_is_written_while_no_extension_is_online_and_kept_fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("WISP_BASE", "http://127.0.0.1:5000")
    bridge = Bridge()
    user = edge.UserEdge(bridge, tmp_path)
    assert user.refresh()
    data = json.loads((tmp_path / "wisp.json").read_text())
    assert data == {"base": "http://127.0.0.1:5000", "code": "CODE1", "dedicated": False, "rev": edge.revision(tmp_path)}
    assert not user.refresh()  # still fresh
    user.code_at -= edge.CODE_REFRESH + 1
    assert user.refresh() and bridge.codes == 2  # renewed before the 5-minute code expires
    bridge.online = True
    user.code_at -= edge.CODE_REFRESH + 1
    assert not user.refresh()  # an online extension needs no new code
    assert edge.UserEdge(bridge, tmp_path).refresh()  # but every Wise start writes the current code revision


def test_revision_changes_with_the_extension_code_only(tmp_path):
    (tmp_path / "background.mjs").write_text("a")
    first = edge.revision(tmp_path)
    (tmp_path / "wisp.json").write_text("{}")
    assert edge.revision(tmp_path) == first
    (tmp_path / "background.mjs").write_text("b")
    assert edge.revision(tmp_path) != first


def test_without_server_address_nothing_is_written_or_started(tmp_path, monkeypatch):
    monkeypatch.delenv("WISP_BASE", raising=False)
    started = []

    async def start(exe):
        started.append(exe)
    monkeypatch.setattr(edge, "START", start)
    user = edge.UserEdge(Bridge(paired=True), tmp_path)
    assert asyncio.run(user.ensure({"domain": "zhipin.com"}, wait=0.1)) is False
    assert not (tmp_path / "wisp.json").exists() and not started


def test_paired_but_offline_opens_the_users_edge_once_and_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("WISP_BASE", "http://127.0.0.1:5000")
    monkeypatch.setattr(edge, "edge_path", lambda: "msedge.exe")
    bridge, started = Bridge(paired=True), []

    async def start(exe):
        started.append(exe)

        async def come_online():
            await asyncio.sleep(0.2)
            bridge.online, bridge.sites = True, {"zhipin.com"}
        asyncio.get_running_loop().create_task(come_online())
    monkeypatch.setattr(edge, "START", start)
    user = edge.UserEdge(bridge, tmp_path)

    async def run():
        assert await user.ensure({"domain": "zhipin.com"}, wait=3)
        bridge.online = False
        assert not await user.ensure({"domain": "zhipin.com"}, wait=0.2)  # within START_EVERY: not opened again
    asyncio.run(run())
    assert started == ["msedge.exe"]


def test_never_paired_does_not_open_edge_and_online_without_the_site_does_not_wait(tmp_path, monkeypatch):
    monkeypatch.setenv("WISP_BASE", "http://127.0.0.1:5000")
    monkeypatch.setattr(edge, "edge_path", lambda: "msedge.exe")
    started = []

    async def start(exe):
        started.append(exe)
    monkeypatch.setattr(edge, "START", start)

    async def run():
        assert not await edge.UserEdge(Bridge(), tmp_path).ensure({"domain": "zhipin.com"}, wait=0.1)
        assert not await edge.UserEdge(Bridge(paired=True, online=True), tmp_path).ensure({"domain": "zhipin.com"},
                                                                                            wait=5)
    asyncio.run(run())
    assert not started
