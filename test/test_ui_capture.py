import stat
from unittest.mock import MagicMock, patch

import pytest

from InstaAddict.core import ui_capture
from InstaAddict.core import interaction


@pytest.fixture(autouse=True)
def fresh_run(monkeypatch):
    monkeypatch.setattr(ui_capture, "_saved_this_run", 0)


def device(xml="<hierarchy/>"):
    d = MagicMock()
    d.deviceV2.dump_hierarchy.return_value = xml
    return d


def test_disabled_without_capture_dir(monkeypatch):
    monkeypatch.delenv(ui_capture.CAPTURE_DIR_ENV, raising=False)
    d = device()
    assert ui_capture.capture_ui(d, "like-state-unreadable") is None
    d.deviceV2.dump_hierarchy.assert_not_called()


def test_saves_private_xml(monkeypatch, tmp_path):
    folder = tmp_path / "ui-captures"
    monkeypatch.setenv(ui_capture.CAPTURE_DIR_ENV, str(folder))
    path = ui_capture.capture_ui(device("<hierarchy>x</hierarchy>"), "Like state unreadable")
    assert path.read_text() == "<hierarchy>x</hierarchy>"
    assert path.name.endswith("-like-state-unreadable.xml")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_bounded_per_run_and_in_total(monkeypatch, tmp_path):
    monkeypatch.setenv(ui_capture.CAPTURE_DIR_ENV, str(tmp_path))
    saved = [ui_capture.capture_ui(device(), "profile-not-loaded") for _ in range(ui_capture.MAX_PER_RUN + 2)]
    assert sum(p is not None for p in saved) == ui_capture.MAX_PER_RUN
    monkeypatch.setattr(ui_capture, "_saved_this_run", 0)
    for i in range(ui_capture.MAX_KEPT):
        (tmp_path / f"old-{i}.xml").write_text("")
    d = device()
    assert ui_capture.capture_ui(d, "profile-not-loaded") is None
    d.deviceV2.dump_hierarchy.assert_not_called()


def test_dump_failure_never_raises(monkeypatch, tmp_path):
    monkeypatch.setenv(ui_capture.CAPTURE_DIR_ENV, str(tmp_path))
    d = MagicMock()
    d.deviceV2.dump_hierarchy.side_effect = RuntimeError("uiautomator gone")
    assert ui_capture.capture_ui(d, "like-state-unreadable") is None


def test_unreadable_like_state_is_captured_without_tapping():
    from test_like_state_rereads import run_reel
    with patch.object(interaction, "capture_ui") as capture:
        result, post, _, _ = run_reel([(None, None)] * interaction.LIKE_STATE_READS)
    capture.assert_called_once()
    assert capture.call_args.args[1] == "like-state-unreadable"
    post.like_video.assert_not_called()
    assert result[5] == 0


def test_readable_like_state_is_not_captured():
    from test_like_state_rereads import run_reel
    with patch.object(interaction, "capture_ui") as capture:
        run_reel([(False, MagicMock())])
    capture.assert_not_called()


def test_unloaded_profile_is_captured():
    from InstaAddict.core import filter as filter_module

    d = MagicMock()
    missing = MagicMock()
    missing.exists.return_value = False
    d.find.return_value = missing
    with patch.object(filter_module, "capture_ui") as capture, patch.object(filter_module, "random_sleep"):
        profile = filter_module.Filter().get_all_data(d)
    capture.assert_called_once_with(d, "profile-not-loaded")
    assert profile.followers is None
