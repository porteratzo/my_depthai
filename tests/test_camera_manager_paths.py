"""CameraManager paths the other suites leave out.

- Every allow-listed camera action, against a component spec'd on the real ``CameraConfigModule`` (so a
  renamed component method fails here instead of passing on a bare mock), with the setting it persists.
- Bad action params becoming ``ValueError`` (the web layer's 400), and ROI scaling falling back to the frame
  size when the sensor size cannot be read.
- Initialization and reconnect failure paths: a camera that never connects is closed and left out, a
  reconnect replaces the old instance even when closing it fails, and a reconnect that finishes after
  ``close_all`` closes what it opened.
"""

from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

import mydepthai.camera_manager.camera_manager as cm_mod
from mydepthai.camera_manager.camera_manager import CameraManager
from mydepthai.depthai_controllers.modules.camera_module import CameraConfigModule

pytestmark = pytest.mark.unit


def _manager_with_camera(settings: Dict[str, Any] | None = None) -> "tuple[CameraManager, Any, Any]":
    cfg: Dict[str, Any] = {"id": 0, "camera_type": "color"}
    if settings is not None:
        cfg["settings"] = settings
    manager = CameraManager(config_dict={"cam1": cfg})
    camera = MagicMock()
    component = MagicMock(spec=CameraConfigModule)
    camera.components = {"color": component}
    manager.cameras["cam1"] = camera
    return manager, camera, component


