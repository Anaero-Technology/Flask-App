"""Third (electrochemical) manifold: serial protocol, API and test start.

Needs no hardware: an emulated Chimera answers on a pseudo-terminal the way the
third-manifold firmware does, including the misspelt "faield".
Run from backend/ with: python -m pytest tests/test_ec_manifold.py
"""
import json
import os
import pty
import tempfile
import threading
import time
import tty

import pytest

os.environ["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["DISABLE_AUTO_CONNECT"] = "1"
os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-0123456789abcdef")

from flask_jwt_extended import create_access_token

from app import app, device_manager
from chimera_handler import ChimeraHandler
from database.models import (ChimeraConfiguration, ChimeraRawData, Device, Test,
                             User, db)


class FakeChimera:
    """Just enough of the firmware's serial protocol to configure and start a test"""

    def __init__(self, third_manifold=True, sensors="1 CH4 2 CO2 5 H2S 7 O2"):
        self.third_manifold = third_manifold
        self.sensors = sensors
        self.manifold = False
        self.ec_service = "0000"  # firmware default
        self.sd_ok = True
        self.received = []
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.port = os.ttyname(slave)
        threading.Thread(target=self._run, daemon=True).start()

    def send(self, line):
        os.write(self.master, (line + "\r\n").encode())

    def _run(self):
        buffer = b""
        while True:
            try:
                buffer += os.read(self.master, 1024)
            except OSError:
                return
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                self.received.append(line.decode())
                reply = self._reply(*line.decode().split())
                if reply:
                    self.send(reply)

    def _reply(self, command, *args):
        if command == "info":
            return "info false none 1 0 chimera-max AA:BB:CC:DD:EE:FF"
        if command == "sensorget":
            return f"sensortypes {self.sensors}"
        if command == "timingget":
            return "timing " + " ".join(["600000"] * 15 + ["30000"])
        if command.startswith("ec"):
            if not self.third_manifold:
                return None
            if command == "ecmanifoldget":
                return f"ecmanifold {'on' if self.manifold else 'off'}"
            if command == "ecserviceget":
                return f"ecservice {self.ec_service}"
            if command == "ecmanifoldset":
                self.manifold = args[0] == "on"
                return "done ecmanifoldset"
            if command == "ecserviceset":
                self.ec_service = args[0]
                return "done ecserviceset" if self.sd_ok else "faield ecserviceset writefailed"
        return f"done {command}"


@pytest.fixture
def connect():
    """Connect a fake Chimera and register it, as the real auto-connect would"""
    handlers = []
    app.config["CHIMERA_DEVICE_MODEL"] = "chimera-max"

    def _connect(**kwargs):
        fake = FakeChimera(**kwargs)
        handler = ChimeraHandler(fake.port)
        handler.start_ip_monitor = lambda: None  # its commands would mix with the test's
        assert handler.connect()
        handler.app = app
        with app.app_context():
            db.drop_all()
            db.create_all()
            device = Device(name="Chimera", device_type="chimera-max", connected=True,
                            mac_address=handler.mac_address, serial_port=fake.port)
            user = User(username="admin", email="a@example.com", password_hash="x", role="admin")
            test = Test(name="BMP", status="setup")
            db.session.add_all([device, user, test])
            db.session.commit()
            handler.id, handler.test_id = device.id, test.id
            token = create_access_token(identity=str(user.id))
        device_manager._active_handlers[handler.id] = handler
        handlers.append(handler)
        fake.received.clear()
        client = app.test_client()
        client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        return fake, handler, client

    yield _connect
    for handler in handlers:
        device_manager._active_handlers.pop(handler.id, None)
        handler.disconnect()


def save_config(client, handler, **overrides):
    body = {"device_id": handler.id, "recirculation_mode": "periodic",
            "recirculation_delay_seconds": 3600, "recirculation_duration_seconds": 600}
    return client.post(f"/api/v1/tests/{handler.test_id}/chimera-configuration", json={**body, **overrides})


def start(client, handler):
    return client.post(f"/api/v1/tests/{handler.test_id}/start", json={"device_ids": [handler.id]})


def saved_sequence(handler):
    with app.app_context():
        return ChimeraConfiguration.query.filter_by(test_id=handler.test_id).one().ec_service_sequence


def test_enabling_puts_connected_sensors_in_service_first(connect):
    fake, handler, client = connect()
    response = client.post(f"/api/v1/chimera/{handler.id}/ec_manifold", json={"enabled": True})
    assert response.json["success"], response.json
    assert (fake.manifold, fake.ec_service) == (True, "1010")
    assert fake.received.index("ecserviceset 1010") < fake.received.index("ecmanifoldset on")

    state = client.get(f"/api/v1/chimera/{handler.id}/ec_sensors").json
    assert state["manifold_enabled"] and state["service_sequence"] == "1010"
    assert state["sensors"] == [{"sensor_number": 5, "gas_name": "H2S"}, {"sensor_number": 7, "gas_name": "O2"}]


def test_enabling_keeps_existing_selection(connect):
    fake, handler, _ = connect()
    fake.ec_service = "0010"
    assert handler.set_ec_manifold(True)[0]
    assert fake.ec_service == "0010"


def test_manifold_never_on_without_a_sensor(connect):
    fake, handler, _ = connect(sensors="1 CH4")
    assert handler.set_ec_manifold(True) == (False, "No electrochemical sensors are connected")
    assert not fake.manifold

    fake.manifold, fake.ec_service = True, "1000"
    assert not handler.set_ec_service("0000")[0]
    assert fake.ec_service == "1000"


def test_rejected_while_logging_and_bad_input(connect):
    fake, handler, client = connect()
    for bad in ("101", "10a0", 1010):
        assert not handler.set_ec_service(bad)[0]
    assert client.post(f"/api/v1/chimera/{handler.id}/ec_manifold", json={"enabled": "off"}).status_code == 400
    handler.is_logging = True
    assert not handler.set_ec_service("1000")[0]
    assert not handler.set_ec_manifold(False)[0]
    assert not [c for c in fake.received if "set" in c]


def test_firmware_write_failure_is_reported(connect):
    fake, handler, _ = connect()
    fake.sd_ok = False
    assert handler.set_ec_service("1000") == (False, "SD card not working")


def test_older_firmware(connect):
    fake, handler, client = connect(third_manifold=False)
    assert client.get(f"/api/v1/chimera/{handler.id}/ec_sensors").json == {"success": True, "supported": False}
    assert save_config(client, handler).status_code == 201
    assert start(client, handler).status_code == 200
    assert saved_sequence(handler) is None


@pytest.mark.parametrize("manifold", [False, True])
def test_start_applies_selection_and_turns_manifold_on(connect, manifold):
    fake, handler, client = connect()
    fake.manifold = manifold
    assert save_config(client, handler, ec_service_sequence="0010").status_code == 201
    response = start(client, handler)
    assert response.status_code == 200, response.json
    assert (fake.manifold, fake.ec_service) == (True, "0010")
    config = client.get(f"/api/v1/tests/{handler.test_id}/chimera-configuration").json["chimera_config"]
    assert config["ec_service_sequence"] == "0010"


def test_start_with_none_selected_turns_manifold_off(connect):
    fake, handler, client = connect()
    fake.manifold, fake.ec_service = True, "1010"
    assert save_config(client, handler, ec_service_sequence="0000").status_code == 201
    assert start(client, handler).status_code == 200
    assert not fake.manifold
    assert saved_sequence(handler) == "0000"


@pytest.mark.parametrize("manifold, service, recorded, manifold_after", [
    (True, "1000", "1000", True),
    (True, "0000", "0000", False),  # would divide by zero in the firmware
    (False, "1000", "0000", False),
])
def test_start_records_device_state_when_none_sent(connect, manifold, service, recorded, manifold_after):
    fake, handler, client = connect()
    fake.manifold, fake.ec_service = manifold, service
    save_config(client, handler)
    assert start(client, handler).status_code == 200
    assert (saved_sequence(handler), fake.manifold) == (recorded, manifold_after)


def test_start_refuses_selection_on_older_firmware(connect):
    fake, handler, client = connect(third_manifold=False)
    save_config(client, handler, ec_service_sequence="1000")
    assert "does not support" in start(client, handler).json["error"]
    assert not [c for c in fake.received if c.startswith("startlogging")]


def test_config_validation(connect):
    _, handler, client = connect()
    for bad in ("10", "10a0", 1010):
        assert save_config(client, handler, ec_service_sequence=bad).status_code == 400
    assert save_config(client, handler, recirculation_mode="off", ec_service_sequence="1000").status_code == 201
    assert saved_sequence(handler) is None


def test_ec_valve_messages_do_not_change_channel(connect):
    fake, handler, _ = connect()
    fake.send("valve 8 opened manifold")
    fake.send("valve 2 opened electrochemical")
    handler.get_ec_manifold()  # round trip, so both lines have been handled
    assert (handler.current_status, handler.current_channel) == ("reading", 9)


@pytest.mark.parametrize("sequence, stored", [("1000", [1, 5]), ("0000", [1]), (None, [1, 5, 7])])
def test_unread_sensors_are_not_stored(connect, sequence, stored):
    _, handler, client = connect()
    save_config(client, handler, ec_service_sequence=sequence)
    values = "1 CH4 60 1 2 3 4 5 5 H2S 120 1 2 3 4 5 7 O2 0.00 0 0 0 0 0"
    handler._handle_recirculate(f"recirculate 2026.12.18.10.00.00 3600 4_r {values}")
    with app.app_context():
        rows = ChimeraRawData.query.order_by(ChimeraRawData.sensor_number).all()
        assert [r.sensor_number for r in rows] == stored
        assert json.loads(rows[0].peak_parts) == [1, 2, 3, 4, 5]
