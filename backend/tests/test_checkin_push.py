# Check-in buttons (2026-12-03): app versions that draw check-ins themselves get a data-only push, so Android
# shows the buttons; older ones keep the plain push. Plus the startup step that adds the new column in prod.

from sqlalchemy import create_engine, inspect, text

import db as db_module
import models
import pytest

from notifications.service import push_payload


@pytest.fixture(autouse=True)
def buttons_on(monkeypatch):
    monkeypatch.setenv("CHECKIN_BUTTONS", "all")

INVITE = {"X-Invite-Code": "test-invite"}
TOKEN = "ExponentPushToken[dddddddddddddddddddddd]"
DATA = {"stage": "task_state", "task_id": 7}


def register(api):
    body = api.post("/auth/anonymous", headers=INVITE).json()
    return body["user_id"], {"Authorization": f"Bearer {body['token']}"}


def device(draws_buttons):
    return models.DeviceToken(user_id="u", expo_push_token=TOKEN, draws_buttons=draws_buttons)


def test_a_phone_that_draws_buttons_gets_a_data_only_push():
    p = push_payload(device(True), "Hey Nith! 🌟", "How's 'Lab report' going?", DATA, "task_state")
    assert "title" not in p and "body" not in p and "categoryId" not in p and "channelId" not in p
    assert p["priority"] == "high"
    assert p["data"] == {**DATA, "buddy_title": "Hey Nith! 🌟", "buddy_body": "How's 'Lab report' going?",
                         "buddy_category": "task_state"}
    # a title or message inside data would make Expo draw its own notification, without the buttons
    assert "title" not in p["data"] and "message" not in p["data"]


def test_an_older_app_keeps_the_plain_push():
    p = push_payload(device(False), "Hey!", "How's it going?", DATA, "task_state")
    assert (p["title"], p["body"], p["categoryId"], p["channelId"]) == ("Hey!", "How's it going?", "task_state",
                                                                        "buddy-checkin")
    assert p["data"] == DATA


def test_registration_records_whether_the_app_draws_buttons(api, db):
    user_id, h = register(api)
    api.post("/devices/register", json={"expo_push_token": TOKEN, "platform": "android"}, headers=h)
    row = lambda: db.query(models.DeviceToken).filter_by(expo_push_token=TOKEN).one()  # noqa: E731
    assert row().draws_buttons is False  # an old app doesn't say, so it gets the plain push
    api.post("/devices/register", json={"expo_push_token": TOKEN, "platform": "android", "draws_buttons": True},
             headers=h)
    db.expire_all()
    assert row().draws_buttons is True and row().user_id == user_id


def test_startup_adds_the_new_column_to_an_existing_table_once(tmp_path):
    old = create_engine(f"sqlite:///{tmp_path}/old.db")
    with old.begin() as conn:  # device_tokens as it was in prod before 2026-12-03
        conn.execute(text("CREATE TABLE device_tokens (id INTEGER PRIMARY KEY, user_id VARCHAR(36), "
                          "expo_push_token VARCHAR UNIQUE, platform VARCHAR, updated_at DATETIME)"))
        conn.execute(text("INSERT INTO device_tokens (user_id, expo_push_token) VALUES ('u', 'tok')"))
    assert db_module.add_missing_columns(old) == ["device_tokens.draws_buttons"]
    assert "draws_buttons" in {c["name"] for c in inspect(old).get_columns("device_tokens")}
    with old.connect() as conn:  # existing phones start on the plain push
        assert conn.execute(text("SELECT draws_buttons FROM device_tokens")).scalar() in (0, False)
    assert db_module.add_missing_columns(old) == []  # every later cold start: nothing to do


def test_startup_skips_tables_that_dont_exist_yet(tmp_path):
    assert db_module.add_missing_columns(create_engine(f"sqlite:///{tmp_path}/empty.db")) == []


# ── rollout switch and the developer's test check-in ─────────────────────────────

@pytest.mark.parametrize("switch,on", [("", False), ("all", True), ("u", True), ("someone, u ", True), ("x,y", False)])
def test_the_rollout_switch_decides_who_gets_the_data_only_push(monkeypatch, switch, on):
    monkeypatch.setenv("CHECKIN_BUTTONS", switch)
    p = push_payload(device(True), "Hey!", "How's it going?", DATA, "task_state")
    assert ("title" not in p) is on


def test_the_test_check_in_goes_out_with_buttons_even_while_the_switch_is_off(monkeypatch):
    monkeypatch.delenv("CHECKIN_BUTTONS")
    assert "title" not in push_payload(device(True), "Hey!", "Hi", DATA, "task_state", force_buttons=True)
    assert "title" in push_payload(device(False), "Hey!", "Hi", DATA, "task_state", force_buttons=True)


def test_checkin_test_needs_the_cron_secret_and_sends_without_counting(api, db, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "test-cron-secret")
    user_id, h = register(api)
    api.post("/devices/register", json={"expo_push_token": TOKEN, "draws_buttons": True}, headers=h)
    task_id = api.post("/tasks", json={"title": "lab report"}, headers=h).json()["id"]
    sent = []

    async def fake_send(db_, uid, tid, now=None, force_buttons=False):
        sent.append((uid, tid, force_buttons))
        return {"status": "ok"}

    monkeypatch.setattr("cron.send_daily_checkin", fake_send)
    assert api.post("/cron/checkin-test", json={"user_id": user_id}).status_code == 401
    r = api.post("/cron/checkin-test", json={"user_id": user_id}, headers={"X-Cron-Secret": "test-cron-secret"})
    assert r.status_code == 200 and r.json()["task_id"] == task_id
    assert sent == [(user_id, task_id, True)]
    assert db.query(models.Event).filter_by(type="checkin_sent").count() == 0  # doesn't touch the daily limit
    nobody = api.post("/cron/checkin-test", json={"user_id": "nobody"}, headers={"X-Cron-Secret": "test-cron-secret"})
    assert nobody.status_code == 404


def test_button_devices_lists_only_user_ids_and_times_behind_the_cron_secret(api, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "test-cron-secret")
    old_id, oh = register(api)
    api.post("/devices/register", json={"expo_push_token": "ExponentPushToken[ffffffffffffffffffffff]"}, headers=oh)
    user_id, h = register(api)
    api.post("/devices/register", json={"expo_push_token": TOKEN, "draws_buttons": True}, headers=h)
    assert api.get("/cron/button-devices").status_code == 401
    rows = api.get("/cron/button-devices", headers={"X-Cron-Secret": "test-cron-secret"}).json()
    assert [r["user_id"] for r in rows] == [user_id]  # the old app's phone isn't listed
    assert set(rows[0]) == {"user_id", "registered_at"}  # no push token