class TestActions:
    @pytest.mark.parametrize(
        "action,method",
        [
            ("trigger_auto_focus_macro", "trigger_auto_focus_macro"),
            ("trigger_auto_focus_EDOF", "trigger_auto_focus_EDOF"),
        ],
    )
    def test_one_shot_focus_triggers(self, action: str, method: str) -> None:
        manager, _, component = _manager_with_camera()
        assert manager.send_camera_action("cam1", "color", action) == {"status": "ok", "action": action}
        getattr(component, method).assert_called_once_with()

    @pytest.mark.parametrize(
        "action,method",
        [
            ("continuous_auto_focus", "continuous_auto_focus"),
            ("continuous_pic_auto_focus", "continuous_pic_auto_focus"),
        ],
    )
    def test_continuous_focus_drops_the_saved_manual_focus(self, action: str, method: str) -> None:
        manager, _, component = _manager_with_camera({"focus": 120, "iso": 400})
        manager.send_camera_action("cam1", "color", action)
        getattr(component, method).assert_called_once_with()
        assert manager.config["cam1"]["settings"] == {"iso": 400}

    def test_auto_exposure_drops_the_saved_exposure_and_iso(self) -> None:
        manager, _, component = _manager_with_camera({"exposure": 9000, "iso": 400, "focus": 3})
        manager.send_camera_action("cam1", "color", "set_auto_exposure")
        component.set_auto_exposure.assert_called_once_with()
        assert manager.config["cam1"]["settings"] == {"focus": 3}

    def test_manual_focus_is_applied_and_saved(self) -> None:
        manager, _, component = _manager_with_camera()
        manager.send_camera_action("cam1", "color", "set_focus", {"lens_position": 130})
        component.set_focus.assert_called_once_with(130)
        assert manager.config["cam1"]["settings"]["focus"] == 130

    def test_exposure_compensation_in_range_is_applied_and_saved(self) -> None:
        manager, _, component = _manager_with_camera()
        manager.send_camera_action("cam1", "color", "set_exposure_compensation", {"value": "-3"})
        component.set_exposure_compensation.assert_called_once_with(-3)
        assert manager.config["cam1"]["settings"]["exposure_compensation"] == -3

    @pytest.mark.parametrize("max_us,ok", [(1, True), (33333, True), (0, False), (40000, False)])
    def test_exposure_limit_bounds(self, max_us: int, ok: bool) -> None:
        manager, _, component = _manager_with_camera()
        if ok:
            manager.send_camera_action("cam1", "color", "set_exposure_limit", {"max_us": max_us})
            component.set_auto_exposure_limit.assert_called_once_with(max_us)
            assert manager.config["cam1"]["settings"]["exposure_limit_us"] == max_us
        else:
            with pytest.raises(ValueError, match="exposure_limit_us"):
                manager.send_camera_action("cam1", "color", "set_exposure_limit", {"max_us": max_us})
            component.set_auto_exposure_limit.assert_not_called()

    def test_af_lens_range_is_applied_and_saved(self) -> None:
        manager, _, component = _manager_with_camera()
        manager.send_camera_action(
            "cam1", "color", "set_af_lens_range", {"infinity_pos": 10, "macro_pos": 200}
        )
        component.set_auto_focus_lens_range.assert_called_once_with(10, 200)
        assert manager.config["cam1"]["settings"]["af_lens_range"] == [10, 200]

    def test_exposure_region_scales_to_the_sensor(self) -> None:
        manager, camera, component = _manager_with_camera()
        manager._last_metadata["cam1"] = {"frame_width": 400, "frame_height": 300}
        feat = MagicMock(socket=cm_mod.dai.CameraBoardSocket.CAM_A, width=4000, height=3000)
        camera.device.getConnectedCameraFeatures.return_value = [feat]
        manager.send_camera_action("cam1", "color", "set_exposure_region", {"x": 10, "y": 20, "w": 0, "h": 5})
        component.set_Exposure_Region.assert_called_once_with(100, 200, 1, 50)  # a zero size becomes 1
        assert manager.config["cam1"]["settings"]["ae_region"] == [10, 20, 0, 5]

    def test_region_falls_back_to_frame_size_when_the_device_is_gone(self) -> None:
        manager, camera, component = _manager_with_camera()
        manager._last_metadata["cam1"] = {"frame_width": 400, "frame_height": 300}
        camera.device = None
        manager.send_camera_action("cam1", "color", "set_focus_region", {"x": 10, "y": 20, "w": 30, "h": 40})
        component.set_Focus_Region.assert_called_once_with(10, 20, 30, 40)

    def test_region_on_an_unknown_component_type_is_rejected(self) -> None:
        manager, camera, component = _manager_with_camera()
        camera.components = {"weird": component}
        manager._last_metadata["cam1"] = {"frame_width": 400, "frame_height": 300}
        with pytest.raises(ValueError, match="Unknown camera type"):
            manager.send_camera_action("cam1", "weird", "set_focus_region", {"x": 0, "y": 0, "w": 1, "h": 1})

    @pytest.mark.parametrize(
        "action,params,match",
        [
            ("set_exposure", {"iso": 100}, "missing required param"),
            ("set_focus_region", {"x": 1}, "missing required param"),
            ("set_exposure_compensation", {"value": None}, "invalid param value"),
            ("set_exposure_limit", {"max_us": "fast"}, "invalid param value"),
        ],
    )
    def test_bad_params_are_value_errors(self, action: str, params: dict, match: str) -> None:
        manager, _, _ = _manager_with_camera()
        manager._last_metadata["cam1"] = {"frame_width": 400, "frame_height": 300}
        with pytest.raises(ValueError, match=match):
            manager.send_camera_action("cam1", "color", action, params)

    def test_every_allow_listed_action_calls_a_real_component_method(self) -> None:
        """Parity: each handler calls only methods CameraConfigModule has (a spec'd mock raises if not)."""
        params = {
            "set_exposure": {"exposure_us": 1000, "iso": 100},
            "set_focus": {"lens_position": 100},
            "set_ae_lock": {"locked": False},
            "set_exposure_compensation": {"value": 0},
            "set_exposure_limit": {"max_us": 100},
            "set_af_lens_range": {"infinity_pos": 0, "macro_pos": 255},
            "set_focus_region": {"x": 0, "y": 0, "w": 1, "h": 1},
            "set_exposure_region": {"x": 0, "y": 0, "w": 1, "h": 1},
        }
        for action in CameraManager._CAMERA_ACTIONS:
            manager, camera, _ = _manager_with_camera()
            camera.device = None
            manager._last_metadata["cam1"] = {"frame_width": 10, "frame_height": 10}
            assert manager.send_camera_action("cam1", "color", action, params.get(action))["status"] == "ok"


