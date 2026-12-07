"""The broker against a real Redis, read back through tep-shared's CameraServiceClient (Q-S4 A).

Runs only when ``REDIS_URL`` is set (CI starts a Redis service container). Each test uses its own key prefix
and legacy stream name and deletes its keys afterwards.
"""

import importlib.util
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock
from urllib.parse import urlparse

import numpy as np
import pytest

redis = pytest.importorskip("redis")
REDIS_URL = os.environ.get("REDIS_URL", "")
pytestmark = [pytest.mark.unit, pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL not set")]

_BROKER_PATH = Path(__file__).resolve().parents[2] / "mydepthai" / "broker" / "camera_broker.py"
FRAME = np.full((48, 64, 3), 127, dtype=np.uint8)


@pytest.fixture(scope="module")
def broker_mod() -> Any:
    mod_name = "my_depthai_broker_redis_contract"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _BROKER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def space() -> Iterator[dict]:
    tag = uuid.uuid4().hex[:10]
    raw = redis.Redis.from_url(REDIS_URL)
    yield {"prefix": f"t{tag}", "legacy": f"t{tag}:camera_frames"}
    keys = list(raw.scan_iter(match=f"t{tag}*", count=1000))
    if keys:
        raw.delete(*keys)
    raw.close()


def _conn() -> dict:
    url = urlparse(REDIS_URL)
    return {
        "redis_host": url.hostname or "localhost",
        "redis_port": url.port or 6379,
        "redis_db": int((url.path or "/0").lstrip("/") or 0),
        "redis_password": url.password,
    }


def _broker(broker_mod: Any, space: dict, config: dict, **kw: Any) -> Any:
    broker = broker_mod.CameraBroker(
        stream_name=space["legacy"],
        frames_prefix=space["prefix"],
        fps=30,
        publish_thread=False,
        **_conn(),
        **kw,
    )
    broker.camera_manager = MagicMock(config=config)
    return broker


def _client(space: dict) -> Any:
    from shared.camera_service import CameraServiceClient

    return CameraServiceClient(stream_name=space["legacy"], frames_prefix=space["prefix"], **_conn())


def test_slow_camera_survives_a_fast_one_and_reads_back(broker_mod: Any, space: dict) -> None:
    config = {
        "slow": {"camera_type": "color", "outputs": ["preview"], "fpss": [1]},
        "fast": {"camera_type": "color", "outputs": ["preview"], "fpss": [30]},
    }
    broker = _broker(broker_mod, space, config)
    assert broker.publish_frame(
        "slow", "color", "preview", FRAME, capture_timestamp="2026-12-06T10:00:00+00:00"
    )
    for _ in range(200):
        broker.publish_frame("fast", "color", "preview", FRAME)
    client = _client(space)
    slow = client.latest("slow")
    assert slow is not None and slow["capture_source"] == "device" and slow["frame"][:2] == b"\xff\xd8"
    assert sorted(client.list_camera_ids()) == ["fast", "slow"]
    records = {r["camera_id"]: r for r in client.cameras()}
    assert records["fast"]["last_seq"] == {"preview": 199}
    assert records["slow"]["fps"] == {"preview": 1.0}
    client.close()
    broker.stop()


def test_placeholder_reaches_only_the_old_stream(broker_mod: Any, space: dict) -> None:
    broker = _broker(broker_mod, space, {"cam": {"camera_type": "color", "outputs": ["preview"]}})
    assert broker.publish_frame("cam", "color", "preview", FRAME, is_fallback=True)
    client = _client(space)
    # No registry yet: the client is on the old stream, and skips placeholders there as before.
    assert client.get_frame_with_timestamp("cam") == (None, None, None)
    assert client.get_frame("cam", include_fallback=True)[0] == "cam"
    raw = redis.Redis.from_url(REDIS_URL)
    assert raw.exists(f"{space['prefix']}:cameras") == 0
    raw.close()
    client.close()
    broker.stop()


def test_old_readers_keep_working_during_the_transition(broker_mod: Any, space: dict) -> None:
    broker = _broker(broker_mod, space, {"cam": {"camera_type": "color", "outputs": ["preview"]}})
    broker.publish_frame("cam", "color", "preview", FRAME, capture_timestamp="2026-12-06T10:00:00+00:00")
    old_reader = _client(space)
    old_reader.legacy_fallback = True
    old_reader._layout_checked_at = float("inf")  # pretend the registry check said "old layout"
    old_reader._layout_v2 = False
    assert old_reader.get_frame_with_timestamp("cam")[0] == "cam"
    old_reader.close()
    broker.stop()


def test_reload_removes_a_camera(broker_mod: Any, space: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    old = {
        "a": {"camera_type": "color", "outputs": ["preview"]},
        "b": {"camera_type": "color", "outputs": ["preview"]},
    }
    new = {"b": old["b"]}
    broker = _broker(broker_mod, space, old, config_dict=new)
    broker.publish_frame("a", "color", "preview", FRAME)
    broker.publish_frame("b", "color", "preview", FRAME)
    monkeypatch.setattr(broker_mod, "validate_camera_config", lambda cfg: None)
    monkeypatch.setattr(broker_mod, "CameraManager", lambda **kw: MagicMock(config=new))
    broker.reload_cameras()
    client = _client(space)
    assert [r["camera_id"] for r in client.cameras()] == ["b"]
    assert client.latest("a") is None
    client.close()
    broker.stop()
