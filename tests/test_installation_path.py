"""手动添加和编辑都应定位同一份 MuMu 安装的管理器。"""

from mumu_adapter.config import MuMuGame


def test_resolve_mumu_manager(tmp_path, monkeypatch):
    root = tmp_path / "MuMu Player"
    manager = root / "nx_main" / "MuMuManager.exe"
    launcher = manager.with_name("MuMuNxMain.exe")
    player = root / "nx_device" / "12.0" / "shell" / "MuMuNxDevice.exe"
    for file in (manager, launcher, player):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()

    monkeypatch.setenv("MUMU_TEST_ROOT", str(root))
    for path in (root, manager, launcher, player, "$MUMU_TEST_ROOT/nx_main"):
        game = MuMuGame.model_validate({"info": {"path": str(path)}})
        assert game.info.path == manager
    assert MuMuGame.Info(path="").path is None
    assert MuMuGame.Info(path=root / "missing.exe").path is None