class TestInitAndReconnectFailures:
    def test_camera_that_never_connects_is_closed_and_left_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cam = MagicMock()
        cam.wait_for_cam.return_value = False
        cam.close.side_effect = RuntimeError("already gone")  # best-effort close must not raise
        monkeypatch.setattr(cm_mod, "BasicDAICamera", lambda **kw: cam)
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color"}})
        assert manager._initialize_single_camera("cam1", manager.config["cam1"], False) is False
        assert "cam1" not in manager.cameras
        cam.close.assert_called_once_with(force=True)

    def test_camera_that_fails_while_building_is_closed_and_left_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cam = MagicMock()
        cam.wait_for_cam.return_value = True
        cam.build.side_effect = RuntimeError("pipeline error")
        monkeypatch.setattr(cm_mod, "BasicDAICamera", lambda **kw: cam)
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color"}})
        assert manager._initialize_single_camera("cam1", manager.config["cam1"], False) is False
        assert "cam1" not in manager.cameras
        cam.close.assert_called_once_with(force=True)

    def test_warmup_sleeps_before_handing_the_camera_over(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cam = MagicMock()
        cam.wait_for_cam.return_value = True
        monkeypatch.setattr(cm_mod, "BasicDAICamera", lambda **kw: cam)
        slept = []
        monkeypatch.setattr(cm_mod.time, "sleep", slept.append)
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color", "warmup_time": 2.5}})
        assert manager._initialize_single_camera("cam1", manager.config["cam1"], False) is True
        assert slept == [2.5] and manager.cameras["cam1"] is cam

    def test_reconnect_replaces_the_old_camera_even_if_closing_it_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color"}})
        old = MagicMock()
        old.close.side_effect = RuntimeError("wedged")
        manager.cameras["cam1"] = old
        new = MagicMock()
        new.wait_for_cam.return_value = True
        monkeypatch.setattr(cm_mod, "BasicDAICamera", lambda **kw: new)
        assert manager._reconnect_camera("cam1") is True
        assert manager.cameras["cam1"] is new and "cam1" not in manager._reconnecting

    def test_reconnect_of_an_unconfigured_camera_or_one_in_progress_is_refused(self) -> None:
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color"}})
        assert manager._reconnect_camera("nope") is False
        manager._reconnecting.add("cam1")
        assert manager._reconnect_camera("cam1") is False
        assert manager.revive_camera("nope") is False

    def test_failed_reconnect_reports_false_and_clears_the_in_progress_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color"}})
        monkeypatch.setattr(manager, "_initialize_single_camera", MagicMock(return_value=False))
        assert manager._reconnect_camera("cam1") is False
        monkeypatch.setattr(manager, "_initialize_single_camera", MagicMock(side_effect=RuntimeError("boom")))
        assert manager._reconnect_camera("cam1") is False
        assert manager._reconnecting == set()

    def test_a_reconnect_finishing_after_close_all_closes_what_it_opened(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = CameraManager(config_dict={"cam1": {"id": 0, "camera_type": "color"}})
        late = MagicMock()
        late.close.side_effect = RuntimeError("closing anyway")

        def init(cam_id: str, cfg: dict, ss: bool) -> bool:
            manager.cameras[cam_id] = late
            manager._closed.set()  # close_all ran while this reconnect was connecting
            return True

        monkeypatch.setattr(manager, "_initialize_single_camera", init)
        assert manager._reconnect_camera("cam1") is False
        assert "cam1" not in manager.cameras
        late.close.assert_called_once_with(force=True)


class TestFrames:
    def test_get_frames_all_walks_every_component_output(self) -> None:
        manager, camera, component = _manager_with_camera()
        component.outputs_config = {"preview": {}, "video": {}}
        camera.get_frame.side_effect = lambda cam, out_type, **kw: None if out_type == "video" else "img"
        assert manager.get_frames_all() == {"cam1": {"color": {"preview": "img"}}}

    def test_get_frame_with_metadata_caches_metadata_and_survives_errors(self) -> None:
        manager, camera, _ = _manager_with_camera()
        camera.get_frame_with_metadata.return_value = ("img", {"frame_width": 4})
        assert manager.get_frame_with_metadata("cam1", "color", "preview", timeout=0.5) == (
            "img",
            {"frame_width": 4},
        )
        assert manager.get_cached_metadata("cam1") == {"frame_width": 4}
        camera.get_frame_with_metadata.side_effect = RuntimeError("X_LINK_ERROR")
        assert manager.get_frame_with_metadata("cam1", "color", "preview") is None
        assert manager.get_frame_with_metadata("nope", "color", "preview") is None
        assert (
            manager.get_frame_with_metadata("nope", "color", "preview") is None
        )  # second miss logs at DEBUG
