"""ppm gases stay on the dashboard after a channel's next normal reading.

Run from backend/ with: python -m pytest tests/test_trace_gases.py
"""
import os
import tempfile

os.environ["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["DISABLE_AUTO_CONNECT"] = "1"
os.environ.setdefault("JWT_SECRET_KEY", "test-only-secret-key-0123456789abcdef")

from flask_jwt_extended import create_access_token

from app import app
from database.models import ChimeraRawData, Device, Test, User, db


def test_latest_and_previous_ppm_readings():
    with app.app_context():
        device = Device(name="Chimera", device_type="chimera-max", serial_port="x")
        old, new = Test(name="Old"), Test(name="New")
        user = User(username="u", email="u@example.com", password_hash="x", role="viewer")
        db.session.add_all([device, old, new, user])
        db.session.commit()

        def read(test, channel, timestamp, **gases):
            sensors = {"CH4": 1, "CO": 3, "H2S": 5, "NH3": 6}
            for gas, value in gases.items():
                db.session.add(ChimeraRawData(test_id=test.id, device_id=device.id, channel_number=channel,
                                              timestamp=timestamp, sensor_number=sensors[gas],
                                              gas_name=gas, peak_value=value))

        read(old, 4, 50, CH4=50, H2S=999)
        read(new, 4, 100, CH4=60, H2S=180)
        read(new, 4, 200, CH4=60, H2S=205, NH3=14)
        read(new, 4, 300, CH4=61, CO=0.12, H2S=240)
        read(new, 4, 400, CH4=62, CO=0.13)
        read(new, 5, 500, CH4=63)
        db.session.commit()
        token = create_access_token(identity=str(user.id))

    response = app.test_client().get("/api/v1/events/recent", headers={"Authorization": f"Bearer {token}"})
    events = {(e["channel"], e["timestamp"]): e["details"] for e in response.json}

    assert [g["gas"] for g in events[4, 400]["gases"]] == ["CH4", "CO"]
    assert events[4, 400]["trace_gases"] == [
        {"gas": "H2S", "sensor": 5, "peak": 240, "timestamp": 300, "previous": 205},
        {"gas": "NH3", "sensor": 6, "peak": 14, "timestamp": 200, "previous": None},
    ]
    assert events[4, 50]["trace_gases"][0]["peak"] == 999
    assert events[5, 500]["trace_gases"] == []
