"""The broker's side of the per-camera frame streams (tep-shared docs/CAMERA_STREAM_SPEC.md).

Covers what the broker adds around ``FrameStreamWriter``: the bounded drop-oldest publish queue and its
round robin, per-output fps, the legacy switch, removing a camera on reload, and drops in the status.
"""

import importlib.util
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

pytestmark = pytest.mark.unit

_BROKER_PATH = Path(__file__).parent.parent / "mydepthai" / "broker" / "camera_broker.py"


def _forward_pipeline(client: Any) -> Any:
    """Make ``client.pipeline()`` replay its queued commands on ``client`` itself."""

    class _Pipe:
        def __init__(self) -> None:
            self.calls: list = []

        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: self.calls.append((name, a, k))

        def execute(self) -> list:
            return [getattr(client, n)(*a, **k) for n, a, k in self.calls]

    client.pipeline = lambda transaction=True: _Pipe()
    return client


@pytest.fixture(scope="module")
def broker_mod() -> Any:
    mod_name = "my_depthai_broker_frame_streams_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _BROKER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def client() -> MagicMock:
    return _forward_pipeline(MagicMock())


@pytest.fixture()
def make_broker(broker_mod: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(broker_mod.CameraBroker, "_create_redis_client", lambda self: client)

    def _make(**kw: Any) -> Any:
        args: dict = {"fps": 10, "jpeg_quality": 85}
        args.update(kw)
        return broker_mod.CameraBroker(**args)

    return _make


FRAME = np.zeros((8, 8, 3), dtype=np.uint8)


def _manager(config: dict) -> MagicMock:
    manager = MagicMock()
    manager.config = config
    return manager


class TestPublishQueue:
    def test_full_queue_drops_the_oldest_and_counts_it(self, make_broker: Any, client: MagicMock) -> None:
        broker = make_broker(publish_queue_size=2)
        broker._publisher = MagicMock()  # queue without a running thread
        for i in range(4):
            broker._submit("cam1", "color", "preview", FRAME, False, f"2026-12-06T10:00:0{i}+00:00")
        queued = [item[4] for item in broker._pending[("cam1", "preview")]]
        assert queued == ["2026-12-06T10:00:02+00:00", "2026-12-06T10:00:03+00:00"]  # newest kept
        assert broker.frame_writer.drops("cam1")["queue"] == 2

    def test_dropped_placeholder_is_not_counted(self, make_broker: Any) -> None:
        broker = make_broker(publish_queue_size=1)
        broker._publisher = MagicMock()
        broker._submit("cam1", "color", "preview", FRAME, True, None)
        broker._submit("cam1", "color", "preview", FRAME, False, None)
        assert broker.frame_writer.drops("cam1")["queue"] == 0

    def test_outputs_are_served_round_robin(self, make_broker: Any) -> None:
        broker = make_broker(publish_queue_size=5)
        broker._publisher = MagicMock()
        for _ in range(3):
            broker._submit("fast", "color", "preview", FRAME, False, None)
        broker._submit("slow", "color", "preview", FRAME, False, None)
        order = [broker._take_pending()[0] for _ in range(4)]  # type: ignore[index]
        assert order == ["fast", "slow", "fast", "fast"]

    def test_stop_publishes_what_is_queued(self, make_broker: Any, client: MagicMock) -> None:
        broker = make_broker()
        broker.camera_manager = _manager({"cam1": {"outputs": ["preview"]}})
        broker._start_publisher()
        broker._submit("cam1", "color", "preview", FRAME, False, None)
        broker._stop_publisher()
        assert broker._publisher is None
        assert [c.args[0] for c in client.xadd.call_args_list] == ["frames:cam1:preview", "camera_frames"]

    def test_inline_publishing_when_the_thread_is_off(self, make_broker: Any, client: MagicMock) -> None:
        broker = make_broker(publish_thread=False)
        broker._start_publisher()
        assert broker._publisher is None
        assert broker._submit("cam1", "color", "preview", FRAME, False, None) is True
        assert client.xadd.call_count == 2

    def test_publisher_survives_a_failing_frame(
        self, make_broker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broker = make_broker()
        calls: list = []

        def _boom(*a: Any, **k: Any) -> bool:
            calls.append(a[0])
            raise RuntimeError("bad frame")

        monkeypatch.setattr(broker, "publish_frame", _boom)
        broker._start_publisher()
        broker._submit("cam1", "color", "preview", FRAME, False, None)
        broker._submit("cam2", "color", "preview", FRAME, False, None)
        broker._stop_publisher()
        assert calls == ["cam1", "cam2"]


class TestWriting:
    def test_output_fps_is_capped_at_the_broker_rate(self, make_broker: Any) -> None:
        broker = make_broker(fps=5)
        broker.camera_manager = _manager(
            {"cam1": {"outputs": ["preview", "video", "fullvideo"], "fpss": [30, 2, None]}}
        )
        assert broker._output_fps("cam1", "preview") == 5.0
        assert broker._output_fps("cam1", "video") == 2.0
        assert broker._output_fps("cam1", "fullvideo") == 2.0  # CameraModule's default
        assert broker._output_fps("other", "preview") == 5.0

    def test_buffer_length_follows_fps_and_buffer_seconds(self, make_broker: Any, client: MagicMock) -> None:
        broker = make_broker(fps=10, buffer_seconds=5, camera_buffer_seconds={"cam1": 10})
        broker.camera_manager = _manager({"cam1": {"outputs": ["preview"], "fpss": [4]}})
        broker.publish_frame("cam1", "color", "preview", FRAME)
        assert client.xadd.call_args_list[0].kwargs["maxlen"] == 40  # 10 s x 4 fps

    def test_legacy_off_writes_only_the_new_stream(self, make_broker: Any, client: MagicMock) -> None:
        broker = make_broker(legacy_stream=False)
        assert broker.publish_frame("cam1", "color", "preview", FRAME) is True
        assert [c.args[0] for c in client.xadd.call_args_list] == ["frames:cam1:preview"]
        assert broker.publish_frame("cam1", "color", "preview", FRAME, is_fallback=True) is False
        assert client.xadd.call_count == 1  # no placeholder anywhere

    def test_prefix_is_applied(self, make_broker: Any, client: MagicMock) -> None:
        broker = make_broker(frames_prefix="lineA")
        broker.publish_frame("cam1", "color", "preview", FRAME)
        assert client.xadd.call_args_list[0].args[0] == "lineA:frames:cam1:preview"
        assert client.hset.call_args.args[0] == "lineA:cameras"

    def test_oversize_frame_is_dropped_without_a_reconnect(
        self, make_broker: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broker = make_broker(max_frame_bytes=10)
        reconnect = MagicMock()
        monkeypatch.setattr(broker, "_reconnect_redis", reconnect)
        assert broker.publish_frame("cam1", "color", "preview", FRAME) is False
        assert broker.frame_writer.drops("cam1")["oversize"] == 1
        reconnect.assert_not_called()
        client.xadd.assert_not_called()

    def test_placeholder_redis_error_reconnects(
        self, broker_mod: Any, make_broker: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broker = make_broker()
        client.xadd.side_effect = broker_mod.redis.ConnectionError("down")
        reconnect = MagicMock(return_value=False)
        monkeypatch.setattr(broker, "_reconnect_redis", reconnect)
        assert broker.publish_frame("cam1", "color", "preview", FRAME, is_fallback=True) is False
        reconnect.assert_called_once()
        assert broker._redis_connected is False


class TestLifecycle:
    def test_reload_removes_cameras_that_left_the_config(
        self, broker_mod: Any, make_broker: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = {"cam1": {"id": 0, "outputs": ["preview", "still"]}, "cam2": {"id": 1, "outputs": ["video"]}}
        new = {"cam2": {"id": 1, "outputs": ["video"]}}
        broker = make_broker(config_dict=new)
        broker.camera_manager = _manager(old)
        broker._pending[("cam1", "preview")] = broker_mod.deque([("color", "preview", "", FRAME, None)])
        monkeypatch.setattr(broker_mod, "validate_camera_config", lambda cfg: None)
        monkeypatch.setattr(broker_mod, "CameraManager", lambda **kw: _manager(new))

        result = broker.reload_cameras()

        assert result["cameras"] == ["cam2"]
        client.hdel.assert_called_once_with("cameras", "cam1")
        assert sorted(client.delete.call_args.args) == ["camera:cam1:alive", "frames:cam1:preview"]
        assert ("cam1", "preview") not in broker._pending

    def test_status_reports_drops(self, make_broker: Any) -> None:
        import threading

        broker = make_broker()
        manager = _manager({"cam1": {"id": 0, "outputs": ["preview"]}})
        manager._cameras_lock = threading.Lock()
        manager._last_frame_time = {}
        manager.get_camera_state.return_value = "online"
        broker.camera_manager = manager
        broker.frame_writer.count_queue_drop("cam1", "preview")
        assert broker.get_status()[0]["drops"] == {"queue": 1, "redis": 0, "oversize": 0}

    def test_reconnect_points_the_writer_at_the_new_client(
        self, broker_mod: Any, make_broker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broker = make_broker()
        fresh = _forward_pipeline(MagicMock())
        monkeypatch.setattr(broker_mod.CameraBroker, "_create_redis_client", lambda self: fresh)
        assert broker._reconnect_redis() is True
        assert broker.frame_writer.redis_client is fresh
