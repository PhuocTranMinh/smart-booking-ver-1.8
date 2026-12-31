from __future__ import annotations

import base64
import copy
import contextvars
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Union

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None

try:
    from google.cloud import firestore
    from google.oauth2 import service_account
    from google.api_core.exceptions import ResourceExhausted
except ImportError:
    firestore = None
    service_account = None
    ResourceExhausted = None

BASE = Path(__file__).parent
DB_PATH = Path(os.getenv("ROOM_DB", str(BASE / "rooms.db")))
SECRET = os.getenv("QR_SECRET", "demo-only-change-this-secret").encode()
LOCK = threading.RLock()
CHAT: dict[str, dict[str, Any]] = {}
AI_CHAT: dict[str, list[dict[str, str]]] = {}
CHAT_REQUEST_MESSAGE = contextvars.ContextVar("chat_request_message", default=None)
CHAT_REPLY_LANGUAGE = contextvars.ContextVar("chat_reply_language", default="vi")
SESSIONS: dict[str, dict[str, str]] = {}
MQTT_CLIENT = None
MQTT_CONNECTED = False
FIRESTORE = None
FIRESTORE_BOOTSTRAP_PENDING = False
FS_ROOM_CACHE: Optional[list[dict[str, Any]]] = None
FS_ROOM_CACHE_AT = 0.0
FS_ROOM_CACHE_RETRY_AT = 0.0
FS_ROOM_CACHE_LOCK = threading.RLock()
FS_ROOM_CACHE_TTL = 30.0
AMENITY_CACHE: Optional[list[dict[str, Any]]] = None
AMENITY_CACHE_AT = 0.0
AMENITY_CACHE_RETRY_AT = 0.0
AMENITY_CACHE_LOCK = threading.RLock()
FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "smart-booking-82438")
ROOM_AMENITIES = {
    "lamp": ("Đèn", "Điều khiển đèn trong phòng."),
    "fan": ("Quạt", "Điều khiển quạt trong phòng."),
    "speaker": ("Loa", "Phát âm thanh trong phòng."),
}
DEFAULT_AMENITY_RATES = {"lamp": 2000, "fan": 3000, "speaker": 5000}
VN_TZ = timezone(timedelta(hours=7))
DEFAULT_BOOKING_POLICY = {"start_step_minutes": 30, "allowed_durations_minutes": [1, 2, *range(60, 721, 60)]}
BOOKING_POLICY_CACHE: Optional[dict[str, Any]] = None
BOOKING_POLICY_CACHE_AT = 0.0
BOOKING_POLICY_CACHE_LOCK = threading.RLock()
LIFECYCLE_STOP = threading.Event()
LIFECYCLE_THREAD = None
IOT_HEARTBEAT_LOCK = threading.Lock()
IOT_HEARTBEAT_AT: dict[int, float] = {}
app = FastAPI(title="Smart Study Room API", version="0.2.0")
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")


async def firestore_quota_error_handler(request, exc):
    return JSONResponse(status_code=503, content={"detail": "Firestore đang hết quota đọc/ghi. Dữ liệu tạm thời chưa khả dụng; hãy thử lại sau khi quota được cấp lại."})


if ResourceExhausted is not None:
    app.add_exception_handler(ResourceExhausted, firestore_quota_error_handler)


def now() -> datetime:
    return datetime.now(timezone.utc)


def stamp(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="minutes")


def iot_heartbeat_due(room_id: int, interval_seconds: int = 30) -> bool:
    current = time.monotonic()
    with IOT_HEARTBEAT_LOCK:
        previous = IOT_HEARTBEAT_AT.get(room_id, 0.0)
        if current - previous < interval_seconds:
            return False
        IOT_HEARTBEAT_AT[room_id] = current
        return True


@contextmanager
def db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def get_booking_policy() -> dict[str, Any]:
    global BOOKING_POLICY_CACHE, BOOKING_POLICY_CACHE_AT
    current = time.monotonic()
    with BOOKING_POLICY_CACHE_LOCK:
        if BOOKING_POLICY_CACHE is not None and current - BOOKING_POLICY_CACHE_AT < 30:
            return dict(BOOKING_POLICY_CACHE)
        policy = dict(DEFAULT_BOOKING_POLICY)
        try:
            if FIRESTORE is not None:
                snapshot = FIRESTORE.collection("app_meta").document("booking_policy").get()
                raw = snapshot.to_dict() or {}
            else:
                with db() as connection:
                    row = connection.execute("SELECT value FROM app_meta WHERE key='booking_policy'").fetchone()
                raw = json.loads(row["value"]) if row else {}
            if raw.get("start_step_minutes") in (1, 30):
                policy["start_step_minutes"] = raw["start_step_minutes"]
            durations = raw.get("allowed_durations_minutes")
            if isinstance(durations, list):
                policy["allowed_durations_minutes"] = sorted({int(value) for value in durations})
        except Exception as exc:
            if type(exc).__name__ != "ResourceExhausted":
                raise
            if BOOKING_POLICY_CACHE is not None:
                return dict(BOOKING_POLICY_CACHE)
        durations = policy["allowed_durations_minutes"]
        if not durations or any(value not in {1, 2, *range(60, 721, 60)} for value in durations):
            policy = dict(DEFAULT_BOOKING_POLICY)
        BOOKING_POLICY_CACHE = dict(policy)
        BOOKING_POLICY_CACHE_AT = current
        return dict(policy)


def save_booking_policy(durations: list[int], step: int) -> dict[str, Any]:
    global BOOKING_POLICY_CACHE, BOOKING_POLICY_CACHE_AT
    policy = {"start_step_minutes": step, "allowed_durations_minutes": durations, "updated_at": stamp(now())}
    if FIRESTORE is not None:
        FIRESTORE.collection("app_meta").document("booking_policy").set(policy)
        fs_add_audit("admin", "BOOKING_POLICY_UPDATED", json.dumps(policy, ensure_ascii=False))
    else:
        with db() as connection:
            connection.execute(
                "INSERT INTO app_meta(key,value) VALUES('booking_policy',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(policy),),
            )
            audit(connection, "admin", "BOOKING_POLICY_UPDATED", json.dumps(policy, ensure_ascii=False))
    result = {"start_step_minutes": step, "allowed_durations_minutes": durations}
    with BOOKING_POLICY_CACHE_LOCK:
        BOOKING_POLICY_CACHE = dict(result)
        BOOKING_POLICY_CACHE_AT = time.monotonic()
    return result


def is_booking_start_slot(start: datetime, step: int) -> bool:
    return start.minute % step == 0 and start.second == 0 and start.microsecond == 0


def validate_booking_duration(start: datetime, end: datetime) -> None:
    policy = get_booking_policy()
    if not is_booking_start_slot(start, policy["start_step_minutes"]):
        raise HTTPException(400, "Chọn giờ bắt đầu ở phút 00 hoặc 30, ví dụ 10:00 hoặc 10:30.")
    duration = (end - start).total_seconds() / 60
    if not duration.is_integer() or int(duration) not in policy["allowed_durations_minutes"]:
        raise HTTPException(
            400,
            "Thời lượng thuê không nằm trong các lựa chọn hiện tại",
        )


def booking_duration_labels(policy: dict[str, Any], english: bool = False) -> str:
    labels = []
    for minutes in policy["allowed_durations_minutes"]:
        if minutes < 60:
            labels.append(f"{minutes} minute test" if english else f"{minutes} phút test")
        else:
            hours = minutes // 60
            labels.append(f"{hours} hour" + ("s" if hours != 1 else "") if english else f"{hours} tiếng")
    return ", ".join(labels)


def init_db() -> None:
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS rooms (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, capacity INTEGER NOT NULL,
          amenities TEXT NOT NULL, hourly_rate INTEGER NOT NULL,
          online INTEGER NOT NULL DEFAULT 1, occupied INTEGER NOT NULL DEFAULT 0,
          light_on INTEGER NOT NULL DEFAULT 0, fan_on INTEGER NOT NULL DEFAULT 0,
          speaker_on INTEGER NOT NULL DEFAULT 0, last_seen TEXT
        );
        CREATE TABLE IF NOT EXISTS bookings (
          id TEXT PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(id),
          user_id TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
          people INTEGER NOT NULL, cost INTEGER NOT NULL, status TEXT NOT NULL,
          qr_exp TEXT NOT NULL, idempotency_key TEXT UNIQUE, created TEXT NOT NULL,
          amenities TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, booking_id TEXT, event TEXT NOT NULL,
          at TEXT NOT NULL, detail TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL,
          action TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS devices (
          id TEXT PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(id),
          device TEXT NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
          UNIQUE(room_id,device)
        );
        CREATE TABLE IF NOT EXISTS amenities (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
          description TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
          hourly_rate INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS room_amenities (
          room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
          amenity_id INTEGER NOT NULL REFERENCES amenities(id) ON DELETE CASCADE,
          PRIMARY KEY(room_id, amenity_id)
        );
        CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users (
          username TEXT PRIMARY KEY, user_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
          password_salt TEXT NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL
        );
        """)
        columns = {row[1] for row in c.execute("PRAGMA table_info(rooms)").fetchall()}
        if "speaker_on" not in columns:
            c.execute("ALTER TABLE rooms ADD COLUMN speaker_on INTEGER NOT NULL DEFAULT 0")
        if "last_seen" not in columns:
            c.execute("ALTER TABLE rooms ADD COLUMN last_seen TEXT")
        booking_columns = {row[1] for row in c.execute("PRAGMA table_info(bookings)").fetchall()}
        if "requires_rescan" not in booking_columns:
            c.execute("ALTER TABLE bookings ADD COLUMN requires_rescan INTEGER NOT NULL DEFAULT 0")
        if "amenities" not in booking_columns:
            c.execute("ALTER TABLE bookings ADD COLUMN amenities TEXT NOT NULL DEFAULT '[]'")
        if "room_cost" not in booking_columns:
            c.execute("ALTER TABLE bookings ADD COLUMN room_cost INTEGER NOT NULL DEFAULT 0")
        if "amenity_cost" not in booking_columns:
            c.execute("ALTER TABLE bookings ADD COLUMN amenity_cost INTEGER NOT NULL DEFAULT 0")
        if "amenity_charges" not in booking_columns:
            c.execute("ALTER TABLE bookings ADD COLUMN amenity_charges TEXT NOT NULL DEFAULT '[]'")
        amenity_columns = {row[1] for row in c.execute("PRAGMA table_info(amenities)").fetchall()}
        if "hourly_rate" not in amenity_columns:
            c.execute("ALTER TABLE amenities ADD COLUMN hourly_rate INTEGER NOT NULL DEFAULT 0")
        if c.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 0:
            c.executemany("INSERT INTO rooms(id,name,capacity,amenities,hourly_rate) VALUES(?,?,?,?,?)", [
                (1, "Phòng học A101", 8, '[]', 40000),
                (2, "Phòng thảo luận B204", 6, '[]', 35000),
                (3, "Phòng lab C301", 20, '[]', 80000),
                (4, "Phòng nhóm D102", 4, '[]', 25000),
            ])
        if not c.execute("SELECT 1 FROM app_meta WHERE key='amenity_catalog_v2'").fetchone():
            c.execute("DELETE FROM room_amenities")
            c.execute("DELETE FROM amenities")
            amenity_ids = {}
            for key, (label, description) in ROOM_AMENITIES.items():
                cur = c.execute("INSERT INTO amenities(name,description,enabled,hourly_rate) VALUES(?,?,1,?)", (label, description, DEFAULT_AMENITY_RATES[key]))
                amenity_ids[key] = cur.lastrowid
            for room in c.execute("SELECT id FROM rooms").fetchall():
                for amenity_id in amenity_ids.values():
                    c.execute("INSERT INTO room_amenities(room_id,amenity_id) VALUES(?,?)", (room["id"], amenity_id))
                c.execute("UPDATE rooms SET amenities='[]' WHERE id=?", (room["id"],))
            c.execute("INSERT INTO app_meta(key,value) VALUES('amenity_catalog_v2','done')")
        if not c.execute("SELECT 1 FROM app_meta WHERE key='amenity_prices_v1'").fetchone():
            for amenity_id, (label, _) in ROOM_AMENITIES.items():
                c.execute("UPDATE amenities SET hourly_rate=? WHERE name=?", (DEFAULT_AMENITY_RATES[amenity_id], label))
            c.execute("INSERT INTO app_meta(key,value) VALUES('amenity_prices_v1','done')")
        if not c.execute("SELECT 1 FROM app_meta WHERE key='all_rooms_have_all_amenities_v1'").fetchone():
            c.execute("""INSERT OR IGNORE INTO room_amenities(room_id,amenity_id)
              SELECT rooms.id,amenities.id FROM rooms CROSS JOIN amenities""")
            c.execute("INSERT INTO app_meta(key,value) VALUES('all_rooms_have_all_amenities_v1','done')")
        device_names = {"lamp": "Đèn", "fan": "Quạt", "speaker": "Loa"}
        for room in c.execute("SELECT id FROM rooms").fetchall():
            for device, label in device_names.items():
                c.execute("INSERT OR IGNORE INTO devices(id,room_id,device,name,enabled) VALUES(?,?,?,?,1)", ("%s_%s" % (room["id"], device), room["id"], device, label))


def init_firestore() -> None:
    global FIRESTORE, FIRESTORE_BOOTSTRAP_PENDING
    credentials_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    local_key = None
    if not credentials_json and not credentials_path:
        if os.getenv("RENDER"):
            raise RuntimeError("Render cần FIREBASE_SERVICE_ACCOUNT_JSON hoặc GOOGLE_APPLICATION_CREDENTIALS để lưu booking và tài khoản vào Firestore.")
        if not os.getenv("ROOM_DB"):
            candidates = [BASE / "firebase-service-account.json", *sorted(BASE.glob(f"{FIREBASE_PROJECT_ID}-firebase-adminsdk-*.json"))]
            local_key = next((path for path in candidates if path.is_file()), None)
        if local_key is None:
            print(f"Database: SQLite ({DB_PATH})", flush=True)
            return
    if firestore is None:
        raise RuntimeError("Thiếu google-cloud-firestore; hãy cài requirements.txt")
    if credentials_json:
        info = json.loads(credentials_json)
        credentials = service_account.Credentials.from_service_account_info(info)
        project_id = os.getenv("FIREBASE_PROJECT_ID", info.get("project_id", FIREBASE_PROJECT_ID))
        FIRESTORE = firestore.Client(project=project_id, credentials=credentials)
    elif local_key:
        credentials = service_account.Credentials.from_service_account_file(str(local_key))
        if credentials.project_id != FIREBASE_PROJECT_ID:
            raise RuntimeError("Project của service account local khác FIREBASE_PROJECT_ID")
        FIRESTORE = firestore.Client(project=FIREBASE_PROJECT_ID, credentials=credentials)
    else:
        FIRESTORE = firestore.Client(project=FIREBASE_PROJECT_ID)
    print(f"Database: Firestore ({FIRESTORE.project})", flush=True)
    # Bootstrap/migrations are one-time work. Previously every Render restart
    # re-read many room, user, device, and booking documents, consuming quota.
    marker = FIRESTORE.collection("app_meta").document("render_bootstrap_v1")
    try:
        if marker.get().exists:
            compact_marker = FIRESTORE.collection("app_meta").document("compact_schema_v1")
            if not compact_marker.get().exists:
                migrate_firestore_amenities()
                assign_all_amenities_to_rooms_once()
                seed_firestore_users_and_devices()
                FIRESTORE.collection("app_meta").document("normalized_devices_v1").set({"version": 1, "prepared_at": stamp(now())})
                compact_marker.set({"version": 1, "prepared_at": stamp(now())})
            room_amenity_marker = FIRESTORE.collection("app_meta").document("all_rooms_have_all_amenities_v4")
            if not room_amenity_marker.get().exists:
                assign_all_amenities_to_rooms_once()
            device_marker = FIRESTORE.collection("app_meta").document("normalized_devices_v1")
            if not device_marker.get().exists:
                seed_firestore_users_and_devices()
            migrate_firestore_amenity_prices()
            FIRESTORE_BOOTSTRAP_PENDING = False
            return
        seed_firestore_rooms()
        migrate_firestore_amenities()
        migrate_firestore_amenity_prices()
        assign_all_amenities_to_rooms_once()
        seed_firestore_users_and_devices()
        FIRESTORE.collection("app_meta").document("normalized_devices_v1").set({"version": 1, "prepared_at": stamp(now())})
        sync_firestore_room_summaries()
        marker.set({"version": 1, "completed_at": stamp(now())})
        FIRESTORE.collection("app_meta").document("compact_schema_v1").set({"version": 1, "prepared_at": stamp(now())})
        FIRESTORE_BOOTSTRAP_PENDING = False
    except Exception as exc:
        if type(exc).__name__ != "ResourceExhausted":
            raise
        # Keep the web process alive while Firestore is out of quota. The
        # database endpoints will report service unavailable until quota returns.
        FIRESTORE_BOOTSTRAP_PENDING = True
        print("Firestore bootstrap deferred: quota exceeded (429); web server will start", flush=True)


def seed_firestore_rooms() -> None:
    collection = FIRESTORE.collection("rooms")
    defaults = [
        (1, "Phòng học A101", 8, [], 40000),
        (2, "Phòng thảo luận B204", 6, [], 35000),
        (3, "Phòng lab C301", 20, [], 80000),
        (4, "Phòng nhóm D102", 4, [], 25000),
    ]
    migrated_rooms = []
    migrated_bookings = []
    migrated_audit = []
    migrated_events = []
    migrated_users = []
    if DB_PATH.exists():
        try:
            with db() as c:
                migrated_rooms = [dict(row) for row in c.execute("SELECT * FROM rooms").fetchall()]
                migrated_bookings = [dict(row) for row in c.execute("SELECT * FROM bookings").fetchall()]
                migrated_audit = [dict(row) for row in c.execute("SELECT * FROM audit").fetchall()]
                migrated_events = [dict(row) for row in c.execute("SELECT * FROM events").fetchall()]
                migrated_users = [dict(row) for row in c.execute("SELECT * FROM users").fetchall()]
        except sqlite3.Error:
            migrated_rooms = []
    # Seed missing rooms without replacing live Firestore configuration.
    room_batch = FIRESTORE.batch()
    room_writes = 0
    for raw in migrated_rooms:
        ref = collection.document(str(raw["id"]))
        if ref.get().exists:
            continue
        room = dict(raw)
        room["amenity_ids"] = sqlite_room(raw).get("amenity_ids", [])
        room.pop("amenities", None)
        room.setdefault("speaker_on", 0)
        for key in ("online", "occupied", "light_on", "fan_on", "speaker_on"):
            room[key] = bool(room.get(key, key == "online"))
        room_batch.set(ref, room)
        room_writes += 1
    if not migrated_rooms and not any(collection.limit(1).stream()):
        for room_id, name, capacity, amenities, rate in defaults:
            room_batch.set(collection.document(str(room_id)), {
                "id": room_id, "name": name, "capacity": capacity, "amenity_ids": [],
                "hourly_rate": rate, "online": True, "occupied": False,
                "light_on": False, "fan_on": False, "speaker_on": False,
            })
            room_writes += 1
    if room_writes:
        room_batch.commit()

    # Import the local demo database once, even when Firestore already contains
    # rooms. Stable document IDs make retries safe; existing cloud documents win.
    migration_marker = FIRESTORE.collection("app_meta").document("sqlite_initial_upload_v1")
    if migration_marker.get().exists:
        return
    imports = (("bookings", migrated_bookings), ("audit", migrated_audit), ("users", migrated_users))
    for collection_name, rows in imports:
        collection_ref = FIRESTORE.collection(collection_name)
        chunk_size = 200 if collection_name == "bookings" else 400
        for offset in range(0, len(rows), chunk_size):
            migration_batch = FIRESTORE.batch()
            writes = 0
            for raw in rows[offset:offset + chunk_size]:
                document_id = str(raw.get("id") or (raw.get("username", "").strip() if collection_name == "users" else "") or uuid.uuid4().hex)
                ref = collection_ref.document(document_id)
                if ref.get().exists:
                    continue
                item = dict(raw)
                item.pop("id", None)
                if collection_name == "bookings":
                    item.pop("idempotency_key", None)
                    if item.get("created"):
                        item["created_vn"] = parse_dt(str(item["created"])).astimezone(VN_TZ).isoformat(timespec="microseconds")
                migration_batch.set(ref, item)
                writes += 1
            if writes:
                migration_batch.commit()
    for raw in migrated_bookings:
        key = str(raw.get("idempotency_key") or "")
        booking_id = str(raw.get("id") or "")
        if key and booking_id:
            key_hash = hashlib.sha256(key.encode()).hexdigest()
            ref = FIRESTORE.collection("idempotency").document(key_hash)
            if not ref.get().exists:
                ref.set({"idempotency_key_hash": key_hash, "booking_id": booking_id, "created_at": raw.get("created", "")})
    for event in migrated_events:
        booking_id = str(event.get("booking_id") or "")
        if not booking_id:
            continue
        event_data = {
            "booking_id": booking_id, "event": event.get("event", ""),
            "at": event.get("at", ""), "detail": event.get("detail", ""),
        }
        event_id = hashlib.sha256(json.dumps(event_data, sort_keys=True).encode()).hexdigest()[:40]
        event_ref = FIRESTORE.collection("booking_events").document(event_id)
        if not event_ref.get().exists:
            event_ref.set(event_data)
    migration_marker.set({"version": 1, "uploaded_at": stamp(now()), "source": "sqlite"})


def seed_firestore_users_and_devices() -> None:
    # Preserve legacy per-room settings while exposing each controller as a
    # normalized device document for the IoT schema and admin tools.
    device_labels = {"lamp": "Đèn", "fan": "Quạt", "speaker": "Loa"}
    for room_doc in FIRESTORE.collection("rooms").stream():
        room = room_doc.to_dict() or {}
        config = room.get("device_config", {})
        changed = False
        for device, label in device_labels.items():
            if device not in config:
                old_ref = FIRESTORE.collection("devices").document("%s_%s" % (room_doc.id, device))
                old_snapshot = old_ref.get()
                old = old_snapshot.to_dict() or {} if old_snapshot.exists else {}
                config[device] = {"name": old.get("name", label), "enabled": bool(old.get("enabled", True))}
                changed = True
            FIRESTORE.collection("devices").document(f"{room_doc.id}_{device}").set({
                "room_id": int(room_doc.id), "device": device, **config[device],
                "state": "ON" if room.get(DEVICE_COLUMNS[device], False) else "OFF",
                "updated_at": room.get("last_seen") or stamp(now()),
            }, merge=True)
        if changed:
            room_doc.reference.set({"device_config": config}, merge=True)


def fs_room(room_id: int) -> Optional[dict[str, Any]]:
    snapshot = FIRESTORE.collection("rooms").document(str(room_id)).get()
    if not snapshot.exists:
        return None
    room = snapshot.to_dict()
    room.setdefault("id", room_id)
    room["amenity_ids"] = [str(value) for value in room.get("amenity_ids", [])]
    catalog = {str(item["id"]): item for item in get_amenities(include_disabled=True)}
    room["amenities"] = [catalog[key]["name"] for key in room["amenity_ids"] if key in catalog and catalog[key].get("enabled", True)]
    for key in ("online", "occupied", "light_on", "fan_on", "speaker_on"):
        room.setdefault(key, False if key != "online" else True)
    return room


def invalidate_fs_room_cache() -> None:
    global FS_ROOM_CACHE, FS_ROOM_CACHE_AT, FS_ROOM_CACHE_RETRY_AT
    with FS_ROOM_CACHE_LOCK:
        FS_ROOM_CACHE = None
        FS_ROOM_CACHE_AT = 0.0
        FS_ROOM_CACHE_RETRY_AT = 0.0


def sqlite_rooms_snapshot() -> list[dict[str, Any]]:
    with db() as connection:
        rows = [dict(row) for row in connection.execute("SELECT * FROM rooms ORDER BY id").fetchall()]
    return [sqlite_room(row) for row in rows]


def fs_rooms() -> list[dict[str, Any]]:
    global FS_ROOM_CACHE, FS_ROOM_CACHE_AT, FS_ROOM_CACHE_RETRY_AT
    current = time.monotonic()
    with FS_ROOM_CACHE_LOCK:
        if FS_ROOM_CACHE is not None and (current - FS_ROOM_CACHE_AT < FS_ROOM_CACHE_TTL or current < FS_ROOM_CACHE_RETRY_AT):
            return copy.deepcopy(FS_ROOM_CACHE)
        try:
            room_docs = list(FIRESTORE.collection("rooms").stream())
            rooms = []
            for doc in room_docs:
                room = doc.to_dict() or {}
                room_id = int(doc.id)
                room.setdefault("id", room_id)
                room["online"] = bool(room.get("online", True))
                room["occupied"] = bool(room.get("occupied", False))
                for column in DEVICE_COLUMNS.values():
                    room[column] = bool(room.get(column, False))
                room["amenity_ids"] = [str(value) for value in room.get("amenity_ids", [])]
                catalog = {str(item["id"]): item for item in get_amenities(include_disabled=True)}
                room["amenities"] = [catalog[key]["name"] for key in room["amenity_ids"] if key in catalog and catalog[key].get("enabled", True)]
                rooms.append(room)
            rooms.sort(key=lambda room: room["id"])
            FS_ROOM_CACHE = rooms
            FS_ROOM_CACHE_AT = current
            FS_ROOM_CACHE_RETRY_AT = 0.0
            return copy.deepcopy(rooms)
        except Exception as exc:
            if type(exc).__name__ != "ResourceExhausted":
                raise
            # Keep room discovery usable from the bundled SQLite snapshot while
            # Firestore is throttling. Booking writes still require Firestore.
            if FS_ROOM_CACHE is None:
                FS_ROOM_CACHE = sqlite_rooms_snapshot()
            FS_ROOM_CACHE_AT = current
            FS_ROOM_CACHE_RETRY_AT = current + 300
            print("Firestore rooms read throttled; serving local room snapshot", flush=True)
            return copy.deepcopy(FS_ROOM_CACHE)


def room_status_document(room_id: int, room: dict[str, Any]) -> dict[str, Any]:
    online = bool(room.get("online", True))
    occupied = bool(room.get("occupied", False))
    devices = {device: bool(room.get(column, False)) for device, column in DEVICE_COLUMNS.items()}
    return {
        "room_id": room_id,
        "state": "OFFLINE" if not online else ("OCCUPIED" if occupied else "AVAILABLE"),
        "online": online,
        "occupied": occupied,
        "devices": devices,
        "last_seen": room.get("last_seen"),
        "updated_at": room.get("last_seen") or stamp(now()),
    }


def sync_firestore_room_summaries() -> None:
    """Retained as a bootstrap hook; room documents are the canonical source."""


def amenity_key(name: str) -> str:
    import unicodedata
    value = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", value).strip("-") or hashlib.sha1(name.encode()).hexdigest()[:12]


def migrate_firestore_amenities() -> None:
    """Store each amenity as its own Firestore document; keep old catalog for fallback."""
    marker = FIRESTORE.collection("app_meta").document("amenity_catalog_v5")
    if marker.get().exists:
        return
    existing = {doc.id: (doc.to_dict() or {}) for doc in FIRESTORE.collection("amenities").stream()}
    stored_catalog = FIRESTORE.collection("app_meta").document("amenities").get()
    stored_items = (stored_catalog.to_dict() or {}).get("items", {}) if stored_catalog.exists else {}
    catalog_items = {}
    for key, (name, description) in ROOM_AMENITIES.items():
        previous = existing.get(key) or stored_items.get(key, {})
        catalog_items[key] = {
            "name": name,
            "description": description,
            "enabled": bool(previous.get("enabled", True)),
            "hourly_rate": int(previous.get("hourly_rate", DEFAULT_AMENITY_RATES[key])),
        }
    batch = FIRESTORE.batch()
    for key, item in catalog_items.items():
        batch.set(FIRESTORE.collection("amenities").document(key), item, merge=True)
    batch.commit()
    # The normalized amenity documents are now the source of truth.
    for key in ROOM_AMENITIES:
        saved = FIRESTORE.collection("amenities").document(key).get()
        if not saved.exists or not (saved.to_dict() or {}).get("name"):
            raise RuntimeError(f"Firestore amenity migration verification failed for amenities/{key}")
    FIRESTORE.collection("app_meta").document("amenities").delete()
    marker.set({"version": 5, "migrated_at": stamp(now()), "schema": "normalized_amenities"})


def migrate_firestore_amenity_prices() -> None:
    """Fill missing amenity rates in normalized docs without overwriting admin prices."""
    marker = FIRESTORE.collection("app_meta").document("amenity_prices_v1")
    if marker.get().exists:
        return
    collection = FIRESTORE.collection("amenities")
    items = {doc.id: (doc.to_dict() or {}) for doc in collection.stream()}
    for key in ROOM_AMENITIES:
        item = items.get(key) or {
            "name": ROOM_AMENITIES[key][0],
            "description": ROOM_AMENITIES[key][1],
            "enabled": True,
        }
        item.setdefault("hourly_rate", DEFAULT_AMENITY_RATES[key])
        collection.document(key).set(item, merge=True)
    marker.set({"version": 1, "migrated_at": stamp(now())})
    invalidate_amenity_cache()


def assign_all_amenities_to_rooms_once() -> None:
    """Normalize room-to-amenity links while keeping the room summary for fast UI reads."""
    marker = FIRESTORE.collection("app_meta").document("all_rooms_have_all_amenities_v4")
    if marker.get().exists:
        return
    batch = FIRESTORE.batch()
    writes = 0
    for room in FIRESTORE.collection("rooms").stream():
        payload = room.to_dict() or {}
        ids = [str(value) for value in payload.get("amenity_ids", [])]
        if not ids:
            legacy_links = FIRESTORE.collection("room_amenities").where("room_id", "==", int(room.id)).stream()
            ids = [str((link.to_dict() or {}).get("amenity_id")) for link in legacy_links]
        if not ids:
            # Legacy app policy made all three devices selectable in every room.
            ids = list(ROOM_AMENITIES)
        legacy_status = FIRESTORE.collection("room_status").document(room.id).get()
        status = legacy_status.to_dict() or {} if legacy_status.exists else {}
        room_updates = {
            "amenity_ids": sorted(set(ids)),
            "amenities": firestore.DELETE_FIELD,
            "online": bool(status.get("online", payload.get("online", True))),
            "occupied": bool(status.get("occupied", payload.get("occupied", False))),
            "last_seen": status.get("last_seen", payload.get("last_seen")),
        }
        for device, column in DEVICE_COLUMNS.items():
            room_updates[column] = bool(status.get("devices", {}).get(device, payload.get(column, False)))
        old_configs = {}
        for device, label in (("lamp", "Đèn"), ("fan", "Quạt"), ("speaker", "Loa")):
            old_ref = FIRESTORE.collection("devices").document("%s_%s" % (room.id, device))
            old_snapshot = old_ref.get()
            old = old_snapshot.to_dict() or {} if old_snapshot.exists else {}
            old_configs[device] = {"name": old.get("name", label), "enabled": bool(old.get("enabled", True))}
        room_updates["device_config"] = payload.get("device_config") or old_configs
        batch.set(room.reference, room_updates, merge=True)
        writes += 1
        for amenity_id in sorted(set(ids)):
            link_id = f"{room.id}_{amenity_id}"
            batch.set(FIRESTORE.collection("room_amenities").document(link_id), {
                "room_id": int(room.id), "amenity_id": amenity_id,
            }, merge=True)
            writes += 1
        if writes >= 400:
            batch.commit()
            batch = FIRESTORE.batch()
            writes = 0
    batch.set(marker, {"version": 2, "migrated_at": stamp(now())})
    batch.commit()


def fs_room_amenities(room_id: int) -> tuple[list[str], list[str]]:
    snapshot = FIRESTORE.collection("rooms").document(str(room_id)).get()
    if not snapshot.exists:
        return [], []
    ids = [str(value) for value in (snapshot.to_dict() or {}).get("amenity_ids", [])]
    catalog = {str(item["id"]): item for item in get_amenities(include_disabled=True)}
    names = [catalog[key]["name"] for key in ids if key in catalog and catalog[key].get("enabled", True)]
    return ids, names


def resolve_booking_amenity_items(room_id: int, requested_ids: list[str]) -> list[dict[str, Any]]:
    """Validate selected devices against the room and return trusted catalog prices."""
    ids = list(dict.fromkeys(str(value) for value in requested_ids))
    if not ids:
        return []
    if FIRESTORE is not None:
        linked_ids, _ = fs_room_amenities(room_id)
        catalog = {str(item["id"]): item for item in get_amenities(include_disabled=True)}
        if any(aid not in linked_ids or aid not in catalog for aid in ids):
            raise HTTPException(400, "Có tiện ích không khả dụng cho phòng đã chọn")
        if any(not catalog[aid].get("enabled", True) for aid in ids):
            raise HTTPException(400, "Có tiện ích đã bị tắt")
        return [dict(catalog[aid]) for aid in ids]
    placeholders = ",".join("?" for _ in ids)
    with db() as c:
        rows = c.execute(
            "SELECT a.id,a.name,a.description,a.enabled,a.hourly_rate FROM amenities a JOIN room_amenities ra ON ra.amenity_id=a.id "
            "WHERE ra.room_id=? AND a.enabled=1 AND a.id IN (" + placeholders + ")",
            (room_id, *(int(aid) for aid in ids)),
        ).fetchall()
    items = {str(row["id"]): dict(row) for row in rows}
    if any(aid not in items for aid in ids):
        raise HTTPException(400, "Có tiện ích không khả dụng cho phòng đã chọn")
    return [items[aid] for aid in ids]


def resolve_booking_amenities(room_id: int, requested_ids: list[str]) -> list[str]:
    return [item["name"] for item in resolve_booking_amenity_items(room_id, requested_ids)]


def get_amenities(include_disabled: bool = False) -> list[dict[str, Any]]:
    global AMENITY_CACHE, AMENITY_CACHE_AT, AMENITY_CACHE_RETRY_AT
    if FIRESTORE is not None:
        current = time.monotonic()
        with AMENITY_CACHE_LOCK:
            if AMENITY_CACHE is not None and (current - AMENITY_CACHE_AT < 60 or current < AMENITY_CACHE_RETRY_AT):
                items = copy.deepcopy(AMENITY_CACHE)
            else:
                try:
                    catalog_docs = list(FIRESTORE.collection("amenities").stream())
                    if catalog_docs:
                        items = [dict(doc.to_dict() or {}, id=doc.id, hourly_rate=int((doc.to_dict() or {}).get("hourly_rate", DEFAULT_AMENITY_RATES.get(doc.id, 0)))) for doc in catalog_docs]
                    else:
                        catalog_doc = FIRESTORE.collection("app_meta").document("amenities").get()
                        items = [dict(value, id=key, hourly_rate=int(value.get("hourly_rate", DEFAULT_AMENITY_RATES.get(key, 0))) ) for key, value in (catalog_doc.to_dict() or {}).get("items", {}).items()] if catalog_doc.exists else []
                    AMENITY_CACHE = items
                    AMENITY_CACHE_AT = current
                    AMENITY_CACHE_RETRY_AT = 0.0
                except Exception as exc:
                    if type(exc).__name__ != "ResourceExhausted":
                        raise
                    if AMENITY_CACHE is not None:
                        items = copy.deepcopy(AMENITY_CACHE)
                    else:
                        with db() as c:
                            items = [dict(row) for row in c.execute("SELECT id,name,description,enabled,hourly_rate FROM amenities ORDER BY name COLLATE NOCASE").fetchall()]
                        AMENITY_CACHE = copy.deepcopy(items)
                        AMENITY_CACHE_AT = current
                    AMENITY_CACHE_RETRY_AT = current + 300
                    print("Firestore amenities read throttled; serving local amenity snapshot", flush=True)
    else:
        with db() as c:
            items = [dict(row) for row in c.execute("SELECT id,name,description,enabled,hourly_rate FROM amenities ORDER BY name COLLATE NOCASE").fetchall()]
    return sorted((x for x in items if include_disabled or x.get("enabled", True)), key=lambda x: x.get("name", "").casefold())


def invalidate_amenity_cache() -> None:
    global AMENITY_CACHE, AMENITY_CACHE_AT, AMENITY_CACHE_RETRY_AT
    with AMENITY_CACHE_LOCK:
        AMENITY_CACHE = None
        AMENITY_CACHE_AT = 0.0
        AMENITY_CACHE_RETRY_AT = 0.0


def sqlite_room(row: Any) -> dict[str, Any]:
    room = dict(row)
    with db() as c:
        links = c.execute("SELECT a.id,a.name,a.enabled FROM amenities a JOIN room_amenities ra ON ra.amenity_id=a.id WHERE ra.room_id=? ORDER BY a.name COLLATE NOCASE", (room["id"],)).fetchall()
    room["amenity_ids"] = [str(x["id"]) for x in links]
    room["amenities"] = [x["name"] for x in links if x["enabled"]]
    return room


def resolve_amenity_filter(values: list[str]) -> list[str]:
    catalog = get_amenities(include_disabled=True)
    by_id = {str(item["id"]): item["name"] for item in catalog}
    by_name = {item["name"].casefold(): item["name"] for item in catalog}
    return [by_id[v] if v in by_id else by_name[v.casefold()] for v in values if v in by_id or v.casefold() in by_name]


def fs_add_audit(actor: str, action: str, detail: str) -> None:
    event_at = now()
    event_data = {"actor": actor, "action": action, "detail": detail, "at": audit_timestamp(event_at)}
    FIRESTORE.collection("audit").document(audit_document_id(event_at)).set(event_data)


def audit_document_id(event_at: datetime) -> str:
    """Prefix audit IDs with UTC time so Firestore Console's ID order is chronological."""
    return event_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ_") + uuid.uuid4().hex[:8]


def audit_timestamp(event_at: datetime) -> str:
    """Keep audit times precise enough to order events created in the same minute."""
    return event_at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def fs_add_event(booking_id: str, event: str, detail: str) -> None:
    event_at = now()
    FIRESTORE.collection("booking_events").document(uuid.uuid4().hex).set({
        "booking_id": booking_id, "event": event, "detail": detail, "at": audit_timestamp(event_at)
    })


def fs_booking_event_ref(booking_id: str, event: str, event_at: datetime):
    return FIRESTORE.collection("booking_events").document(
        audit_document_id(event_at) + "_" + booking_id[:12] + "_" + event.lower()
    )


def fs_write_device_logs(room_id: int, devices: dict[str, Any], event_type: str = "STATE") -> None:
    """Keep device history separate from the latest room state."""
    event_at = now()
    batch = FIRESTORE.batch()
    for device_id, value in devices.items():
        if device_id not in DEVICE_COLUMNS:
            continue
        ref = FIRESTORE.collection("device_logs").document()
        device_ref = FIRESTORE.collection("devices").document(f"{room_id}_{device_id}")
        batch.set(ref, {
            "device_id": f"{room_id}_{device_id}", "room_id": room_id,
            "event_type": event_type, "device_value": value,
            "created_at": audit_timestamp(event_at),
        })
        batch.set(device_ref, {
            "room_id": room_id, "device": device_id,
            "state": "ON" if bool(value) else "OFF", "updated_at": audit_timestamp(event_at),
        }, merge=True)
    batch.commit()


def fs_update_room(room_id: int, updates: dict[str, Any]) -> bool:
    ref = FIRESTORE.collection("rooms").document(str(room_id))
    snapshot = ref.get()
    if not snapshot.exists:
        return False
    ref.set(updates, merge=True)
    invalidate_fs_room_cache()
    return True


def transition_firestore_booking(booking_id: str, expected: str, target: str) -> bool:
    booking_ref = FIRESTORE.collection("bookings").document(booking_id)
    qr_ref = FIRESTORE.collection("qr_tokens").document(booking_id)
    row_result = {"changed": False}

    @firestore.transactional
    def transition(transaction):
        snapshot = fs_transaction_get_one(transaction, booking_ref)
        if snapshot is None or not snapshot.exists or snapshot.to_dict().get("status") != expected:
            return False
        booking = snapshot.to_dict()
        room_ref = FIRESTORE.collection("rooms").document(str(booking["room_id"]))
        room_snapshot = None
        qr_snapshot = fs_transaction_get_one(transaction, qr_ref)
        if target == "COMPLETED":
            room_snapshot = fs_transaction_get_one(transaction, room_ref)
        event_at = now()
        transaction.update(booking_ref, {"status": target})
        if qr_snapshot is not None and qr_snapshot.exists and target in ("NO_SHOW", "COMPLETED"):
            transaction.update(qr_ref, {"token_status": "EXPIRED", "expired_at": audit_timestamp(event_at)})
        transaction.set(fs_booking_event_ref(booking_id, target, event_at), {
            "booking_id": booking_id, "event": target,
            "detail": "Tự động chuyển trạng thái theo thời gian booking", "at": audit_timestamp(event_at),
        })
        if target == "COMPLETED" and room_snapshot is not None and room_snapshot.exists:
            transaction.update(room_ref, {"occupied": False})
        audit_ref = FIRESTORE.collection("audit").document(audit_document_id(event_at))
        transaction.set(audit_ref, {"actor": "booking-lifecycle", "action": target, "detail": booking_id, "at": audit_timestamp(event_at)})
        return True

    row_result["changed"] = transition(FIRESTORE.transaction())
    if row_result["changed"]:
        invalidate_fs_room_cache()
    return row_result["changed"]


def process_booking_lifecycle() -> None:
    current = now()
    if FIRESTORE is not None:
        # Lifecycle only needs active bookings; scanning the entire collection on
        # every worker tick burns Firestore reads as the history grows.
        bookings = fs_bookings(statuses=("CONFIRMED", "CHECKED_IN"))
        for booking in bookings:
            status = booking.get("status")
            try:
                if status == "CONFIRMED" and current > parse_dt(booking["start"]) + timedelta(minutes=15):
                    room = fs_room(int(booking["room_id"]))
                    if not room or not room.get("occupied", False):
                        transition_firestore_booking(booking["id"], "CONFIRMED", "NO_SHOW")
                elif status == "CHECKED_IN" and current >= parse_dt(booking["end"]):
                    if transition_firestore_booking(booking["id"], "CHECKED_IN", "COMPLETED"):
                        transport = publish_room_command(booking["room_id"], {"lamp": False, "fan": False, "speaker": False})
                        if transport["transport"] != "mqtt" or not transport["published"]:
                            fs_update_room(booking["room_id"], {"light_on": False, "fan_on": False, "speaker_on": False})
            except Exception as exc:
                print("Booking lifecycle error %s: %s" % (type(exc).__name__, str(exc)), flush=True)
        for room in fs_rooms():
            last_seen = room.get("last_seen")
            if last_seen and room.get("online"):
                try:
                    if current - parse_dt(last_seen) > timedelta(seconds=60):
                        fs_update_room(room["id"], {"online": False})
                        fs_add_audit("room-monitor", "CONTROLLER_OFFLINE", "room=%s; last_seen=%s" % (room["id"], last_seen))
                except Exception:
                    continue
        return

    with LOCK, db() as c:
        c.execute("BEGIN IMMEDIATE")
        no_show = c.execute("SELECT * FROM bookings WHERE status='CONFIRMED'").fetchall()
        checked_in = c.execute("SELECT * FROM bookings WHERE status='CHECKED_IN'").fetchall()
        for row in no_show:
            if current > parse_dt(row["start"]) + timedelta(minutes=15):
                room_presence = c.execute("SELECT occupied FROM rooms WHERE id=?", (row["room_id"],)).fetchone()
                if room_presence and bool(room_presence["occupied"]):
                    continue
                changed = c.execute("UPDATE bookings SET status='NO_SHOW' WHERE id=? AND status='CONFIRMED'", (row["id"],)).rowcount
                if changed:
                    c.execute("INSERT INTO events(booking_id,event,at,detail) VALUES(?,?,?,?)", (row["id"], "NO_SHOW", stamp(current), "Booking quá hạn nhưng chưa check-in"))
                    audit(c, "booking-lifecycle", "NO_SHOW", row["id"])
        completed_ids = []
        for row in checked_in:
            if current >= parse_dt(row["end"]):
                changed = c.execute("UPDATE bookings SET status='COMPLETED' WHERE id=? AND status='CHECKED_IN'", (row["id"],)).rowcount
                if changed:
                    c.execute("UPDATE rooms SET occupied=0,light_on=0,fan_on=0,speaker_on=0 WHERE id=?", (row["room_id"],))
                    c.execute("INSERT INTO events(booking_id,event,at,detail) VALUES(?,?,?,?)", (row["id"], "COMPLETED", stamp(current), "Hết giờ; tự tắt thiết bị mô phỏng"))
                    audit(c, "booking-lifecycle", "COMPLETED", row["id"])
                    completed_ids.append((row["id"], row["room_id"]))
        room_rows = c.execute("SELECT id,online,last_seen FROM rooms WHERE online=1 AND last_seen IS NOT NULL").fetchall()
        for room in room_rows:
            try:
                if current - parse_dt(room["last_seen"]) > timedelta(seconds=60):
                    c.execute("UPDATE rooms SET online=0 WHERE id=? AND online=1", (room["id"],))
                    audit(c, "room-monitor", "CONTROLLER_OFFLINE", "room=%s; last_seen=%s" % (room["id"], room["last_seen"]))
            except Exception:
                continue
        c.execute("COMMIT")
    for _, room_id in completed_ids:
        publish_room_command(room_id, {"lamp": False, "fan": False, "speaker": False})


def lifecycle_worker() -> None:
    while True:
        interval = 900 if FIRESTORE is not None and FIRESTORE_BOOTSTRAP_PENDING else (60 if FIRESTORE is not None else 15)
        if LIFECYCLE_STOP.wait(interval):
            return
        if FIRESTORE is not None and FIRESTORE_BOOTSTRAP_PENDING:
            try:
                init_firestore()
            except Exception as exc:
                print("Firestore bootstrap retry failed %s: %s" % (type(exc).__name__, str(exc)), flush=True)
            if FIRESTORE_BOOTSTRAP_PENDING:
                continue
        try:
            process_booking_lifecycle()
        except Exception as exc:
            print("Booking lifecycle worker error %s: %s" % (type(exc).__name__, str(exc)), flush=True)


def fs_bookings(*, user_id: Optional[str] = None, statuses: Optional[tuple[str, ...]] = None,
                room_id: Optional[int] = None, limit: Optional[int] = None) -> list[dict[str, Any]]:
    result = []
    query = FIRESTORE.collection("bookings")
    if user_id is not None:
        query = query.where("user_id", "==", user_id)
    if room_id is not None:
        query = query.where("room_id", "==", room_id)
    if statuses:
        if len(statuses) == 1:
            query = query.where("status", "==", statuses[0])
        else:
            query = query.where("status", "in", list(statuses))
    if limit is not None:
        query = query.order_by("created_vn", direction=firestore.Query.DESCENDING).limit(limit)
    for doc in query.stream():
        item = doc.to_dict()
        item.setdefault("id", doc.id)
        result.append(item)
    return result


def fs_transaction_get_one(transaction, reference):
    """Transaction.get yields snapshots in the Python Firestore client."""
    return next(iter(transaction.get(reference)), None)


def fs_booking_conflict(room_id: int, start: str, end: str, exclude_id: Optional[str] = None) -> bool:
    query = FIRESTORE.collection("bookings").where("room_id", "==", room_id)
    for snapshot in query.stream():
        booking = snapshot.to_dict()
        booking.setdefault("id", snapshot.id)
        if booking.get("id") == exclude_id or booking.get("room_id") != room_id:
            continue
        if booking.get("status") not in ("CONFIRMED", "CHECKED_IN"):
            continue
        if booking.get("start", "") < end and booking.get("end", "") > start:
            return True
    return False


def fs_create_booking(data: "BookingIn", identity: dict[str, str], start: datetime, end: datetime,
                      amenities: list[str], amenity_charges: list[dict[str, Any]]) -> dict[str, Any]:
    booking_id = hashlib.sha256(data.idempotency_key.encode()).hexdigest()[:32] if data.idempotency_key else str(uuid.uuid4())
    booking_ref = FIRESTORE.collection("bookings").document(booking_id)
    room_ref = FIRESTORE.collection("rooms").document(str(data.room_id))
    idempotency_ref = FIRESTORE.collection("idempotency").document(hashlib.sha256(data.idempotency_key.encode()).hexdigest()) if data.idempotency_key else None
    qr_ref = FIRESTORE.collection("qr_tokens").document(booking_id)
    expiration = end + timedelta(minutes=15)
    qr_token = sign_payload({"booking_id": booking_id, "room_id": data.room_id, "exp": stamp(expiration)})
    booking = None

    @firestore.transactional
    def commit(transaction):
        nonlocal booking
        existing_booking = fs_transaction_get_one(transaction, booking_ref)
        idempotency_snapshot = fs_transaction_get_one(transaction, idempotency_ref) if idempotency_ref else None
        if idempotency_snapshot is not None and idempotency_snapshot.exists:
            saved_booking_id = str((idempotency_snapshot.to_dict() or {}).get("booking_id", ""))
            if saved_booking_id:
                saved_ref = FIRESTORE.collection("bookings").document(saved_booking_id)
                saved_snapshot = fs_transaction_get_one(transaction, saved_ref)
                if saved_snapshot is not None and saved_snapshot.exists:
                    booking = {**(saved_snapshot.to_dict() or {}), "id": saved_snapshot.id}
                    return booking
        if existing_booking is not None and existing_booking.exists:
            existing_data = existing_booking.to_dict() or {}
            if existing_data.get("idempotency_key") == data.idempotency_key:
                booking = {**existing_data, "id": existing_booking.id}
                return booking
        if data.idempotency_key:
            legacy_matches = transaction.get(
                FIRESTORE.collection("bookings").where("idempotency_key", "==", data.idempotency_key).limit(1)
            )
            legacy_match = next(iter(legacy_matches), None)
            if legacy_match is not None and legacy_match.exists:
                booking = {**(legacy_match.to_dict() or {}), "id": legacy_match.id}
                return booking
        room_snapshot = fs_transaction_get_one(transaction, room_ref)
        if room_snapshot is None or not room_snapshot.exists:
            raise HTTPException(404, "Không tìm thấy phòng")
        room = room_snapshot.to_dict()
        if data.people > int(room.get("capacity", 0)):
            raise HTTPException(400, "Số người vượt sức chứa phòng")
        active_bookings = transaction.get(FIRESTORE.collection("bookings").where("status", "in", ["CONFIRMED", "CHECKED_IN"]))
        for snapshot in active_bookings:
            other = snapshot.to_dict()
            if other.get("room_id") == data.room_id and other.get("start", "") < stamp(end) and other.get("end", "") > stamp(start):
                raise HTTPException(409, "Phòng vừa được đặt trong khoảng thời gian này")
        duration_hours = (end - start).total_seconds() / 3600
        room_cost = round(int(room.get("hourly_rate", 0)) * duration_hours)
        amenity_cost = sum(int(item["cost"]) for item in amenity_charges)
        cost = room_cost + amenity_cost
        created_at = now()
        booking = {
            "id": booking_id, "room_id": data.room_id, "user_id": identity["user_id"],
            "start": stamp(start), "end": stamp(end), "people": data.people,
            "room_cost": room_cost, "amenity_cost": amenity_cost, "amenity_charges": amenity_charges,
            "cost": cost, "status": "CONFIRMED", "qr_exp": stamp(expiration), "amenities": amenities,
            "created": audit_timestamp(created_at),
            "created_vn": created_at.astimezone(VN_TZ).isoformat(timespec="microseconds"),
        }
        transaction.create(booking_ref, booking)
        transaction.create(qr_ref, {
            "booking_id": booking_id, "room_id": data.room_id,
            "token_hash": hashlib.sha256(qr_token.encode()).hexdigest(),
            "issued_at": audit_timestamp(now()), "expires_at": audit_timestamp(expiration),
            "used_at": None, "token_status": "ACTIVE",
        })
        if idempotency_ref:
            transaction.create(idempotency_ref, {
                "idempotency_key_hash": idempotency_ref.id,
                "booking_id": booking_id, "created_at": audit_timestamp(now()),
            })
        transaction.update(room_ref, {"booking_version": int(room.get("booking_version", 0)) + 1})
        event_at = now()
        for event_name, detail in (
            ("PENDING", "Yêu cầu đã qua bước xác nhận của người dùng"),
            ("CONFIRMED", "Booking đã xác nhận"),
        ):
            transaction.set(fs_booking_event_ref(booking_id, event_name, event_at), {
                "booking_id": booking_id, "event": event_name, "detail": detail,
                "at": audit_timestamp(event_at),
            })
        audit_ref = FIRESTORE.collection("audit").document(audit_document_id(event_at))
        transaction.set(audit_ref, {"actor": identity["user_id"], "action": "BOOKING_CREATED", "detail": booking_id, "at": audit_timestamp(event_at)})
        return booking

    try:
        return booking_view(commit(FIRESTORE.transaction()))
    except HTTPException:
        raise
    except Exception as exc:
        import traceback

        print("========== FIRESTORE BOOKING ERROR ==========")
        print("ERROR TYPE:", type(exc).__name__)
        print("ERROR:", repr(exc))
        traceback.print_exc()
        print("==============================================", flush=True)

        raise HTTPException(
            503,
            f"Firestore error: {type(exc).__name__}: {str(exc)}"
        ) from exc

@app.on_event("startup")
def startup() -> None:
    global LIFECYCLE_THREAD
    init_db()
    init_firestore()
    start_mqtt()
    LIFECYCLE_STOP.clear()
    if LIFECYCLE_THREAD is None or not LIFECYCLE_THREAD.is_alive():
        LIFECYCLE_THREAD = threading.Thread(target=lifecycle_worker, name="booking-lifecycle", daemon=True)
        LIFECYCLE_THREAD.start()


@app.on_event("shutdown")
def shutdown() -> None:
    LIFECYCLE_STOP.set()
    if MQTT_CLIENT is not None:
        MQTT_CLIENT.loop_stop()


DEVICE_COLUMNS = {"lamp": "light_on", "fan": "fan_on", "speaker": "speaker_on"}


def mqtt_on_connect(client, userdata, flags, reason_code, properties=None):
    global MQTT_CONNECTED
    MQTT_CONNECTED = int(reason_code) == 0
    if MQTT_CONNECTED:
        client.subscribe("rooms/+/telemetry", qos=1)
        client.subscribe("rooms/+/status", qos=1)
        client.subscribe("rooms/+/devices/+/status", qos=1)


def mqtt_on_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    global MQTT_CONNECTED
    MQTT_CONNECTED = False


def apply_device_message(room_id: int, payload: dict[str, Any], actor: str = "mqtt-controller") -> None:
    assignments = []
    values = []
    if "online" in payload:
        assignments.append("online=?")
        values.append(int(bool(payload["online"])))
    elif actor == "mqtt-controller":
        assignments.append("online=?")
        values.append(1)
    if "occupied" in payload:
        assignments.append("occupied=?")
        values.append(int(bool(payload["occupied"])))
    devices = payload.get("devices", {})
    if not isinstance(devices, dict):
        devices = {}
    if "device" in payload and "on" in payload:
        devices = dict(devices, **{payload["device"]: payload["on"]})
    for device, state in devices.items():
        column = DEVICE_COLUMNS.get(device)
        if column and isinstance(state, bool):
            assignments.append(column + "=?")
            values.append(int(state))
    if actor == "mqtt-controller":
        assignments.append("last_seen=?")
        values.append(stamp(now()))
    if not assignments:
        return
    if FIRESTORE is not None:
        current_room = fs_room(room_id)
        field_updates = {}
        for assignment, value in zip(assignments, values):
            field = assignment.split("=")[0]
            field_updates[field] = bool(value) if field in ("online", "occupied", "light_on", "fan_on", "speaker_on") else value
        fs_update_room(room_id, field_updates)
        state_values = {
            device: bool(state) for device, state in devices.items()
            if device in DEVICE_COLUMNS and isinstance(state, bool)
            and current_room is not None and bool(current_room.get(DEVICE_COLUMNS[device], False)) != bool(state)
        }
        if state_values:
            fs_write_device_logs(room_id, state_values, "MQTT_STATUS")
        room_state_changed = any(
            current_room is None or bool(current_room.get(field, False)) != bool(value)
            for field, value in field_updates.items()
            if field in ("online", "occupied")
        )
        if state_values or room_state_changed:
            fs_add_audit(actor, "MQTT_STATUS", "room=%s; %s" % (room_id, json.dumps(payload, ensure_ascii=False)))
        return
    with db() as c:
        values.append(room_id)
        c.execute("UPDATE rooms SET " + ",".join(assignments) + " WHERE id=?", values)
        audit(c, actor, "MQTT_STATUS", "room=%s; %s" % (room_id, json.dumps(payload, ensure_ascii=False)))


def mqtt_on_message(client, userdata, message):
    try:
        parts = message.topic.split("/")
        room_id = int(parts[1])
        payload = json.loads(message.payload.decode("utf-8"))
        if len(parts) == 5 and parts[2] == "devices" and parts[4] == "status":
            payload = dict(payload, device=parts[3])
        apply_device_message(room_id, payload)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return
    except Exception:
        return


def start_mqtt() -> None:
    global MQTT_CLIENT
    broker = os.getenv("MQTT_BROKER", "").strip()
    if not broker or mqtt is None:
        return
    try:
        port = int(os.getenv("MQTT_PORT", "8883" if os.getenv("MQTT_TLS", "true").lower() == "true" else "1883"))
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=os.getenv("MQTT_CLIENT_ID", "smart-room-backend"))
        username = os.getenv("MQTT_USERNAME", "")
        if username:
            client.username_pw_set(username, os.getenv("MQTT_PASSWORD", ""))
        if os.getenv("MQTT_TLS", "true").lower() == "true":
            client.tls_set()
        client.on_connect = mqtt_on_connect
        client.on_disconnect = mqtt_on_disconnect
        client.on_message = mqtt_on_message
        client.connect_async(broker, port, keepalive=30)
        client.loop_start()
        MQTT_CLIENT = client
    except Exception:
        MQTT_CLIENT = None


def publish_room_command(room_id: int, devices: dict[str, bool]) -> dict[str, Any]:
    payload = {"command_id": uuid.uuid4().hex, "devices": devices, "at": stamp(now())}
    topic = "rooms/%s/command" % room_id
    if MQTT_CLIENT is not None and MQTT_CONNECTED:
        result = MQTT_CLIENT.publish(topic, json.dumps(payload), qos=1, retain=False)
        return {"transport": "mqtt", "topic": topic, "published": result.rc == mqtt.MQTT_ERR_SUCCESS}
    return {"transport": "http-simulation", "topic": topic, "published": False}


def audit(c: sqlite3.Connection, actor: str, action: str, detail: str) -> None:
    c.execute("INSERT INTO audit(actor,action,detail,at) VALUES(?,?,?,?)", (actor, action, detail, stamp(now())))


def require_admin(role: Optional[str]) -> None:
    if role != "admin":
        raise HTTPException(403, "Yêu cầu quyền Administrator")


class BookingIn(BaseModel):
    room_id: int
    start: datetime
    end: datetime
    people: int = Field(ge=1, le=100)
    amenity_ids: list[str] = Field(default_factory=list)
    user_id: str = "demo-user"
    idempotency_key: Optional[str] = None


class ChatIn(BaseModel):
    message: str
    session_id: str = "default"


class QRIn(BaseModel):
    token: str
    room_id: int


class IoTQRIn(BaseModel):
    token: str = Field(min_length=1, max_length=2048)
    selected_room_id: Optional[int] = None


class IoTStateIn(BaseModel):
    require_rescan: bool = False
    button_mask: int = Field(default=0, ge=0, le=7)
    button_state: int = Field(default=0, ge=0, le=7)
    token: str = Field(min_length=1, max_length=2048)
    occupied: Optional[bool] = None


class TelemetryIn(BaseModel):
    room_id: int
    occupied: bool
    online: bool = True
    devices: Optional[dict[str, bool]] = None


class DeviceCommandIn(BaseModel):
    devices: dict[str, bool]


class DeviceConfigIn(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None


class LoginIn(BaseModel):
    username: str
    password: str


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=24, pattern=r"^[A-Za-z0-9_.-]+$")
    name: str = Field(min_length=2, max_length=60)
    password: str = Field(min_length=8, max_length=128)


DEMO_ACCOUNTS = {
    "user": {"password": "demo123", "user_id": "demo-user", "role": "user", "name": "Người dùng demo"},
    "admin": {"password": "admin123", "user_id": "demo-admin", "role": "admin", "name": "Quản trị viên"},
}


def current_user(authorization: Optional[str] = Header(default=None)) -> dict[str, str]:
    scheme, _, token = (authorization or "").partition(" ")
    identity = SESSIONS.get(token) if scheme.lower() == "bearer" else None
    if not identity:
        raise HTTPException(401, "Vui lòng đăng nhập")
    return identity


def password_digest(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 260_000).hex()


def create_user_account(username: str, name: str, password: str) -> dict[str, str]:
    key = username.strip()
    clean_name = " ".join(name.split())
    if not clean_name:
        raise HTTPException(400, "Vui lòng nhập tên hiển thị")
    salt = secrets.token_bytes(16)
    account = {
        "username": key,
        "user_id": "user-" + uuid.uuid4().hex,
        "role": "user",
        "name": clean_name,
        "password_salt": salt.hex(),
        "password_hash": password_digest(password, salt),
        "created_at": stamp(now()),
    }
    if FIRESTORE is not None:
        ref = FIRESTORE.collection("users").document(key)
        legacy = FIRESTORE.collection("app_meta").document("auth").collection("users").document(key)
        if legacy.get(field_paths=["user_id"]).exists:
            raise HTTPException(409, "Tên tài khoản này đã được sử dụng")
        try:
            ref.create(account)
        except Exception as exc:
            if type(exc).__name__ == "AlreadyExists":
                raise HTTPException(409, "Tên tài khoản này đã được sử dụng") from exc
            raise
    else:
        try:
            with db() as connection:
                connection.execute(
                    "INSERT INTO users(username,user_id,name,password_salt,password_hash,created_at) VALUES(?,?,?,?,?,?)",
                    (key, account["user_id"], clean_name, account["password_salt"], account["password_hash"], account["created_at"]),
                )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "Tên tài khoản này đã được sử dụng") from exc
    return account


def find_user_account(username: str) -> Optional[dict[str, str]]:
    key = username.strip()
    if FIRESTORE is not None:
        account = FIRESTORE.collection("users").document(key).get()
        if account.exists:
            data = account.to_dict()
            return data if data.get("username") == key else None
        # Existing accounts created before schema v2 remain sign-in compatible.
        snapshot = FIRESTORE.collection("app_meta").document("auth").collection("users").document(key).get()
        return snapshot.to_dict() if snapshot.exists else None
    with db() as connection:
        row = connection.execute("SELECT * FROM users WHERE username=?", (key,)).fetchone()
        return dict(row) if row else None


def authenticate_account(username: str, password: str) -> dict[str, str]:
    key = username.strip()
    demo = DEMO_ACCOUNTS.get(key)
    if demo and hmac.compare_digest(password, demo["password"]):
        return {"user_id": demo["user_id"], "role": demo["role"], "name": demo["name"]}
    account = find_user_account(key)
    if not account:
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không đúng")
    try:
        actual = password_digest(password, bytes.fromhex(account["password_salt"]))
    except (KeyError, ValueError):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không đúng")
    if not hmac.compare_digest(actual, account.get("password_hash", "")):
        raise HTTPException(401, "Tên đăng nhập hoặc mật khẩu không đúng")
    return {"user_id": account["user_id"], "role": "user", "name": account["name"]}


def issue_session(account: dict[str, str]) -> dict[str, Any]:
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {key: str(account[key]) for key in ("user_id", "role", "name")}
    return {"token": token, "user": SESSIONS[token]}


def parse_dt(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    except ValueError as exc:
        raise HTTPException(400, "Thời gian phải theo ISO 8601") from exc


def free_rooms(start: datetime, end: datetime, people: int, amenities: Optional[list[str]] = None) -> list[dict[str, Any]]:
    if FIRESTORE is not None:
        requested = {a.casefold() for a in (amenities or [])}
        active_bookings = fs_bookings(statuses=("CONFIRMED", "CHECKED_IN"))
        start_text, end_text = stamp(start), stamp(end)
        result = []
        for room in fs_rooms():
            if int(room.get("capacity", 0)) < people:
                continue
            current_amenities = room.get("amenities", [])
            if requested and not requested.issubset({a.casefold() for a in current_amenities}):
                continue
            room_is_booked = any(
                booking.get("room_id") == room["id"]
                and booking.get("start", "") < end_text
                and booking.get("end", "") > start_text
                for booking in active_bookings
            )
            if not room_is_booked:
                result.append(room)
        return sorted(result, key=lambda room: room.get("hourly_rate", 0))
    with db() as c:
        rows = c.execute("SELECT * FROM rooms WHERE capacity>=? ORDER BY hourly_rate", (people,)).fetchall()
        result = []
        for row in rows:
            room = sqlite_room(row)
            if amenities and not {a.casefold() for a in amenities}.issubset({a.casefold() for a in room["amenities"]}):
                continue
            conflict = c.execute("""SELECT 1 FROM bookings WHERE room_id=?
              AND status IN ('CONFIRMED','CHECKED_IN') AND start<? AND end>? LIMIT 1""",
              (room["id"], stamp(end), stamp(start))).fetchone()
            if not conflict:
                result.append(room)
        return result


def _base36(value: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    output = ""
    while value:
        value, remainder = divmod(value, 36)
        output = alphabet[remainder] + output
    return output


def sign_payload(payload: dict[str, Any]) -> str:
    """Create a compact, signed QR token (v2); it is signed, not encrypted."""
    booking_id = str(payload["booking_id"])
    try:
        booking_bytes = b"u" + uuid.UUID(booking_id).bytes
    except ValueError:
        booking_bytes = b"s" + booking_id.encode()
    booking_ref = base64.urlsafe_b64encode(booking_bytes).decode().rstrip("=")
    expiration = int(parse_dt(str(payload["exp"])).timestamp())
    body = f"v2.{booking_ref}.{_base36(expiration)}"
    signature = hmac.new(SECRET, body.encode(), hashlib.sha256).digest()[:12]
    mac = base64.urlsafe_b64encode(signature).decode().rstrip("=")
    return f"{body}.{mac}"


def firestore_qr_booking_ref(booking_id: str):
    """Resolve the signed UUID against either historical document ID format."""
    bookings = FIRESTORE.collection("bookings")
    ref = bookings.document(booking_id)
    snapshot = ref.get()
    if not snapshot.exists and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", booking_id):
        ref = bookings.document(uuid.UUID(booking_id).hex)
        snapshot = ref.get()
    return ref, snapshot


def decode_token(token: str) -> dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) == 4 and parts[0] == "v2":
            _, booking_ref, expiration36, supplied_mac = parts
            body = ".".join(parts[:3])
            expected_mac = hmac.new(SECRET, body.encode(), hashlib.sha256).digest()[:12]
            supplied = base64.urlsafe_b64decode(supplied_mac + "=" * (-len(supplied_mac) % 4))
            if not hmac.compare_digest(supplied, expected_mac):
                raise ValueError("signature")
            booking_bytes = base64.urlsafe_b64decode(booking_ref + "=" * (-len(booking_ref) % 4))
            if booking_bytes[:1] == b"u":
                booking_id = str(uuid.UUID(bytes=booking_bytes[1:]))
            elif booking_bytes[:1] == b"s":
                booking_id = booking_bytes[1:].decode()
            else:
                raise ValueError("booking id")
            expiration = int(expiration36, 36)
            return {"booking_id": booking_id, "exp": datetime.fromtimestamp(expiration, timezone.utc).isoformat()}

        # Accept QR tokens generated before compact v2 so already downloaded codes still work.
        body, signature = token.split(".", 1)
        expected = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except Exception as exc:
        raise HTTPException(400, "QR không hợp lệ hoặc đã bị thay đổi") from exc


def booking_view(row: Union[sqlite3.Row, dict]) -> dict[str, Any]:
    booking = dict(row)
    if isinstance(booking.get("amenities"), str):
        try:
            booking["amenities"] = json.loads(booking["amenities"])
        except (TypeError, json.JSONDecodeError):
            booking["amenities"] = []
    if not isinstance(booking.get("amenities"), list):
        booking["amenities"] = []
    else:
        booking["amenities"] = [str(item) for item in booking["amenities"] if isinstance(item, (str, int, float))]
    if isinstance(booking.get("amenity_charges"), str):
        try:
            booking["amenity_charges"] = json.loads(booking["amenity_charges"])
        except (TypeError, json.JSONDecodeError):
            booking["amenity_charges"] = []
    if not isinstance(booking.get("amenity_charges"), list):
        booking["amenity_charges"] = []
    booking["amenity_cost"] = int(booking.get("amenity_cost") or 0)
    booking["room_cost"] = int(booking.get("room_cost") or max(int(booking.get("cost") or 0) - booking["amenity_cost"], 0))
    booking["qr_token"] = sign_payload({"booking_id": booking["id"], "room_id": booking["room_id"], "exp": booking["qr_exp"]})
    return booking


@app.get("/")
def home():
    return FileResponse(str(BASE / "static" / "index.html"))


@app.get("/api/health")
def health():
    ai_status = {"ai_provider": "groq", "ai_enabled": bool(os.getenv("GROQ_API_KEY", "").strip()), "ai_model": GROQ_MODEL}
    if FIRESTORE is None:
        return {"status": "ok", "database": "sqlite", "firestore_connected": False, **ai_status}
    # Render polls this route. Do not spend one Firestore read per health ping,
    # especially when the project has reached its daily read quota.
    return {
        "status": "ok", "database": "firestore", "firestore_configured": True,
        "firestore_project": FIRESTORE.project,
        "bootstrap_pending": FIRESTORE_BOOTSTRAP_PENDING, **ai_status,
    }


@app.post("/api/auth/login")
def login(data: LoginIn):
    return issue_session(authenticate_account(data.username, data.password))


@app.post("/api/auth/register")
def register(data: RegisterIn):
    key = data.username.strip()
    if key in DEMO_ACCOUNTS:
        raise HTTPException(409, "Tên tài khoản này đã được dành cho tài khoản demo")
    account = create_user_account(key, data.name, data.password)
    identity = {"user_id": account["user_id"], "role": "user", "name": account["name"]}
    return issue_session(identity)


@app.get("/api/auth/me")
def whoami(identity: dict[str, str] = Depends(current_user)):
    return identity


@app.get("/api/rooms")
def rooms(identity: dict[str, str] = Depends(current_user)):
    if FIRESTORE is not None:
        return [{**r, "devices": {"lamp": bool(r["light_on"]), "fan": bool(r["fan_on"]), "speaker": bool(r["speaker_on"])}} for r in fs_rooms()]
    with db() as c:
        return [{**sqlite_room(r), "devices": {"lamp": bool(r["light_on"]), "fan": bool(r["fan_on"]), "speaker": bool(r["speaker_on"])}} for r in c.execute("SELECT * FROM rooms ORDER BY id").fetchall()]


@app.get("/api/availability")
def availability(start: str, end: str, people: int = 1, amenities: str = "", identity: dict[str, str] = Depends(current_user)):
    s, e = parse_dt(start), parse_dt(end)
    if s >= e or s < now() - timedelta(minutes=1):
        raise HTTPException(400, "Khoảng thời gian không hợp lệ")
    validate_booking_duration(s, e)
    return free_rooms(s, e, people, resolve_amenity_filter([x.strip() for x in amenities.split(",") if x.strip()]))


@app.get("/api/amenities")
def amenities(identity: dict[str, str] = Depends(current_user)):
    return get_amenities()


@app.get("/api/booking-policy")
def booking_policy(identity: dict[str, str] = Depends(current_user)):
    return get_booking_policy()


@app.patch("/api/admin/booking-policy")
def update_booking_policy(values: dict[str, Any], identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    if set(values) not in ({"allowed_durations_minutes"}, {"allowed_durations_minutes", "start_step_minutes"}):
        raise HTTPException(400, "Hãy chọn các thời lượng thuê được phép")
    durations = values["allowed_durations_minutes"]
    valid_durations = {1, 2, *range(60, 721, 60)}
    if not isinstance(durations, list) or not durations or any(type(value) is not int or value not in valid_durations for value in durations):
        raise HTTPException(400, "Chỉ chọn 1–2 phút để thử hoặc thời lượng nguyên tiếng từ 1 đến 12 tiếng")
    step = values.get("start_step_minutes", get_booking_policy()["start_step_minutes"])
    if type(step) is not int or step not in (1, 30):
        raise HTTPException(400, "Bước giờ bắt đầu phải là 1 hoặc 30 phút")
    return {"ok": True, **save_booking_policy(sorted(set(durations)), step)}


@app.get("/api/admin/amenities")
def admin_amenities(identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    return get_amenities(include_disabled=True)


@app.post("/api/admin/amenities")
def create_amenity(values: dict[str, Any], identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    raise HTTPException(400, "Danh mục tiện ích cố định gồm Đèn, Quạt và Loa")


@app.patch("/api/admin/amenities/{amenity_id}")
def update_amenity(amenity_id: str, values: dict[str, Any], identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    if not values or set(values) - {"enabled", "hourly_rate"}:
        raise HTTPException(400, "Chỉ được chỉnh trạng thái và giá mỗi giờ của tiện ích")
    if "enabled" in values:
        values["enabled"] = bool(values["enabled"])
    if "hourly_rate" in values:
        try:
            if isinstance(values["hourly_rate"], bool):
                raise ValueError
            values["hourly_rate"] = int(values["hourly_rate"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "Giá tiện ích phải là số nguyên không âm") from exc
        if values["hourly_rate"] < 0:
            raise HTTPException(400, "Giá tiện ích phải là số nguyên không âm")
    try:
        if FIRESTORE is not None:
            ref = FIRESTORE.collection("amenities").document(amenity_id)
            snapshot = ref.get()
            if not snapshot.exists:
                raise HTTPException(404, "Không tìm thấy tiện ích")
            ref.set(values, merge=True)
            fs_add_audit("admin", "AMENITY_UPDATED", amenity_id + ": " + json.dumps(values, ensure_ascii=False))
        else:
            with db() as c:
                result = c.execute("UPDATE amenities SET " + ",".join(k+"=?" for k in values) + " WHERE id=?", (*values.values(), int(amenity_id)))
                if not result.rowcount:
                    raise HTTPException(404, "Không tìm thấy tiện ích")
                audit(c, "admin", "AMENITY_UPDATED", amenity_id + ": " + json.dumps(values, ensure_ascii=False))
        invalidate_amenity_cache()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Tên tiện ích đã được sử dụng") from exc
    return {"ok": True, "id": amenity_id, **values}


@app.put("/api/admin/rooms/{room_id}/amenities")
def assign_room_amenities(room_id: int, values: dict[str, Any], identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    ids = [str(x) for x in values.get("amenity_ids", [])]
    catalog = {str(item["id"]): item for item in get_amenities(include_disabled=True)}
    if any(aid not in catalog for aid in ids):
        raise HTTPException(400, "Có tiện ích không tồn tại")
    if FIRESTORE is not None:
        room_ref = FIRESTORE.collection("rooms").document(str(room_id))
        room_snapshot = room_ref.get()
        if not room_snapshot.exists:
            raise HTTPException(404, "Không tìm thấy phòng")
        current_links = list(FIRESTORE.collection("room_amenities").where("room_id", "==", room_id).stream())
        batch = FIRESTORE.batch()
        for link in current_links:
            batch.delete(link.reference)
        for amenity_id in ids:
            batch.set(FIRESTORE.collection("room_amenities").document(f"{room_id}_{amenity_id}"), {
                "room_id": room_id, "amenity_id": amenity_id,
            })
        batch.set(room_ref, {"amenity_ids": ids, "amenities": firestore.DELETE_FIELD}, merge=True)
        batch.commit()
        invalidate_fs_room_cache()
        fs_add_audit("admin", "ROOM_AMENITIES_UPDATED", "room=%s; amenities=%s" % (room_id, ",".join(ids)))
    else:
        with db() as c:
            if not c.execute("SELECT 1 FROM rooms WHERE id=?", (room_id,)).fetchone():
                raise HTTPException(404, "Không tìm thấy phòng")
            c.execute("DELETE FROM room_amenities WHERE room_id=?", (room_id,))
            for aid in ids:
                c.execute("INSERT INTO room_amenities(room_id,amenity_id) VALUES(?,?)", (room_id, int(aid)))
            audit(c, "admin", "ROOM_AMENITIES_UPDATED", "room=%s; amenities=%s" % (room_id, ",".join(ids)))
    return {"ok": True, "room_id": room_id, "amenity_ids": ids}


@app.post("/api/bookings")
def create_booking(data: BookingIn, identity: dict[str, str] = Depends(current_user)):
    start = data.start.replace(tzinfo=timezone.utc) if data.start.tzinfo is None else data.start.astimezone(timezone.utc)
    end = data.end.replace(tzinfo=timezone.utc) if data.end.tzinfo is None else data.end.astimezone(timezone.utc)
    if start >= end or start < now() - timedelta(minutes=1):
        raise HTTPException(400, "Khoảng thời gian không hợp lệ")
    validate_booking_duration(start, end)
    amenity_items = resolve_booking_amenity_items(data.room_id, data.amenity_ids)
    amenities = [item["name"] for item in amenity_items]
    duration_hours = (end - start).total_seconds() / 3600
    amenity_charges = [
        {
            "id": str(item["id"]),
            "name": item["name"],
            "hourly_rate": int(item.get("hourly_rate", 0)),
            "cost": round(int(item.get("hourly_rate", 0)) * duration_hours),
        }
        for item in amenity_items
    ]
    if FIRESTORE is not None:
        return fs_create_booking(data, identity, start, end, amenities, amenity_charges)
    with LOCK, db() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            if data.idempotency_key:
                existing = c.execute("SELECT * FROM bookings WHERE idempotency_key=?", (data.idempotency_key,)).fetchone()
                if existing:
                    c.execute("COMMIT")
                    return booking_view(existing)
            room = c.execute("SELECT * FROM rooms WHERE id=?", (data.room_id,)).fetchone()
            if not room:
                raise HTTPException(404, "Không tìm thấy phòng")
            if data.people > room["capacity"]:
                raise HTTPException(400, "Số người vượt sức chứa phòng")
            conflict = c.execute("""SELECT 1 FROM bookings WHERE room_id=?
              AND status IN ('CONFIRMED','CHECKED_IN') AND start<? AND end>? LIMIT 1""",
              (data.room_id, stamp(end), stamp(start))).fetchone()
            if conflict:
                raise HTTPException(409, "Phòng vừa được đặt trong khoảng thời gian này")
            booking_id = str(uuid.uuid4())
            room_cost = round(room["hourly_rate"] * duration_hours)
            amenity_cost = sum(item["cost"] for item in amenity_charges)
            cost = room_cost + amenity_cost
            expiration = end + timedelta(minutes=15)
            c.execute("INSERT INTO bookings(id,room_id,user_id,start,end,people,cost,room_cost,amenity_cost,amenity_charges,status,qr_exp,idempotency_key,created,amenities) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (booking_id, data.room_id, identity["user_id"], stamp(start), stamp(end), data.people, cost, room_cost, amenity_cost, json.dumps(amenity_charges, ensure_ascii=False), "CONFIRMED", stamp(expiration), data.idempotency_key, stamp(now()), json.dumps(amenities, ensure_ascii=False)))
            c.execute("INSERT INTO events(booking_id,event,at,detail) VALUES(?,?,?,?)", (booking_id, "PENDING", stamp(now()), "Yêu cầu đã qua bước xác nhận của người dùng"))
            c.execute("INSERT INTO events(booking_id,event,at,detail) VALUES(?,?,?,?)", (booking_id, "CONFIRMED", stamp(now()), "Booking đã xác nhận"))
            audit(c, identity["user_id"], "BOOKING_CREATED", booking_id)
            c.execute("COMMIT")
            return booking_view(c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone())
        except Exception:
            c.execute("ROLLBACK")
            raise


@app.get("/api/bookings")
def list_bookings(identity: dict[str, str] = Depends(current_user)):
    if FIRESTORE is not None:
        try:
            items = fs_bookings(user_id=identity["user_id"])
        except Exception as exc:
            if type(exc).__name__ == "ResourceExhausted":
                print("Firestore booking list throttled: quota exceeded", flush=True)
                raise HTTPException(503, "Firestore đang giới hạn lượt đọc. Thử tải lại sau ít phút.") from exc
            raise
        items.sort(key=lambda item: (item.get("created_vn", item.get("created", "")), item["id"]), reverse=True)
        current = now()
        room_names = {str(room["id"]): room["name"] for room in fs_rooms()}
        return [
            dict(booking_view(item), room_name=room_names.get(str(item["room_id"]), item.get("room_name") or "Chưa có tên phòng"))
            for index, item in enumerate(items)
            if index < 50 or (
                item.get("status") in ("CONFIRMED", "CHECKED_IN") and parse_dt(item["end"]) > current
            )
        ]
    with db() as c:
        rows = c.execute(
            "SELECT b.*, r.name AS room_name FROM bookings b "
            "LEFT JOIN rooms r ON r.id=b.room_id WHERE b.user_id=? "
            "ORDER BY b.created DESC, b.id DESC",
            (identity["user_id"],),
        ).fetchall()
        return [booking_view(r) for r in rows]


@app.get("/api/bookings/{booking_id}")
def get_booking(booking_id: str, identity: dict[str, str] = Depends(current_user)):
    if FIRESTORE is not None:
        snapshot = FIRESTORE.collection("bookings").document(booking_id).get()
        if not snapshot.exists:
            raise HTTPException(404, "Không tìm thấy booking")
        row = {**snapshot.to_dict(), "id": snapshot.id}
    else:
        with db() as c:
            snapshot = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if not snapshot:
                raise HTTPException(404, "Không tìm thấy booking")
            row = dict(snapshot)
    if identity["role"] != "admin" and row.get("user_id") != identity["user_id"]:
        raise HTTPException(403, "Không có quyền xem booking này")
    return booking_view(row)


@app.get("/api/bookings/{booking_id}/events")
def booking_events(booking_id: str, identity: dict[str, str] = Depends(current_user)):
    booking = get_booking(booking_id, identity)
    if FIRESTORE is not None:
        events = [doc.to_dict() or {} for doc in FIRESTORE.collection("booking_events").where("booking_id", "==", booking_id).stream()]
        if not events:
            events = booking.get("events", [])
    else:
        with db() as c:
            events = [dict(row) for row in c.execute("SELECT * FROM events WHERE booking_id=? ORDER BY id", (booking_id,)).fetchall()]
    return {"booking_id": booking["id"], "events": sorted(events, key=lambda event: event.get("at", ""))}


@app.post("/api/bookings/{booking_id}/cancel")
def cancel_booking(booking_id: str, identity: dict[str, str] = Depends(current_user)):
    if FIRESTORE is not None:
        ref = FIRESTORE.collection("bookings").document(booking_id)
        qr_ref = FIRESTORE.collection("qr_tokens").document(booking_id)
        @firestore.transactional
        def cancel(transaction):
            snapshot = fs_transaction_get_one(transaction, ref)
            if snapshot is None or not snapshot.exists:
                raise HTTPException(404, "Không tìm thấy booking")
            row = snapshot.to_dict()
            if identity["role"] != "admin" and row.get("user_id") != identity["user_id"]:
                raise HTTPException(403, "Không có quyền hủy booking này")
            if row.get("status") != "CONFIRMED":
                raise HTTPException(409, "Chỉ hủy được booking CONFIRMED")
            qr_snapshot = fs_transaction_get_one(transaction, qr_ref)
            event_at = now()
            transaction.update(ref, {"status": "CANCELLED"})
            if qr_snapshot is not None and qr_snapshot.exists:
                transaction.update(qr_ref, {"token_status": "REVOKED", "revoked_at": audit_timestamp(event_at)})
            transaction.set(fs_booking_event_ref(booking_id, "CANCELLED", event_at), {
                "booking_id": booking_id, "event": "CANCELLED", "detail": "Người dùng hủy booking",
                "at": audit_timestamp(event_at),
            })
            audit_ref = FIRESTORE.collection("audit").document(audit_document_id(event_at))
            transaction.set(audit_ref, {"actor": identity["user_id"], "action": "BOOKING_CANCELLED", "detail": booking_id, "at": audit_timestamp(event_at)})
            return True
        cancel(FIRESTORE.transaction())
        return {"ok": True, "status": "CANCELLED"}
    with LOCK, db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
        if not row:
            c.execute("ROLLBACK")
            raise HTTPException(404, "Không tìm thấy booking")
        if identity["role"] != "admin" and row["user_id"] != identity["user_id"]:
            c.execute("ROLLBACK")
            raise HTTPException(403, "Không có quyền hủy booking này")
        if row["status"] != "CONFIRMED":
            c.execute("ROLLBACK")
            raise HTTPException(409, "Chỉ hủy được booking CONFIRMED")
        c.execute("UPDATE bookings SET status='CANCELLED' WHERE id=? AND status='CONFIRMED'", (booking_id,))
        c.execute("INSERT INTO events(booking_id,event,at,detail) VALUES(?,?,?,?)", (booking_id, "CANCELLED", stamp(now()), "Người dùng hủy booking"))
        audit(c, identity["user_id"], "BOOKING_CANCELLED", booking_id)
        c.execute("COMMIT")
        return {"ok": True, "status": "CANCELLED"}


@app.post("/api/qr/validate")
def validate_qr(data: QRIn, identity: dict[str, str] = Depends(current_user)):
    return _validate_qr(data, identity, activate_devices=True)


def booking_control_mask(booking: dict[str, Any]) -> int:
    """Map booked amenities to the three local ESP32 outputs."""
    charges = booking.get("amenity_charges") or []
    names = booking.get("amenities") or []
    if isinstance(charges, str):
        try:
            charges = json.loads(charges)
        except (TypeError, json.JSONDecodeError):
            charges = []
    if isinstance(names, str):
        try:
            names = json.loads(names)
        except (TypeError, json.JSONDecodeError):
            names = []
    keys = set()
    if isinstance(charges, list):
        for item in charges:
            if isinstance(item, dict):
                keys.update(str(item.get(key, "")).strip().casefold() for key in ("id", "name"))
    if isinstance(names, list):
        keys.update(str(name).strip().casefold() for name in names)

    mask = 0
    if keys & {"lamp", "led", "đèn", "den"}:
        mask |= 1 << 0
    if keys & {"fan", "quạt", "quat"}:
        mask |= 1 << 1
    # The project books a speaker amenity; its authorized local output is the relay.
    if keys & {"speaker", "loa", "relay"}:
        mask |= 1 << 2
    return mask


def seconds_until_booking_end(booking: dict[str, Any]) -> int:
    seconds = (parse_dt(str(booking["end"])) - now()).total_seconds()
    return max(0, int(seconds + 0.999))


def _validate_qr(data: QRIn, identity: dict[str, str], activate_devices: bool):
    payload = decode_token(data.token)
    if now() > parse_dt(payload.get("exp", "")):
        raise HTTPException(403, "QR đã hết hạn")
    if FIRESTORE is not None:
        booking_ref, _ = firestore_qr_booking_ref(payload["booking_id"])
        room_ref = FIRESTORE.collection("rooms").document(str(data.room_id))
        qr_ref = FIRESTORE.collection("qr_tokens").document(booking_ref.id)
        supplied_token_hash = hashlib.sha256(data.token.encode()).hexdigest()

        @firestore.transactional
        def checkin(transaction):
            booking_snapshot = fs_transaction_get_one(transaction, booking_ref)
            if booking_snapshot is None or not booking_snapshot.exists:
                raise HTTPException(404, "Không tìm thấy booking phù hợp")
            row = booking_snapshot.to_dict()
            if row.get("room_id") != data.room_id:
                raise HTTPException(404, "Không tìm thấy booking phù hợp")
            if identity["role"] != "admin" and row.get("user_id") != identity["user_id"]:
                raise HTTPException(403, "QR không thuộc booking của tài khoản này")
            reauthorize_active_booking = not activate_devices and row.get("status") == "CHECKED_IN"
            if row.get("status") != "CONFIRMED" and not reauthorize_active_booking:
                raise HTTPException(409, "Booking không còn ở trạng thái CONFIRMED")
            qr_snapshot = fs_transaction_get_one(transaction, qr_ref)
            if qr_snapshot is not None and qr_snapshot.exists:
                qr_record = qr_snapshot.to_dict() or {}
                reusable_used_token = reauthorize_active_booking and qr_record.get("token_status") == "USED"
                if qr_record.get("token_status") != "ACTIVE" and not reusable_used_token:
                    raise HTTPException(409, "QR đã được dùng hoặc bị vô hiệu hóa")
                if qr_record.get("room_id") != data.room_id or not hmac.compare_digest(str(qr_record.get("token_hash", "")), supplied_token_hash):
                    raise HTTPException(400, "QR không khớp với booking hoặc phòng này")
            if now() < parse_dt(row["start"]):
                raise HTTPException(403, "Chưa tới giờ check-in")
            if now() >= parse_dt(row["end"]):
                raise HTTPException(403, "Đã quá thời gian check-in")
            room_snapshot = fs_transaction_get_one(transaction, room_ref)
            if room_snapshot is None or not room_snapshot.exists:
                raise HTTPException(404, "Không tìm thấy phòng")
            if reauthorize_active_booking:
                if row.get("requires_rescan"):
                    transaction.update(booking_ref, {"requires_rescan": False})
                return row
            event_at = now()
            transaction.update(booking_ref, {"status": "CHECKED_IN"})
            if qr_snapshot is not None and qr_snapshot.exists:
                transaction.update(qr_ref, {"token_status": "USED", "used_at": audit_timestamp(event_at)})
            transaction.set(fs_booking_event_ref(row["id"], "CHECKED_IN", event_at), {
                "booking_id": row["id"], "event": "CHECKED_IN", "at": audit_timestamp(event_at),
                "detail": "QR hợp lệ; " + ("gửi lệnh thiết bị" if activate_devices else "bật ngõ ra theo tiện ích booking"),
            })
            room_updates = {"occupied": True}
            if not activate_devices:
                room_updates.update({"light_on": False, "fan_on": False, "speaker_on": False})
            transaction.update(room_ref, room_updates)
            audit_ref = FIRESTORE.collection("audit").document(audit_document_id(event_at))
            transaction.set(audit_ref, {"actor": row["user_id"], "action": "CHECK_IN", "detail": row["id"], "at": audit_timestamp(event_at)})
            return row

        row = checkin(FIRESTORE.transaction())
        invalidate_fs_room_cache()
        control_mask = booking_control_mask(row)
        transport = {"transport": "esp32-local-outputs", "published": False}
        devices = {}
        if activate_devices:
            devices = {"lamp": True, "fan": True, "speaker": True}
            transport = publish_room_command(data.room_id, devices)
            if transport["transport"] != "mqtt" or not transport["published"]:
                fs_update_room(data.room_id, {"light_on": True, "fan_on": True, "speaker_on": True})
        return {"ok": True, "booking_id": row["id"], "status": "CHECKED_IN", "control_mask": control_mask,
                "seconds_until_end": seconds_until_booking_end(row), "devices": devices, **transport}
    with db() as c:
        row = c.execute("SELECT * FROM bookings WHERE id=?", (payload.get("booking_id"),)).fetchone()
        if not row or row["room_id"] != data.room_id:
            raise HTTPException(404, "Không tìm thấy booking phù hợp")
        if identity["role"] != "admin" and row["user_id"] != identity["user_id"]:
            raise HTTPException(403, "QR không thuộc booking của tài khoản này")
        reauthorize_active_booking = not activate_devices and row["status"] == "CHECKED_IN"
        if row["status"] != "CONFIRMED" and not reauthorize_active_booking:
            raise HTTPException(409, "Booking không còn ở trạng thái CONFIRMED")
        if now() < parse_dt(row["start"]):
            raise HTTPException(403, "Chưa tới giờ check-in")
        if now() >= parse_dt(row["end"]):
            raise HTTPException(403, "Đã quá thời gian check-in")
        if reauthorize_active_booking:
            c.execute("UPDATE bookings SET requires_rescan=0 WHERE id=?", (row["id"],))
            control_mask = booking_control_mask(dict(row))
            return {"ok": True, "booking_id": row["id"], "status": "CHECKED_IN", "control_mask": control_mask,
                    "seconds_until_end": seconds_until_booking_end(dict(row)),
                    "devices": {}, "transport": "esp32-local-outputs", "published": False}
        c.execute("BEGIN IMMEDIATE")
        c.execute("UPDATE bookings SET status='CHECKED_IN' WHERE id=? AND status='CONFIRMED'", (row["id"],))
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            c.execute("ROLLBACK")
            raise HTTPException(409, "Booking đã được xử lý")
        if activate_devices:
            c.execute("UPDATE rooms SET occupied=1 WHERE id=?", (data.room_id,))
        else:
            c.execute("UPDATE rooms SET occupied=1,light_on=0,fan_on=0,speaker_on=0 WHERE id=?", (data.room_id,))
        event_detail = "QR hợp lệ; " + ("bật thiết bị mô phỏng" if activate_devices else "bật ngõ ra theo tiện ích booking")
        c.execute("INSERT INTO events(booking_id,event,at,detail) VALUES(?,?,?,?)", (row["id"], "CHECKED_IN", stamp(now()), event_detail))
        audit(c, row["user_id"], "CHECK_IN", row["id"])
        c.execute("COMMIT")
    control_mask = booking_control_mask(dict(row))
    transport = {"transport": "esp32-local-outputs", "published": False}
    devices = {}
    if activate_devices:
        devices = {"lamp": True, "fan": True, "speaker": True}
        transport = publish_room_command(data.room_id, devices)
        if transport["transport"] != "mqtt" or not transport["published"]:
            with db() as c:
                c.execute("UPDATE rooms SET light_on=1,fan_on=1,speaker_on=1 WHERE id=?", (data.room_id,))
    return {"ok": True, "booking_id": row["id"], "status": "CHECKED_IN", "control_mask": control_mask,
            "seconds_until_end": seconds_until_booking_end(dict(row)), "devices": devices, **transport}


@app.post("/api/iot/qr/validate")
def validate_qr_from_device(
    data: IoTQRIn,
    x_device_key: Optional[str] = Header(default=None),
):
    """Validate a scanned room QR from a trusted room controller."""
    expected_key = os.getenv("IOT_DEVICE_KEY", "").strip()
    if not expected_key:
        raise HTTPException(503, "Backend chưa cấu hình IOT_DEVICE_KEY")
    if not x_device_key or not hmac.compare_digest(x_device_key, expected_key):
        raise HTTPException(401, "Thiết bị chưa được xác thực")
    try:
        payload = decode_token(data.token)
        booking_id = str(payload.get("booking_id", ""))
        if not booking_id:
            raise ValueError("booking id")
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(400, "QR không hợp lệ")
    # Compact QR v2 signs the booking ID and expiry, not a room ID. Resolve
    # its room on the server so the board never supplies a trusted room value.
    if FIRESTORE is not None:
        _, booking_snapshot = firestore_qr_booking_ref(booking_id)
        if not booking_snapshot.exists:
            raise HTTPException(404, "Không tìm thấy booking phù hợp")
        try:
            room_id = int((booking_snapshot.to_dict() or {}).get("room_id"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Booking không có mã phòng hợp lệ")
    else:
        with db() as connection:
            booking_row = connection.execute("SELECT room_id FROM bookings WHERE id=?", (booking_id,)).fetchone()
        if not booking_row:
            raise HTTPException(404, "Không tìm thấy booking phù hợp")
        room_id = int(booking_row["room_id"])
    if data.selected_room_id is not None and data.selected_room_id != room_id:
        raise HTTPException(403, "QR này không thuộc phòng đang chọn trên ESP32")
    # Reuse the transactional check-in path as web validation, but return only
    # the booked control permissions; the ESP32 switches its local outputs.
    result = _validate_qr(
        QRIn(token=data.token, room_id=room_id),
        {"role": "admin", "user_id": "iot-controller"},
        activate_devices=False,
    )
    return {**result, "room_id": room_id}


@app.get("/api/iot/rooms")
def iot_rooms(x_device_key: Optional[str] = Header(default=None)):
    """List selectable rooms for the hardware's single room-selection button."""
    expected_key = os.getenv("IOT_DEVICE_KEY", "").strip()
    if not expected_key:
        raise HTTPException(503, "Backend chưa cấu hình IOT_DEVICE_KEY")
    if not x_device_key or not hmac.compare_digest(x_device_key, expected_key):
        raise HTTPException(401, "Thiết bị chưa được xác thực")
    rooms = fs_rooms() if FIRESTORE is not None else sqlite_rooms_snapshot()
    rows = []
    import unicodedata
    for room in sorted(rooms, key=lambda item: int(item.get("id", 0))):
        name = str(room.get("name", "Phòng")).replace("\t", " ").replace("\r", " ").replace("\n", " ")
        ascii_name = name.replace("đ", "d").replace("Đ", "D")
        ascii_name = unicodedata.normalize("NFKD", ascii_name).encode("ascii", "ignore").decode("ascii")
        rows.append(f"{int(room['id'])}\t{name}\t{ascii_name}")
    return PlainTextResponse("\n".join(rows), media_type="text/plain; charset=utf-8")


class IoTPresenceIn(BaseModel):
    room_id: int
    occupied: bool


@app.post("/api/iot/presence")
def report_presence(data: IoTPresenceIn, x_device_key: Optional[str] = Header(default=None)):
    expected = os.getenv("IOT_DEVICE_KEY", "").strip()
    if not expected or not hmac.compare_digest(x_device_key or "", expected):
        raise HTTPException(401, "Thiết bị chưa được xác thực")
    seen = stamp(now())
    if FIRESTORE is not None:
        found = fs_update_room(data.room_id, {"occupied": data.occupied, "online": True, "last_seen": seen})
    else:
        with db() as connection:
            found = connection.execute(
                "UPDATE rooms SET occupied=?,online=1,last_seen=? WHERE id=?",
                (data.occupied, seen, data.room_id),
            ).rowcount
    if not found:
        raise HTTPException(404, "Không tìm thấy phòng")
    return {"ok": True}


@app.post("/api/iot/room-state")
def iot_room_state(data: IoTStateIn, x_device_key: Optional[str] = Header(default=None)):
    """Return the web-selected output states for this active checked-in QR."""
    expected_key = os.getenv("IOT_DEVICE_KEY", "").strip()
    if not expected_key:
        raise HTTPException(503, "Backend chưa cấu hình IOT_DEVICE_KEY")
    if not x_device_key or not hmac.compare_digest(x_device_key, expected_key):
        raise HTTPException(401, "Thiết bị chưa được xác thực")
    payload = decode_token(data.token)
    if now() > parse_dt(payload.get("exp", "")):
        raise HTTPException(403, "QR đã hết hạn")
    booking_id = str(payload.get("booking_id", ""))
    def changes_for(booking):
        if now() >= parse_dt(booking["end"]):
            raise HTTPException(409, "Booking đã hết giờ")
        if booking.get("status") != "CHECKED_IN":
            raise HTTPException(409, "Booking chưa check-in hoặc đã kết thúc")
        if data.require_rescan:
            return 0, dict(light_on=False, fan_on=False, speaker_on=False, occupied=False)
        if booking.get("requires_rescan"):
            raise HTTPException(409, "Vui lòng quét lại QR")
        mask = booking_control_mask(booking)
        return mask, {column: bool(data.button_state & bit)
                      for bit, column in ((1, "light_on"), (2, "fan_on"), (4, "speaker_on"))
                      if bit & data.button_mask & mask}

    if FIRESTORE is not None:
        booking_ref, _ = firestore_qr_booking_ref(booking_id)

        @firestore.transactional
        def sync(transaction):
            snapshot = fs_transaction_get_one(transaction, booking_ref)
            if not snapshot or not snapshot.exists:
                raise HTTPException(404, "Không tìm thấy booking")
            booking = snapshot.to_dict()
            mask, updates = changes_for(booking)
            room_id = int(booking["room_id"])
            ref = FIRESTORE.collection("rooms").document(str(room_id))
            snapshot = fs_transaction_get_one(transaction, ref)
            if not snapshot or not snapshot.exists:
                raise HTTPException(404, "Không tìm thấy phòng")
            if data.require_rescan:
                transaction.update(booking_ref, {"requires_rescan": True})
            if updates:
                transaction.update(ref, updates)
            return room_id, mask, {**snapshot.to_dict(), **updates}, bool(updates)

        room_id, control_mask, room, changed = sync(FIRESTORE.transaction())
        if changed:
            invalidate_fs_room_cache()
    else:
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Không tìm thấy booking")
            room_id = row["room_id"]
            control_mask, changes = changes_for(dict(row))
            row = c.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Không tìm thấy phòng")
            if data.require_rescan:
                c.execute("UPDATE bookings SET requires_rescan=1 WHERE id=?", (booking_id,))
            if changes:
                assignments = ", ".join(f"{col}=?" for col in changes)
                c.execute(f"UPDATE rooms SET {assignments} WHERE id=?", (*changes.values(), room_id))
            room = {**dict(row), **changes}
            c.commit()
    state_mask = (
        (1 if room.get("light_on") else 0)
        | (2 if room.get("fan_on") else 0)
        | (4 if room.get("speaker_on") else 0)
    )
    return {"ok": True, "room_id": room_id, "control_mask": control_mask, "state_mask": state_mask & control_mask}


@app.get("/api/qr/image")
def qr_image(token: str):
    import qrcode
    image = qrcode.make(token, box_size=24)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    stream.seek(0)
    return StreamingResponse(stream, media_type="image/png")


@app.post("/api/iot/telemetry")
def telemetry(data: TelemetryIn, x_device_key: Optional[str] = Header(default=None)):
    expected_key = os.getenv("IOT_DEVICE_KEY", "").strip()
    if not expected_key:
        raise HTTPException(503, "Backend chưa cấu hình IOT_DEVICE_KEY")
    if not x_device_key or not hmac.compare_digest(x_device_key.encode(), expected_key.encode()):
        raise HTTPException(401, "Thiết bị chưa được xác thực")
    return record_telemetry(data, actor="http-controller")


def record_telemetry(data: TelemetryIn, *, actor: str):
    if FIRESTORE is not None:
        room = fs_room(data.room_id)
        if not room:
            raise HTTPException(404, "Không tìm thấy phòng")
        devices = data.devices or {"lamp": data.occupied, "fan": data.occupied, "speaker": data.occupied}
        updates = {"online": data.online, "occupied": data.occupied}
        updates["last_seen"] = stamp(now())
        for device, state in devices.items():
            column = DEVICE_COLUMNS.get(device)
            if not column:
                raise HTTPException(400, "Thiết bị hợp lệ: lamp, fan, speaker")
            updates[column] = state
        fs_update_room(data.room_id, updates)
        changed_devices = {
            device: bool(state) for device, state in devices.items()
            if device in DEVICE_COLUMNS and bool(room.get(DEVICE_COLUMNS[device], False)) != bool(state)
        }
        if changed_devices:
            fs_write_device_logs(data.room_id, changed_devices, "STATE_CHANGED")
        if changed_devices or bool(room.get("online", True)) != data.online or bool(room.get("occupied", False)) != data.occupied:
            fs_add_audit(actor, "TELEMETRY", "room=%s; occupied=%s; online=%s; devices=%s" % (data.room_id, data.occupied, data.online, json.dumps(devices)))
        if not data.occupied:
            for booking in fs_bookings(room_id=data.room_id):
                if booking.get("status") == "CHECKED_IN" and booking.get("end", "") <= stamp(now()):
                    FIRESTORE.collection("bookings").document(booking["id"]).update({"status": "COMPLETED"})
        return {"ok": True, "room_id": data.room_id, "online": data.online, "occupied": data.occupied, "devices": devices, "transport": "http-simulation"}
    with db() as c:
        room = c.execute("SELECT id FROM rooms WHERE id=?", (data.room_id,)).fetchone()
        if not room:
            raise HTTPException(404, "Không tìm thấy phòng")
        devices = data.devices or {"lamp": data.occupied, "fan": data.occupied, "speaker": data.occupied}
        assignments = ["online=?", "occupied=?", "last_seen=?"]
        values = [int(data.online), int(data.occupied), stamp(now())]
        for device, state in devices.items():
            column = DEVICE_COLUMNS.get(device)
            if not column:
                raise HTTPException(400, "Thiết bị hợp lệ: lamp, fan, speaker")
            assignments.append(column + "=?")
            values.append(int(state))
        values.append(data.room_id)
        c.execute("UPDATE rooms SET " + ",".join(assignments) + " WHERE id=?", values)
        audit(c, actor, "TELEMETRY", f"room={data.room_id}; occupied={data.occupied}; online={data.online}; devices={json.dumps(devices)}")
        if not data.occupied:
            c.execute("UPDATE bookings SET status='COMPLETED' WHERE room_id=? AND status='CHECKED_IN' AND end<=?", (data.room_id, stamp(now())))
        return {"ok": True, "room_id": data.room_id, "online": data.online, "occupied": data.occupied, "devices": devices, "transport": "http-simulation"}


@app.post("/api/admin/rooms/{room_id}/devices")
def command_devices(room_id: int, data: DeviceCommandIn, identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    return send_device_command(room_id, data, identity["user_id"], "ADMIN_COMMAND")


def remote_booking(booking_id: str, identity: dict[str, str]):
    booking = get_booking(booking_id, identity)
    if booking["user_id"] != identity["user_id"]:
        raise HTTPException(403, "Remote chỉ dành cho người đặt phòng")
    if booking["status"] != "CHECKED_IN" or not (parse_dt(booking["start"]) <= now() < parse_dt(booking["end"])):
        raise HTTPException(409, "Remote chỉ hoạt động sau check-in và trong giờ thuê")
    if booking.get("requires_rescan"):
        raise HTTPException(409, "Phòng đã trống, vui lòng quét lại QR")
    mask = booking_control_mask(booking)
    permitted = [key for bit, key in enumerate(("lamp", "fan", "speaker")) if mask & (1 << bit)]
    return booking["room_id"], permitted


@app.get("/api/bookings/{booking_id}/remote")
def remote_state(booking_id: str, identity: dict[str, str] = Depends(current_user)):
    room_id, permitted = remote_booking(booking_id, identity)
    if FIRESTORE is not None:
        room = fs_room(room_id)
    else:
        with db() as c:
            room = c.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
    if not room:
        raise HTTPException(404, "Không tìm thấy phòng")
    return {"room": room["name"], "devices": {key: bool(room[DEVICE_COLUMNS[key]]) for key in permitted}}


@app.post("/api/bookings/{booking_id}/remote")
def remote_command(booking_id: str, data: DeviceCommandIn, identity: dict[str, str] = Depends(current_user)):
    room_id, permitted = remote_booking(booking_id, identity)
    if set(data.devices) - set(permitted):
        raise HTTPException(403, "Tiện ích này chưa được đặt")
    return send_device_command(room_id, data, identity["user_id"], "BOOKING_REMOTE", booking_id)


@app.post("/api/rooms/{room_id}/remote")
def room_remote_command(room_id: int, data: DeviceCommandIn, identity: dict[str, str] = Depends(current_user)):
    user_id = identity["user_id"]
    if FIRESTORE is not None:
        bookings = fs_bookings(room_id=room_id, user_id=user_id, statuses=("CHECKED_IN", "CONFIRMED"))
    else:
        with db() as c:
            bookings = c.execute(
                "SELECT id, start, end, status FROM bookings WHERE room_id=? AND user_id=? "
                "AND status IN ('CHECKED_IN','CONFIRMED')", (room_id, user_id)
            ).fetchall()
    current = now()
    for booking in bookings:
        if booking["status"] == "CHECKED_IN" and parse_dt(booking["start"]) <= current < parse_dt(booking["end"]):
            return remote_command(booking["id"], data, identity)
    if any(parse_dt(b["start"]) <= current < parse_dt(b["end"]) for b in bookings):
        raise HTTPException(403, "Bạn cần check-in phòng này trước khi điều khiển thiết bị.")
    if any(current < parse_dt(b["start"]) for b in bookings):
        raise HTTPException(403, "Chưa đến giờ thuê phòng này.")
    raise HTTPException(403, "Bạn không có lượt thuê phòng này trong khung giờ hiện tại.")


def send_device_command(room_id: int, data: DeviceCommandIn, actor: str, event_type: str, booking_id: Optional[str] = None):
    def check_remote_access(row):
        if not row or row["status"] != "CHECKED_IN" or row.get("requires_rescan") or now() >= parse_dt(row["end"]):
            raise HTTPException(409, "Hãy kiểm tra giờ thuê và quét lại QR")

    if not data.devices or set(data.devices) - set(DEVICE_COLUMNS):
        raise HTTPException(400, "Thiết bị hợp lệ: lamp, fan, speaker")
    if FIRESTORE is not None:
        room = fs_room(room_id)
        if not room:
            raise HTTPException(404, "Không tìm thấy phòng")
        for device in data.devices:
            if not room.get("device_config", {}).get(device, {}).get("enabled", True):
                raise HTTPException(409, "Thiết bị %s đang bị Admin vô hiệu hóa" % device)
    else:
        with db() as c:
            if not c.execute("SELECT id FROM rooms WHERE id=?", (room_id,)).fetchone():
                raise HTTPException(404, "Không tìm thấy phòng")
            placeholders = ",".join("?" for _ in data.devices)
            disabled = c.execute("SELECT device FROM devices WHERE room_id=? AND device IN (%s) AND enabled=0" % placeholders, (room_id, *data.devices)).fetchall()
            if disabled:
                raise HTTPException(409, "Thiết bị %s đang bị Admin vô hiệu hóa" % disabled[0]["device"])
    if FIRESTORE is not None:
        if not fs_room(room_id):
            raise HTTPException(404, "Không tìm thấy phòng")
        # Persist the requested state for HTTP-polling controllers as well as MQTT.
        changes = {DEVICE_COLUMNS[key]: value for key, value in data.devices.items()}
        if booking_id:
            @firestore.transactional
            def update_remote(transaction):
                ref = FIRESTORE.collection("bookings").document(booking_id)
                snapshot = fs_transaction_get_one(transaction, ref)
                check_remote_access(snapshot.to_dict() if snapshot and snapshot.exists else None)
                transaction.update(FIRESTORE.collection("rooms").document(str(room_id)), changes)
            update_remote(FIRESTORE.transaction())
            invalidate_fs_room_cache()
        else:
            fs_update_room(room_id, changes)
        transport = publish_room_command(room_id, data.devices)
        fs_write_device_logs(room_id, data.devices, event_type)
        fs_add_audit(actor, "DEVICE_COMMAND", "room=%s; %s" % (room_id, json.dumps(data.devices)))
        return {"ok": True, "room_id": room_id, "devices": data.devices, **transport}
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if booking_id:
            row = c.execute("SELECT status, requires_rescan, end FROM bookings WHERE id=?", (booking_id,)).fetchone()
            check_remote_access(dict(row) if row else None)
        if not c.execute("SELECT id FROM rooms WHERE id=?", (room_id,)).fetchone():
            raise HTTPException(404, "Không tìm thấy phòng")
        assignments = [DEVICE_COLUMNS[key] + "=?" for key in data.devices]
        c.execute("UPDATE rooms SET " + ",".join(assignments) + " WHERE id=?", (*[int(v) for v in data.devices.values()], room_id))
        audit(c, actor, "DEVICE_COMMAND", "room=%s; %s" % (room_id, json.dumps(data.devices)))
        c.commit()
    transport = publish_room_command(room_id, data.devices)
    return {"ok": True, "room_id": room_id, "devices": data.devices, **transport}


GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
VIETNAMESE_PEOPLE_NUMBERS = {
    "một": 1, "hai": 2, "ba": 3, "bốn": 4, "năm": 5,
    "sáu": 6, "bảy": 7, "tám": 8, "chín": 9, "mười": 10,
    "mười một": 11, "mười hai": 12, "mười ba": 13, "mười bốn": 14,
    "mười lăm": 15, "mười sáu": 16, "mười bảy": 17, "mười tám": 18,
    "mười chín": 19, "hai mươi": 20,
}
VIETNAMESE_PEOPLE_PATTERN = re.compile(
    r"\b(" + "|".join(sorted(VIETNAMESE_PEOPLE_NUMBERS, key=len, reverse=True))
    + r")\s+(người|nguoi|thành viên|thanh vien)\b"
)
INLINE_HOUR_DURATION = re.compile(
    r"(?:[,;]\s*|\b(?:trong|dùng|thuê)\s+)(\d{1,2})\s*h\b"
    r"(?=\s*(?:[,.;!?]|$))"
)
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


def groq_chat_reply(message: str, identity: dict[str, str], session_id: str) -> Optional[str]:
    """Generate free-form replies for messages not handled by local rules."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    cache_key = identity["user_id"] + ":" + hashlib.sha256(session_id.encode()).hexdigest()
    history = AI_CHAT.setdefault(cache_key, [])
    if len(history) > 16:
        del history[:-16]
    reply_language = "English" if CHAT_REPLY_LANGUAGE.get() == "en" else "Vietnamese"
    system_prompt = (
        f"You are the Smart Study Room assistant. Reply in {reply_language}, including for short or informal messages. "
        "Keep answers direct, natural, and concise. You may answer questions beyond canned patterns, but never invent room prices, availability, bookings, or system policies. "
        "The application handles room lookup, prices, booking, cancellation, and booking steps using live data; never claim that you created or cancelled a booking. "
        "If a question requires private system data that was not provided, say so and direct the user to the relevant page feature. "
        "For questions outside room booking, you may answer with general knowledge and state when you are uncertain."
    )
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": message[:2000]}],
        "max_completion_tokens": 400,
    }
    request = urllib.request.Request(
        GROQ_CHAT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            # urllib's default Python-urllib user agent can be rejected by
            # upstream bot checks; identify this API client explicitly.
            "User-Agent": "SmartStudyRoom/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read().decode("utf-8"))
    choices = result.get("choices") or []
    content = choices[0].get("message", {}).get("content") if choices else None
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        return None
    answer = content.strip()
    history.extend([{"role": "user", "content": message[:2000]}, {"role": "assistant", "content": answer}])
    if len(history) > 16:
        del history[:-16]
    return answer


def groq_translate_chat_reply(user_message: str, reply: str, target_language: str = "English") -> Optional[str]:
    """Translate a local canned response into the language used by the user."""
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {
                "role": "system",
                "content": (
                    f"Translate the assistant reply into {target_language}. The target language is explicit; "
                    "do not infer it from short replies, numbers, dates, or time expressions. "
                    "Translate only; do not answer the user or add information. Preserve every number, date, time, price, "
                    "booking ID, room code, and proper name exactly. Output only the translated reply."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"user_message": user_message[:1000], "assistant_reply": reply[:2500]}, ensure_ascii=False),
            },
        ],
        "temperature": 0,
        "max_completion_tokens": 700,
    }
    request = urllib.request.Request(
        GROQ_CHAT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "SmartStudyRoom/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read().decode("utf-8"))
    choices = result.get("choices") or []
    content = choices[0].get("message", {}).get("content") if choices else None
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content.strip() if isinstance(content, str) and content.strip() else None


def groq_parse_booking_request(message: str, rooms: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Use Groq to translate a natural-language booking request into slots only.

    Availability, pricing, confirmation, and booking creation stay in local code.
    """
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    today = now().astimezone(VN_TZ).date().isoformat()
    room_context = [
        {"name": room.get("name"), "capacity": room.get("capacity"), "amenities": room.get("amenities", [])}
        for room in rooms
    ]
    prompt = (
        "Extract a user's room-booking request from any language. Return exactly one JSON object and no markdown. "
        "Use these keys: intent (book_room or other), people (integer or null), date (YYYY-MM-DD string or null), "
        "start_time and end_time (HH:MM strings or null), duration_minutes (integer or null), "
        "amenities (array of canonical names), and room_name (string or null). Example: "
        "{\"intent\":\"book_room\",\"people\":2,\"date\":\"2026-10-09\",\"start_time\":\"14:00\","
        "\"end_time\":\"16:00\",\"duration_minutes\":120,\"amenities\":[\"Quạt\",\"Đèn\"],\"room_name\":null}. "
        "Canonical amenities are the exact Vietnamese labels in room data; map light/lamp to Đèn, fan to Quạt, speaker to Loa. "
        "Resolve relative dates using today's local date " + today + ". 'This Friday' means the upcoming Friday (today if today is Friday); "
        "'next Friday' means the Friday of the following week. Convert 2pm to 14:00. "
        "Do not invent omitted booking details; use null. This is extraction only: never claim availability, price, confirmation, or booking creation. "
        "Room catalog: " + json.dumps(room_context, ensure_ascii=False)
    )
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": message[:2000]},
        ],
        "temperature": 0,
        # Leave room for GPT-OSS reasoning plus the small JSON result.
        "max_completion_tokens": 1024,
        # JSON Object Mode avoids provider-specific JSON Schema validation quirks;
        # the application validates every extracted field before using it.
        "response_format": {"type": "json_object"},
    }
    if GROQ_MODEL.startswith("openai/gpt-oss-"):
        payload["reasoning_format"] = "hidden"
        payload["reasoning_effort"] = "low"
    request = urllib.request.Request(
        GROQ_CHAT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "SmartStudyRoom/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read().decode("utf-8"))
    choices = result.get("choices") or []
    content = choices[0].get("message", {}).get("content") if choices else None
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    if not isinstance(content, str):
        return None
    content = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", content.strip(), flags=re.I)
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", content, re.S)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _logged_chat_reply(payload: dict, source: str = "local", *, localized: bool = False) -> dict:
    model = f" model={GROQ_MODEL}" if source == "groq" else ""
    print(f"CHAT_REPLY source={source}{model}", flush=True)
    user_message = CHAT_REQUEST_MESSAGE.get()
    if source != "groq" and not localized and isinstance(payload.get("reply"), str) and CHAT_REPLY_LANGUAGE.get() == "en":
        reply = payload["reply"]
        english_fallbacks = {
            "Chào bạn! 👋 Mình có thể giới thiệu phòng, báo giá hoặc giúp bạn tìm phòng phù hợp. Bạn muốn xem dịch vụ, loại phòng, bảng giá hay bắt đầu đặt phòng?": "Hi! 👋 I can introduce the rooms, share prices, or help you find a suitable room. Would you like to see the services, room types, prices, or start a booking?",
            "Rất vui được hỗ trợ bạn! Nếu cần, mình có thể xem loại phòng, giá hoặc tìm phòng còn trống.": "You're welcome! I can show room types and prices or find an available room whenever you need.",
            "Bạn cần phòng cho bao nhiêu người?": "How many people do you need the room for?",
            "Bạn muốn đặt phòng ngày nào? Hãy ghi ngày/tháng/năm hoặc nói hôm nay/ngày mai.": "Which date would you like to book? Please enter day/month/year or say today or tomorrow.",
            "Bạn muốn bắt đầu lúc mấy giờ? Ví dụ 14:30.": "What time would you like to start? For example, 2:30pm.",
            "Bạn muốn sử dụng phòng trong bao lâu? Chọn 1–2 phút để test hoặc các mức nguyên tiếng.": "How long would you like to use the room? Choose 1–2 minutes for testing or a whole number of hours.",
        }
        try:
            translated = english_fallbacks.get(reply) or groq_translate_chat_reply(user_message or "", reply, "English")
            if translated:
                payload["reply"] = translated
                if reply not in english_fallbacks:
                    print("CHAT_TRANSLATION source=groq target=en", flush=True)
        except Exception as exc:
            detail = ""
            if hasattr(exc, "read"):
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
            print("Groq translation unavailable (%s): %s%s" % (
                type(exc).__name__, str(exc), ("; response=" + detail) if detail else ""
            ), flush=True)
    CHAT_REQUEST_MESSAGE.set(None)
    CHAT_REPLY_LANGUAGE.set("vi")
    return payload


@app.post("/api/chat")
def chat(data: ChatIn, identity: dict[str, str] = Depends(current_user)):
    message = data.message.strip()
    CHAT_REQUEST_MESSAGE.set(message)
    state = CHAT.setdefault(identity["user_id"] + ":" + data.session_id, {})
    booking_policy = get_booking_policy()
    slang = {"dc": "được", "đc": "được", "duoc": "được", "ko": "không", "k": "không",
             "kh": "không", "hok": "không", "khong": "không", "r": "rồi", "ng": "người"}
    normalized = re.sub(
        r"\b(?:" + "|".join(slang) + r")\b|(?<=\d)ng\b",
        lambda match: slang[match.group()],
        message.strip().casefold(),
    )
    normalized = VIETNAMESE_PEOPLE_PATTERN.sub(
        lambda match: f"{VIETNAMESE_PEOPLE_NUMBERS[match.group(1)]} {match.group(2)}",
        normalized,
    )
    short_reply = normalized.strip(" .!?,;")
    vietnamese_signal = bool(
        re.search(r"[ăâđêôơưàáảãạằắẳẵặầấẩẫậèéẻẽẹềếểễệìíỉĩịòóỏõọồốổỗộờớởỡợùúủũụừứửựỳýỷỹỵ]", normalized)
        or re.search(r"\b(xin|chao|ban|minh|toi|phong|dat|can|muon|ngay|gio|quat|den|loa|nguoi|hom|mai|tien|ich)\b", normalized)
    )
    english_signal = bool(re.search(r"\b(?:i|want|need|room|rooms|people|person|guest|fan|light|lamp|speaker|today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|recommend|suggest|which|what|who|how|why|please|book|thanks|hello|hi|others|alternative|alternatives|four|one|two|three|five|six|seven|eight|nine|ten)\b", normalized))
    if vietnamese_signal:
        state["language"] = "vi"
    elif english_signal:
        state["language"] = "en"
    elif not state.get("language"):
        state["language"] = "vi"
    CHAT_REPLY_LANGUAGE.set(state.get("language", "vi"))
    english = state["language"] == "en"
    active_flow = bool(state.get("local_booking_flow"))
    alternative_request = bool(re.search(
        r"\b(?:(?:phòng|phong|lựa chọn|lua chon|phương án|option)(?: nào| nao)? (?:khác|khac)|"
        r"(?:thêm|them) (?:phòng|phong|option|lựa chọn)|còn phòng nào|khác nữa|"
        r"other (?:rooms?|options?)|more (?:rooms?|options?)|alternatives?|show me more|something else|anything else)\b",
        normalized,
    )) or (active_flow and short_reply in {"khác", "khac", "thêm", "them", "others"})
    recommendation_request = bool(re.search(
        r"\b(?:recommend(?:ed|ation)?|suggest|best room|which room|which one|what room|"
        r"phòng nào.*(?:nên|hợp|tối ưu|rẻ|tốt)|phong nao.*(?:toi uu|re|tot)|"
        r"gợi ý.*phòng|đề xuất.*phòng|tối ưu nhất|rẻ nhất)\b",
        normalized,
    ))
    accept_room = short_reply in {
        "ok", "okay", "được", "được rồi", "được nhé", "dạ", "vâng", "ừ", "yes", "chọn phòng đó",
        "lấy phòng đó", "phòng đó", "chốt phòng đó", "that one", "this one", "sounds good",
    }
    english_numbers = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
        "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
        "nineteen": 19, "twenty": 20,
    }
    bare_english_people = re.fullmatch(
        r"\s*(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)(?:\s+(?:people|persons|guests))?\s*",
        normalized,
    )
    english_number_value = english_numbers.get(bare_english_people.group(1)) if bare_english_people else None
    # Accept common chat spellings: 8am, 8 am, 8a.m, 8 a.m., and ranges.
    # Users often type these without spaces or with periods on mobile keyboards.
    english_period = r"(?:a\s*\.?\s*m\.?|p\s*\.?\s*m\.?)"
    english_time_range = re.search(
        rf"\b(?:from\s*)?(?P<sh>\d{{1,2}})(?::(?P<sm>\d{{2}}))?\s*(?P<sp>{english_period})\s*(?:to|[-–])\s*(?P<eh>\d{{1,2}})(?::(?P<em>\d{{2}}))?\s*(?P<ep>{english_period})(?!\w)",
        normalized,
    )
    english_single_time = re.search(
        rf"\b(?P<h>\d{{1,2}})(?::(?P<m>\d{{2}}))?\s*(?P<p>{english_period})(?!\w)", normalized
    )
    duration_pattern = re.compile(
        r"\b(?:(\d+(?:[.,]\d+)?)\s*(?:tiếng|tieng|giờ|hours?|hrs?)\b"
        r"(?:\s*(?:(?:và|and)\s*)?(\d+)\s*(?:phút|phut|minutes?|mins?|min|p)\b)?"
        r"|(\d+)\s*(?:phút|phut|minutes?|mins?|min|p)\b)"
    )
    duration_match = duration_pattern.search(normalized)

    def normalize_english_period(value: str) -> str:
        return "pm" if value.casefold().startswith("p") else "am"
    time_range_pattern = re.compile(
        r"(?<![\w/:-])(?P<range_prefix>(?:từ|tu|from)\s*)?"
        r"(?P<from_hour>\d{1,2})\s*(?:(?P<from_unit>h|:|giờ|gio)\s*(?P<from_min>\d{1,2})?)?"
        r"\s*(?P<from_period>sáng|trưa|chiều|tối)?\s*"
        r"(?P<range_separator>đến|tới|den|toi|to|[-–—])\s*"
        r"(?P<to_hour>\d{1,2})\s*(?:(?P<to_unit>h|:|giờ|gio)\s*(?P<to_min>\d{1,2})?)?"
        r"\s*(?P<to_period>sáng|trưa|chiều|tối)?(?![\w/:-])",
    )
    time_range_match = next((
        match for match in time_range_pattern.finditer(normalized)
        if match.group("range_prefix")
        or match.group("from_unit") or match.group("to_unit")
        or match.group("from_period") or match.group("to_period")
        or match.group("range_separator") in ("đến", "tới", "den", "toi", "to")
    ), None)
    # Short greetings and acknowledgements are fixed UI copy: answer locally, without an AI call.
    if re.fullmatch(r"\s*(xin chào|chào(?: bạn| ad)?|hello|hi|hey)[!.\s]*", normalized):
        return _logged_chat_reply({"reply": "Chào bạn! 👋 Mình có thể giới thiệu phòng, báo giá hoặc giúp bạn tìm phòng phù hợp. Bạn muốn xem dịch vụ, loại phòng, bảng giá hay bắt đầu đặt phòng?"})
    if re.fullmatch(r"\s*(cảm ơn|cam on|cảm ơn nhé|thanks|thank you)[!.\s]*", normalized):
        return _logged_chat_reply({"reply": "Rất vui được hỗ trợ bạn! Nếu cần, mình có thể xem loại phòng, giá hoặc tìm phòng còn trống."})
    if re.fullmatch(r"\s*(tìm phòng phù hợp|tìm phòng|bắt đầu đặt phòng)[!.\s]*", normalized):
        state["local_booking_flow"] = True
        return _logged_chat_reply({"reply": "Mình sẽ tìm phòng phù hợp cho bạn. Trước tiên, bạn cần phòng cho bao nhiêu người? Sau đó cho mình ngày, giờ bắt đầu và thời lượng." , "needs": ["people", "date", "time", "duration"]})
    # Carry room type and amenity preferences across turns just like the other booking slots.
    available_rooms = fs_rooms() if FIRESTORE is not None else None
    if available_rooms is None:
        with db() as c:
            available_rooms = [sqlite_room(row) for row in c.execute("SELECT * FROM rooms").fetchall()]
    amenity_aliases = {
        "Đèn": ("đèn", "den", "lamp", "light", "lights"), "Quạt": ("quạt", "quat", "fan", "fans"),
        "Loa": ("loa", "speaker", "speakers"),
    }
    requested_amenities = set(state.get("amenities", []))
    mentioned_amenities = set()
    excluded_amenities = set()
    for amenity, aliases in amenity_aliases.items():
        for match in re.finditer(r"\b(?:" + "|".join(map(re.escape, aliases)) + r")\b", normalized):
            negated = re.search(
                r"\b(?:không|khong|bỏ|bo|no|without)\s+"
                r"(?:(?:cần|can|dùng|dung|lấy|lay|chọn|chon|thêm|them|có|co|want|need)\s+)*$",
                normalized[:match.start()],
            )
            if negated:
                excluded_amenities.add(amenity)
            else:
                mentioned_amenities.add(amenity)
    recognized_amenity = bool(mentioned_amenities or excluded_amenities)
    if mentioned_amenities and re.search(r"\b(?:chỉ|chi|thôi|thoi|only)\b", normalized):
        requested_amenities = mentioned_amenities.copy()
    else:
        requested_amenities.update(mentioned_amenities)
    requested_amenities.difference_update(excluded_amenities)
    if recognized_amenity:
        state["amenities"] = sorted(requested_amenities)
    skip_amenities = bool(re.fullmatch(
        r"(?:none|no|skip|neither|no amenities|không(?: (?:cần|can|dùng|dung))?"
        r"(?: (?:tiện ích(?: gì)?|gì))?|bỏ qua|bo qua)(?: (?:nhé|nha|ạ|thanks))?",
        short_reply,
    ))
    room_aliases = {"lab": ("lab", "phòng thí nghiệm"), "thảo luận": ("thảo luận", "thao luan"),
                    "nhóm": ("phòng nhóm", "phòng cho nhóm"), "học": ("phòng học",)}
    room_filter = state.get("room_filter")
    previous_room_id = state.get("room_id") or state.get("recommended_room_id")
    code_match = re.search(r"\b([a-z]\d{3})\b", normalized)
    detected_filter = code_match.group(1).upper() if code_match else None
    if not detected_filter:
        selection = re.sub(r"^(?:chọn|lấy|choose|pick)\s+", "", short_reply)
        matched = next((room for room in available_rooms if room["name"].casefold() == selection), None)
        if matched:
            detected_filter = matched["name"]
    if not detected_filter:
        for key, aliases in room_aliases.items():
            if any(alias in normalized for alias in aliases):
                detected_filter = key
                break
    if not detected_filter:
        # Map casual English room labels such as "study room A" to a real
        # room code in the database (for example A101); never invent rooms.
        casual_room = re.search(r"\b(?:study|group|meeting|lab)\s+room\s+([a-d])\b|\broom\s+([a-d])\b", normalized)
        if casual_room:
            letter = next(group for group in casual_room.groups() if group)
            matched = next((room for room in available_rooms if re.search(r"\b" + re.escape(letter) + r"\d{3}\b", room.get("name", ""), re.I)), None)
            if matched:
                detected_filter = matched["name"]
    if not detected_filter and accept_room and not room_filter and not alternative_request:
        suggested = next(
            (room for room in available_rooms if room["id"] == state.get("offered_room_id")),
            None,
        )
        if suggested:
            detected_filter = suggested["name"]
    if active_flow and (alternative_request or recommendation_request) and not detected_filter:
        for key in ("room_filter", "room_id", "pending_confirm", "awaiting_amenities", "amenities_step_done"):
            state.pop(key, None)
        room_filter = None
    if detected_filter:
        if room_filter and detected_filter.casefold() not in room_filter.casefold():
            for key in ("pending_confirm", "awaiting_amenities", "amenities_step_done"):
                state.pop(key, None)
        room_filter = detected_filter
        state["room_filter"] = room_filter
    if state.get("awaiting_amenities") and (skip_amenities or recognized_amenity):
        if skip_amenities:
            state.pop("amenities", None)
        state.pop("awaiting_amenities", None)
        state["amenities_step_done"] = True

    # Default Vietnamese booking patterns below continue to use deterministic
    # local parsing. Send less structured / natural-language room requests to
    # Groq for slot extraction, then keep availability and confirmation local.
    natural_booking_hint = bool(
        re.search(r"\b(?:i\s+)?(?:want|need|book|reserve|find|get|looking\s+for)\b.{0,120}\broom\b", normalized)
        or re.search(r"\b(?:could\s+you\s+)?(?:find|book|reserve)\b.{0,120}\broom\b", normalized)
        or re.search(r"\broom\b.{0,100}\b(?:for\s+\w+\s+(?:people|persons|guests)|from\s+\d|this\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b", normalized)
        or re.search(r"\b(?:mình|tôi|em|anh|chị)?\s*(?:muốn|cần|đặt|tìm|thuê)\b.{0,120}\bphòng\b", normalized)
    )
    people_match = re.search(
        r"\b(\d{1,2})\s*(?:người|nguoi|thành viên|thanh vien|pax|people|persons?|guests?)\b",
        normalized,
    )
    simple_booking_request = bool(re.fullmatch(
        r"(?:(?:t|mình|tôi|em)\s+)?(?:(?:muốn|cần)\s+)?(?:đặt|tìm|thuê)\s+(?:một\s+|1\s+)?phòng"
        r"(?:\s+(?:cho\s+)?\d{1,2}\s*(?:người|nguoi))?"
        r"|(?:i\s+(?:want|need)\s+to\s+)?(?:book|find|reserve)\s+(?:a\s+|one\s+|1\s+)?room"
        r"(?:\s+for\s+\d{1,2}\s+(?:people|persons?|guests?))?",
        short_reply,
    ))
    if simple_booking_request:
        state["local_booking_flow"] = True
    groq_booking_slots = None
    if natural_booking_hint and not simple_booking_request and not alternative_request and not recommendation_request:
        # Keep the deterministic multi-turn booking flow active even if Groq's
        # extractor misses the intent on the opening message. Later replies
        # such as "four", "21/10", or "2pm to 4pm" are booking slots, not new
        # free-form questions for the general chat model.
        state["local_booking_flow"] = True
        try:
            groq_booking_slots = groq_parse_booking_request(message, available_rooms)
        except Exception as exc:
            detail = ""
            if hasattr(exc, "read"):
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
            print("Groq booking parser unavailable (%s): %s%s" % (
                type(exc).__name__, str(exc), ("; response=" + detail) if detail else ""
            ), flush=True)
        if isinstance(groq_booking_slots, dict) and str(groq_booking_slots.get("intent", "")).casefold() == "book_room":
            state["local_booking_flow"] = True
            people_value = groq_booking_slots.get("people")
            if isinstance(people_value, int) and not isinstance(people_value, bool) and 1 <= people_value <= 100:
                state["people"] = people_value
            date_value = groq_booking_slots.get("date")
            # Relative weekdays are deterministic; never let an LLM turn Friday
            # into a calendar date with the wrong weekday.
            weekday_names = {
                "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                "friday": 4, "saturday": 5, "sunday": 6,
            }
            explicit_date_in_message = bool(
                re.search(r"\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b", normalized)
                or re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]20\d{2}\b", normalized)
            )
            english_weekday = re.search(
                r"\b(?:(this|next)\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
                normalized,
            )
            if english_weekday and not explicit_date_in_message:
                local_today_for_weekday = now().astimezone(VN_TZ).date()
                target_weekday = weekday_names[english_weekday.group(2)]
                weekday_offset = (target_weekday - local_today_for_weekday.weekday()) % 7
                if english_weekday.group(1) == "next":
                    weekday_offset += 7
                date_value = (local_today_for_weekday + timedelta(days=weekday_offset)).isoformat()
            if isinstance(date_value, str):
                try:
                    state["date"] = date.fromisoformat(date_value).isoformat()
                except ValueError:
                    pass
            start_value = groq_booking_slots.get("start_time")
            end_value = groq_booking_slots.get("end_time")
            time_pattern = r"^(?:[01]?\d|2[0-3]):[0-5]\d$"
            if isinstance(start_value, str) and re.fullmatch(time_pattern, start_value):
                state["time"] = start_value.zfill(5)
                start_minutes = int(start_value.split(":")[0]) * 60 + int(start_value.split(":")[1])
                duration_value = groq_booking_slots.get("duration_minutes")
                if isinstance(end_value, str) and re.fullmatch(time_pattern, end_value):
                    end_minutes = int(end_value.split(":")[0]) * 60 + int(end_value.split(":")[1])
                    if end_minutes <= start_minutes:
                        end_minutes += 24 * 60
                    duration_value = end_minutes - start_minutes
                if isinstance(duration_value, int) and not isinstance(duration_value, bool) and duration_value in booking_policy["allowed_durations_minutes"]:
                    state["duration_minutes"] = duration_value
                elif isinstance(duration_value, int) and not isinstance(duration_value, bool):
                    state.pop("duration_minutes", None)
            aliases_to_names = {
                "đèn": "Đèn", "den": "Đèn", "lamp": "Đèn", "light": "Đèn", "lights": "Đèn",
                "quạt": "Quạt", "quat": "Quạt", "fan": "Quạt", "fans": "Quạt",
                "loa": "Loa", "speaker": "Loa", "speakers": "Loa",
            }
            ai_amenities = groq_booking_slots.get("amenities")
            if isinstance(ai_amenities, list):
                for value in ai_amenities:
                    if isinstance(value, str) and value.casefold() in aliases_to_names and aliases_to_names[value.casefold()] not in excluded_amenities:
                        requested_amenities.add(aliases_to_names[value.casefold()])
                if requested_amenities:
                    state["amenities"] = sorted(requested_amenities)
            # Let the local parser detect an explicitly mentioned room code/name.
            # Never let Groq choose a room on the user's behalf before they see options.
            print("CHAT_PARSE source=groq intent=book_room model=%s" % GROQ_MODEL, flush=True)

    if re.search(r"(trạng thái|tình trạng).*(booking|đặt phòng)|booking.*(của tôi|nào|trạng thái)|đặt phòng của tôi", normalized):
        state.pop("pending_confirm", None)
        items = fs_bookings(user_id=identity["user_id"]) if FIRESTORE is not None else list_bookings(identity)
        items = sorted(items, key=lambda booking: booking.get("created_vn", booking.get("created", "")), reverse=True)[:5]
        if not items:
            return _logged_chat_reply({"reply": "Bạn chưa có booking nào."})
        lines = ["• #%s · phòng %s · %s · %s" % (b["id"][:8], b["room_id"], b["status"], parse_dt(b["start"]).astimezone(VN_TZ).strftime("%d/%m %H:%M")) for b in items]
        return _logged_chat_reply({"reply": "Booking gần đây của bạn:\n" + "\n".join(lines)})
    if re.search(r"(hủy|huy).*(booking|đặt phòng|phòng)|((booking|đặt phòng).*(hủy|huy))", normalized):
        state.pop("pending_confirm", None)
        items = fs_bookings(user_id=identity["user_id"], statuses=("CONFIRMED",)) if FIRESTORE is not None else [b for b in list_bookings(identity) if b.get("status") == "CONFIRMED"]
        short_id = re.search(r"\b([0-9a-f]{8})\b", normalized)
        if short_id:
            items = [b for b in items if b["id"].startswith(short_id.group(1))]
        if len(items) == 1:
            try:
                cancel_booking(items[0]["id"], identity)
                return _logged_chat_reply({"reply": "Đã hủy booking #%s." % items[0]["id"][:8]})
            except HTTPException as exc:
                return _logged_chat_reply({"reply": "Mình chưa thể hủy booking: " + str(exc.detail)})
        if items:
            return _logged_chat_reply({"reply": "Bạn có nhiều booking chưa check-in. Hãy gửi 8 ký tự đầu của mã booking muốn hủy:\n" + "\n".join("• #%s · phòng %s · %s" % (b["id"][:8], b["room_id"], parse_dt(b["start"]).astimezone(VN_TZ).strftime("%d/%m %H:%M")) for b in items[:6])})
        return _logged_chat_reply({"reply": "Hiện không có booking CONFIRMED nào để hủy."})
    if re.search(r"(dịch vụ|bạn.*giúp.*gì|bạn làm được gì|có thể giúp|có những chức năng gì|cách đặt|check.?in.*qr)", normalized):
        state.pop("pending_confirm", None)
        return _logged_chat_reply({"reply": "Mình có thể giúp bạn:\n• Giới thiệu phòng, tiện nghi và giá hiện tại.\n• Tìm phòng còn trống theo số người, ngày, giờ và thời lượng.\n• Tạo booking và cấp QR check-in.\n• Điều khiển thiết bị phòng gồm đèn, quạt và loa. Hệ thống nhận telemetry/cập nhật trạng thái qua MQTT; nếu chưa cấu hình broker thì demo mô phỏng qua HTTP.\n\nBạn muốn xem dịch vụ thiết bị, loại phòng, bảng giá hay bắt đầu tìm phòng?"})
    if re.search(r"(bảng giá|chi phí|mức phí|bao nhiêu (?:tiền|đồng|một giờ)|giá\s*(?:phòng|bao nhiêu|thế nào|ra sao)|phòng\s+[a-d]\d{3}\s+giá)", normalized):
        if FIRESTORE is not None:
            rows = sorted(fs_rooms(), key=lambda room: room.get("hourly_rate", 0))
            room_code = re.search(r"\b([a-d]\d{3})\b", normalized)
            if room_code:
                rows = [room for room in rows if room_code.group(1).upper() in room.get("name", "").upper()]
            state.pop("pending_confirm", None)
            if not rows:
                return _logged_chat_reply({"reply": "Mình không tìm thấy phòng đó. Bạn có thể nhắn ‘bảng giá’ để xem giá các phòng hiện có."})
            lines = [f"• {r['name']}: {r['hourly_rate']:,}₫/giờ · tối đa {r['capacity']} người" for r in rows]
            return _logged_chat_reply({"reply": "Giá phòng hiện tại (theo cấu hình hệ thống):\n" + "\n".join(lines) + "\nBạn muốn mình tìm phòng còn trống vào ngày, giờ và thời lượng nào?"})
        with db() as c:
            rows = c.execute("SELECT name,capacity,amenities,hourly_rate FROM rooms ORDER BY hourly_rate").fetchall()
        room_code = re.search(r"\b([a-d]\d{3})\b", normalized)
        if room_code:
            rows = [r for r in rows if room_code.group(1).upper() in r["name"].upper()]
        state.pop("pending_confirm", None)
        if not rows:
            return _logged_chat_reply({"reply": "Mình không tìm thấy phòng đó. Bạn có thể nhắn ‘bảng giá’ để xem giá các phòng hiện có."})
        lines = [f"• {r['name']}: {r['hourly_rate']:,}₫/giờ · tối đa {r['capacity']} người" for r in rows]
        return _logged_chat_reply({"reply": "Giá phòng hiện tại (theo cấu hình hệ thống):\n" + "\n".join(lines) + "\nBạn muốn mình tìm phòng còn trống vào ngày, giờ và thời lượng nào?"})
    # Informational room questions use the database as the source of truth.
    if not (state.get("local_booking_flow") and (alternative_request or recommendation_request)) and re.search(r"(các loại|loại.*phòng|phòng.*loại nào|có.*phòng.*(?:gì|nào)|giới thiệu.*phòng|thông tin.*phòng|danh sách phòng|phòng.*(?:tiện nghi|sức chứa))", normalized):
        state.pop("pending_confirm", None)
        if FIRESTORE is not None:
            rows = sorted(fs_rooms(), key=lambda room: room.get("capacity", 0))
            descriptions = [f"• {r['name']}: tối đa {r['capacity']} người; có {', '.join(r.get('amenities', [])) or 'thiết bị chưa cấu hình'}; {r['hourly_rate']:,}₫/giờ" for r in rows]
            return _logged_chat_reply({"reply": "Hiện có các phòng sau (thông tin lấy từ hệ thống):\n" + "\n".join(descriptions) + "\nBạn muốn đặt phòng nào? Hãy cho mình biết số người, ngày, giờ bắt đầu và thời lượng."})
        with db() as c:
            rows = [sqlite_room(row) for row in c.execute("SELECT * FROM rooms ORDER BY capacity").fetchall()]
        descriptions = [f"• {r['name']}: tối đa {r['capacity']} người; có {', '.join(r.get('amenities', [])) or 'thiết bị chưa cấu hình'}; {r['hourly_rate']:,}₫/giờ" for r in rows]
        return _logged_chat_reply({"reply": "Hiện có các phòng sau (thông tin lấy từ hệ thống):\n" + "\n".join(descriptions) + "\nBạn muốn đặt phòng nào? Hãy cho mình biết số người, ngày, giờ bắt đầu và thời lượng."})
    # Known answers and slot-based booking stay local. Groq generates answers
    # only for unrecognized free-form questions.
    has_booking_slot = bool(
        people_match
        or re.search(r"\b(?:hôm nay|hom nay|ngày mai|ngay mai|mai|ngày kia|ngay kia|mốt|mot|20\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[/-]\d{1,2}(?:[/-]20\d{2})?|thứ\s*[2-7]|chủ nhật)\b", normalized)
        or re.search(r"\b\d{1,2}\s*(?:h|:)\s*\d{0,2}\b", normalized)
        or time_range_match
        or duration_match
        or (state.get("local_booking_flow") and english_number_value is not None)
        or (state.get("local_booking_flow") and english_time_range)
        or (state.get("local_booking_flow") and english_single_time)
        or (state.get("local_booking_flow") and skip_amenities)
        or (state.get("local_booking_flow") and re.search(r"\b(?:(?:this|next)\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|today|tomorrow)\b", normalized))
        or (state.get("local_booking_flow") and recognized_amenity)
        or recommendation_request or alternative_request
        or (groq_booking_slots and str(groq_booking_slots.get("intent", "")).casefold() == "book_room")
    )
    date_reference = bool(re.search(r"\b(?:20\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[/-]\d{1,2}(?:[/-](?:20)?\d{2})?)\b", normalized))
    is_general_question = bool(
        (re.search(r"(?<!\w)\d+(?:[.,]\d+)?\s*(?:\+|-|\*|/|×|÷)\s*\d+(?:[.,]\d+)?(?!\w)", normalized) and not (date_reference or time_range_match or english_time_range))
        or (not has_booking_slot and re.search(
            r"\b(?:bằng mấy|bằng bao nhiêu|là ai|là gì|giới thiệu bản thân|tính giúp|tính toán)\b"
            r"|^(?:who is|what is|how does|tell me about|giải thích)\b",
            normalized,
        ))
    )
    should_ask_groq = is_general_question or (not has_booking_slot and not state.get("local_booking_flow") and not detected_filter)
    if should_ask_groq and is_general_question and not os.getenv("GROQ_API_KEY", "").strip():
        return _logged_chat_reply({"reply": "Câu này cần Groq để trả lời, nhưng app chưa nhận được GROQ_API_KEY. Hãy cấu hình key rồi khởi động lại server."})
    if os.getenv("GROQ_API_KEY", "").strip() and should_ask_groq:
        try:
            answer = groq_chat_reply(message, identity, data.session_id)
            if answer:
                return _logged_chat_reply({"reply": answer}, source="groq")
        except Exception as exc:
            # Known answers and the local booking flow still work if Groq is unavailable.
            detail = ""
            if hasattr(exc, "read"):
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
            print("Groq chat unavailable (%s): %s%s" % (
                type(exc).__name__, str(exc), ("; response=" + detail) if detail else ""
            ), flush=True)
            if is_general_question:
                return _logged_chat_reply({"reply": "Mình chưa kết nối được Groq để trả lời câu này. Bạn thử gửi lại sau nhé."})

    if has_booking_slot or detected_filter:
        state["local_booking_flow"] = True

    if not people_match and state.get("local_booking_flow") and not state.get("people"):
        people_match = re.fullmatch(r"\s*(\d{1,2})\s*", normalized)
    if people_match:
        state["people"] = int(people_match.group(1))
    elif state.get("local_booking_flow") and not state.get("people") and english_number_value is not None:
        state["people"] = english_number_value

    local_today = now().astimezone(VN_TZ).date()
    requested_date = None
    date_message = normalized
    for clock_range in (time_range_match, english_time_range):
        if clock_range:
            date_message = date_message[:clock_range.start()] + " " * (clock_range.end() - clock_range.start()) + date_message[clock_range.end():]
    relative = re.search(r"\b(hôm nay|hom nay|ngày mai|ngay mai|mai|ngày kia|ngay kia|mốt|mot)\b", date_message)
    if relative:
        word = relative.group(1)
        offset = 0 if word in ("hôm nay", "hom nay") else (2 if word in ("ngày kia", "ngay kia", "mốt", "mot") else 1)
        requested_date = local_today + timedelta(days=offset)
    else:
        iso_match = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", date_message)
        dmy_match = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", date_message)
        short_dmy_match = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?![/-]\d{2,4})\b", date_message)
        vn_match = re.search(r"ngày\s+(\d{1,2})\s+tháng\s+(\d{1,2})(?:\s+năm\s+(20\d{2}))?", date_message)
        weekday_match = re.search(r"\b(thứ\s*([2-7])|chủ nhật)\b", date_message)
        english_weekday_match = re.search(r"\b(?:(this|next)\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", date_message)
        try:
            if iso_match:
                requested_date = date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
            elif dmy_match:
                requested_date = date(int(dmy_match.group(3)), int(dmy_match.group(2)), int(dmy_match.group(1)))
            elif short_dmy_match:
                requested_date = date(local_today.year, int(short_dmy_match.group(2)), int(short_dmy_match.group(1)))
            elif vn_match:
                requested_date = date(int(vn_match.group(3) or local_today.year), int(vn_match.group(2)), int(vn_match.group(1)))
            elif weekday_match:
                target_weekday = 6 if weekday_match.group(1) == "chủ nhật" else int(weekday_match.group(2)) - 2
                offset = (target_weekday - local_today.weekday()) % 7 or 7
                requested_date = local_today + timedelta(days=offset)
            elif english_weekday_match:
                target_weekday = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}[english_weekday_match.group(2)]
                offset = (target_weekday - local_today.weekday()) % 7
                if english_weekday_match.group(1) == "next":
                    offset += 7
                requested_date = local_today + timedelta(days=offset)
            elif re.search(r"\btoday\b", normalized):
                requested_date = local_today
            elif re.search(r"\btomorrow\b", normalized):
                requested_date = local_today + timedelta(days=1)
        except ValueError:
            reply = ("That date is invalid. Enter it as day/month/year, such as 05/10/2026." if english else
                     "Ngày bạn nhập không hợp lệ. Hãy ghi ngày/tháng/năm, ví dụ 05/10/2026.")
            return _logged_chat_reply({"reply": reply, "needs": ["date"]}, localized=True)
    if requested_date:
        if requested_date < local_today:
            state.pop("date", None); state.pop("start", None); state.pop("end", None); state.pop("pending_confirm", None)
            reply = ("That date has passed. Choose today or a future date." if english else
                     "Ngày đó đã qua. Bạn chọn hôm nay hoặc một ngày trong tương lai nhé.")
            return _logged_chat_reply({"reply": reply, "needs": ["date"]}, localized=True)
        state["date"] = requested_date.isoformat()

    if time_range_match:
        def range_time_minutes(hour_group: str, minute_group: str, period_group: str) -> int:
            hour = int(time_range_match.group(hour_group))
            minute = int(time_range_match.group(minute_group) or 0)
            period = time_range_match.group(period_group)
            if not period:
                other_period = "to_period" if period_group == "from_period" else "from_period"
                period = time_range_match.group(other_period)
            if hour > 23 or minute > 59:
                raise ValueError("invalid time")
            if period in ("chiều", "tối") and hour < 12:
                hour += 12
            elif period == "sáng" and hour == 12:
                hour = 0
            elif period == "trưa" and hour < 11:
                hour += 12
            return hour * 60 + minute

        try:
            start_minutes = range_time_minutes("from_hour", "from_min", "from_period")
            end_minutes = range_time_minutes("to_hour", "to_min", "to_period")
        except ValueError:
            for key in ("time", "duration_minutes", "start", "end", "pending_confirm"):
                state.pop(key, None)
            reply = ("That time range is invalid. Try 14:00 to 16:00." if english else
                     "Khoảng giờ chưa hợp lệ. Bạn thử nhập từ 14:00 đến 16:00 nhé.")
            return _logged_chat_reply({"reply": reply, "needs": ["time"]}, localized=True)
        if end_minutes <= start_minutes:
            end_minutes += 24 * 60
        duration_minutes = end_minutes - start_minutes
        state["time"] = f"{start_minutes // 60 % 24:02d}:{start_minutes % 60:02d}"
        state.pop("pending_confirm", None)
        if duration_minutes not in booking_policy["allowed_durations_minutes"]:
            state.pop("duration_minutes", None)
            state.pop("start", None)
            state.pop("end", None)
            reply = ("That time range doesn't match an available duration. Choose: " + booking_duration_labels(booking_policy, True) + "."
                     if state.get("language") == "en" else
                     "Khoảng giờ đó không khớp thời lượng cho phép. Hãy chọn: " + booking_duration_labels(booking_policy) + ".")
            return _logged_chat_reply({"reply": reply, "needs": ["duration"]}, localized=True)
        state["duration_minutes"] = duration_minutes

    if english_time_range:
        def english_clock_minutes(hour_text: str, minute_text: Optional[str], period: str) -> int:
            hour = int(hour_text)
            minute = int(minute_text or 0)
            if not 1 <= hour <= 12 or minute > 59:
                raise ValueError("invalid time")
            hour = hour % 12 + (12 if period == "pm" else 0)
            return hour * 60 + minute

        try:
            start_minutes = english_clock_minutes(english_time_range.group("sh"), english_time_range.group("sm"), normalize_english_period(english_time_range.group("sp")))
            end_minutes = english_clock_minutes(english_time_range.group("eh"), english_time_range.group("em"), normalize_english_period(english_time_range.group("ep")))
        except ValueError:
            reply = "That time range is invalid. Try 2pm to 4pm." if english else "Khoảng giờ chưa hợp lệ. Bạn thử nhập từ 14:00 đến 16:00 nhé."
            return _logged_chat_reply({"reply": reply, "needs": ["time"]}, localized=True)
        if end_minutes <= start_minutes:
            end_minutes += 24 * 60
        state["time"] = f"{start_minutes // 60 % 24:02d}:{start_minutes % 60:02d}"
        state["duration_minutes"] = end_minutes - start_minutes

    compact_hour_duration = (
        re.fullmatch(r"(\d{1,2})\s*h(?:\s+(?:được không|ok))?", short_reply)
        if state.get("time") and not state.get("duration_minutes") else None
    )
    time_match = re.search(
        r"\b(?:lúc\s*)?(\d{1,2})\s*(?:h(\d{2})?|:(\d{2}))(?:\s*(sáng|trưa|chiều|tối))?\b"
        r"|\blúc\s*(\d{1,2})\s*giờ\b",
        normalized,
    )
    if time_match and not (time_range_match or english_time_range or english_single_time or compact_hour_duration):
        hour = int(time_match.group(1) or time_match.group(5))
        minute = int(time_match.group(2) or time_match.group(3) or 0)
        period = time_match.group(4)
        if hour > 23 or minute > 59:
            reply = ("Enter a valid time from 00:00 to 23:59." if english else
                     "Giờ không hợp lệ. Hãy nhập giờ từ 00:00 đến 23:59.")
            return _logged_chat_reply({"reply": reply, "needs": ["time"]}, localized=True)
        if (period in ("chiều", "tối") and hour < 12) or (period == "trưa" and hour < 11):
            hour += 12
        elif period == "sáng" and hour == 12:
            hour = 0
        state["time"] = f"{hour:02d}:{minute:02d}"
        if duration_match and time_match.start() <= duration_match.start() < time_match.end():
            duration_match = duration_pattern.search(normalized, time_match.end())
        if not duration_match:
            compact_hour_duration = INLINE_HOUR_DURATION.search(normalized, time_match.end())

    if english_single_time and state.get("local_booking_flow") and not english_time_range:
        try:
            hour = int(english_single_time.group("h"))
            minute = int(english_single_time.group("m") or 0)
            if not 1 <= hour <= 12 or minute > 59:
                raise ValueError("invalid time")
            hour = hour % 12 + (12 if normalize_english_period(english_single_time.group("p")) == "pm" else 0)
            state["time"] = f"{hour:02d}:{minute:02d}"
        except ValueError:
            reply = "That start time is invalid. Try 2pm or 14:00." if english else "Giờ bắt đầu chưa hợp lệ. Bạn thử nhập 14:00 nhé."
            return _logged_chat_reply({"reply": reply, "needs": ["time"]}, localized=True)

    if (duration_match or compact_hour_duration) and not (time_range_match or english_time_range):
        if compact_hour_duration:
            minutes = int(compact_hour_duration.group(1)) * 60
        elif duration_match.group(1):
            minutes = round(float(duration_match.group(1).replace(",", ".")) * 60) + int(duration_match.group(2) or 0)
        else:
            minutes = int(duration_match.group(3))
        if minutes not in booking_policy["allowed_durations_minutes"]:
            state.pop("duration_minutes", None)
            state.pop("pending_confirm", None)
            state.pop("recommended_room_id", None)
            state.pop("offered_room_id", None)
            reply = (f"{minutes} minutes isn't available. Choose: " + booking_duration_labels(booking_policy, True) + "."
                     if english else
                     f"Hiện chưa có mức thuê {minutes} phút. Bạn chọn: " + booking_duration_labels(booking_policy) + ".")
            return _logged_chat_reply({"reply": reply, "needs": ["duration"]}, localized=True)
        state["duration_minutes"] = minutes

    if not state.get("people"):
        return _logged_chat_reply({"reply": "Bạn cần phòng cho bao nhiêu người?", "needs": ["people"]})
    if not state.get("date"):
        return _logged_chat_reply({"reply": "Bạn muốn đặt phòng ngày nào? Hãy ghi ngày/tháng/năm hoặc nói hôm nay/ngày mai.", "needs": ["date"]})
    if not state.get("time"):
        return _logged_chat_reply({"reply": "Bạn muốn bắt đầu lúc mấy giờ? Ví dụ 14:30.", "needs": ["time"]})
    start_clock = datetime.strptime(state["time"], "%H:%M")
    if not is_booking_start_slot(start_clock, booking_policy["start_step_minutes"]):
        for key in ("time", "start", "end", "pending_confirm"):
            state.pop(key, None)
        reply = ("Please choose a start time on the hour or half hour, such as 10:00 AM or 10:30 AM."
                 if state.get("language") == "en" else
                 "Bạn chọn giờ bắt đầu ở phút 00 hoặc 30 nhé, ví dụ 10:00 hoặc 10:30.")
        return _logged_chat_reply({"reply": reply, "needs": ["time"]}, localized=True)
    if not state.get("duration_minutes"):
        reply = ("How long would you like to use the room? Choose: " + booking_duration_labels(booking_policy, True) + "."
                 if state.get("language") == "en" else
                 "Bạn muốn thuê phòng trong bao lâu? Hãy chọn: " + booking_duration_labels(booking_policy) + ".")
        return _logged_chat_reply({"reply": reply, "needs": ["duration"]}, localized=True)
    if int(state["duration_minutes"]) not in booking_policy["allowed_durations_minutes"]:
        state.pop("duration_minutes", None)
        reply = ("Please choose one of these durations: " + booking_duration_labels(booking_policy, True) + "."
                 if state.get("language") == "en" else
                 "Bạn hãy chọn một thời lượng có sẵn: " + booking_duration_labels(booking_policy) + ".")
        return _logged_chat_reply({"reply": reply, "needs": ["duration"]}, localized=True)
    start_local = datetime.combine(date.fromisoformat(state["date"]), start_clock.time(), tzinfo=VN_TZ)
    if start_local <= now().astimezone(VN_TZ):
        state.pop("time", None); state.pop("start", None); state.pop("end", None); state.pop("pending_confirm", None)
        reply = ("That start time has passed. Choose a later time or another date." if english else
                 "Giờ bắt đầu đó đã qua. Bạn chọn giờ muộn hơn hoặc đổi sang ngày khác nhé.")
        return _logged_chat_reply({"reply": reply, "needs": ["time"]}, localized=True)
    state["start"] = start_local.astimezone(timezone.utc)
    state["end"] = state["start"] + timedelta(minutes=state["duration_minutes"])
    # Utilities are booking add-ons, not a prerequisite for room discovery.
    # Ask about them only after the user has picked a room.
    required_amenities = state.get("amenities", [])
    choices = free_rooms(state["start"], state["end"], state["people"], required_amenities)
    if room_filter:
        choices = [room for room in choices if (room_filter.casefold() in room.get("name", "").casefold())]
    if not choices:
        inventory = available_rooms or []
        capacity_rooms = [room for room in inventory if int(room.get("capacity", 0)) >= state["people"]]
        requested_amenities = {value.casefold() for value in required_amenities}
        amenity_rooms = [
            room for room in capacity_rooms
            if requested_amenities.issubset({value.casefold() for value in (room.get("amenities") or [])})
        ]
        matching_rooms = [
            room for room in amenity_rooms
            if not room_filter or room_filter.casefold() in room.get("name", "").casefold()
        ]

        if not inventory:
            reason = "There are no rooms configured yet." if english else "Hiện hệ thống chưa có phòng nào được cấu hình."
        elif not capacity_rooms:
            max_capacity = max(int(room.get("capacity", 0)) for room in inventory)
            reason = (f"No room fits {state['people']} people. The largest room seats {max_capacity}." if english else
                      f"Không có phòng đủ chỗ cho {state['people']} người. Phòng lớn nhất hiện có {max_capacity} chỗ.")
        elif not amenity_rooms:
            available = sorted({
                amenity for room in capacity_rooms for amenity in (room.get("amenities") or [])
            })
            suggestion = " Có thể bỏ bớt tiện ích hoặc chọn tiện ích đang có: " + ", ".join(available) + "." if available else " Các phòng đủ chỗ hiện chưa được gắn tiện ích nào."
            reason = ("No room has enough seats and all the selected amenities. Try removing an amenity." if english else
                      f"Không có phòng đủ chỗ đồng thời có đủ tiện ích {', '.join(required_amenities)}.{suggestion}")
        elif not matching_rooms:
            candidates = ", ".join(room.get("name", "Phòng") for room in amenity_rooms)
            reason = (f"No room matching '{room_filter}' meets the request. Try another room." if english else
                      f"Không có phòng tên/loại '{room_filter}' thỏa các yêu cầu này. Phòng phù hợp về sức chứa và tiện ích hiện có: {candidates}.")
        else:
            period_start = state["start"].astimezone(VN_TZ).strftime("%d/%m %H:%M")
            period_end = state["end"].astimezone(VN_TZ).strftime("%d/%m %H:%M")
            booked_names = ", ".join(room.get("name", "Phòng") for room in matching_rooms)
            reason = (f"All matching rooms are booked for {period_start}–{period_end}. Try a different time or date." if english else
                      f"Có {len(matching_rooms)} phòng đáp ứng sức chứa và tiện ích ({booked_names}), nhưng tất cả đã có booking trùng khung {period_start}–{period_end}. Hãy đổi ngày/giờ hoặc bỏ bớt tiện ích để tìm thêm lựa chọn.")
        return _logged_chat_reply({"reply": reason, "rooms": []}, localized=True)
    choices.sort(key=lambda item: (int(item.get("hourly_rate", 0)), int(item.get("capacity", 0)), item["name"]))
    duration_hours = (state["end"] - state["start"]).total_seconds() / 3600
    if not room_filter:
        state.pop("pending_confirm", None)
        best_room = choices[0]
        reference_id = best_room["id"]
        if alternative_request:
            exclude_id = previous_room_id if any(room["id"] == previous_room_id for room in choices) else None
            reference_id = exclude_id or reference_id
            shown_rooms = [room for room in choices if room["id"] != exclude_id]
            if not shown_rooms:
                reply = ("There are no other rooms available for this time and group size."
                         if english else "Khung giờ và số người này hiện không có phòng phù hợp nào khác.")
                return _logged_chat_reply({"reply": reply, "rooms": [], "needs": ["room"]}, localized=True)
            title = "Available options for the same request" if english else "Các lựa chọn còn trống theo yêu cầu của bạn"
            instruction = "Reply with the room code you prefer." if english else "Bạn nhắn mã phòng muốn chọn nhé."
        else:
            shown_rooms = [best_room]
            title = ("Lowest-priced available room for your group" if english else
                     "Phòng còn trống có giá thấp nhất và đủ chỗ cho nhóm bạn")
            code = re.search(r"\b[A-Z]\d{3}\b", best_room["name"], re.I)
            pick = code.group() if code else best_room["name"]
            instruction = (f"Reply ‘{pick}’ or ‘OK’ to choose it." if english else
                           f"Nhắn ‘{pick}’ hoặc ‘được’ để chọn phòng.")
            if len(choices) > 1:
                instruction += (" Ask for other rooms to see more options." if english else
                                " Muốn xem thêm thì nhắn ‘còn phòng khác không?’")
        state["recommended_room_id"] = reference_id
        state["offered_room_id"] = shown_rooms[0]["id"] if len(shown_rooms) == 1 else None
        period_start = state["start"].astimezone(VN_TZ)
        period_end = state["end"].astimezone(VN_TZ)
        lines = [f"{title} · {state['people']} {'people' if english else 'người'} · "
                 f"{period_start:%d/%m/%Y} · {period_start:%H:%M}–{period_end:%H:%M}"]
        for item in shown_rooms:
            price = round(int(item.get("hourly_rate", 0)) * duration_hours)
            detail = (f"up to {item['capacity']} people · {price:,} VND for the room" if english else
                      f"tối đa {item['capacity']} người · tiền phòng {price:,}₫")
            lines.append(f"• {item['name']} · {detail}")
        lines.append(instruction)
        return _logged_chat_reply({"reply": "\n".join(lines), "rooms": shown_rooms, "needs": ["room"]}, localized=True)

    room = choices[0]
    if state.get("amenities"):
        state["amenities_step_done"] = True
        state.pop("awaiting_amenities", None)
    selected_names = {value.casefold() for value in state.get("amenities", [])}
    catalog = get_amenities()
    selected_catalog = [item for item in catalog if item.get("name", "").casefold() in selected_names]
    room_cost = round(int(room["hourly_rate"]) * duration_hours)
    amenity_cost = sum(round(int(item.get("hourly_rate", 0)) * duration_hours) for item in selected_catalog)
    state.update({"room_id": room["id"], "room_cost": room_cost, "amenity_cost": amenity_cost, "cost": room_cost + amenity_cost})
    signature = (state["people"], state["date"], state["time"], state["duration_minutes"], tuple(state.get("amenities", [])), room["id"])
    if state.get("context_signature") is not None and state["context_signature"] != signature:
        state.pop("pending_confirm", None)
    state["context_signature"] = signature
    if not state.get("amenities_step_done"):
        suggested_amenities = sorted(set(state.get("amenity_suggestions", []) + state.get("amenities", [])))
        state.pop("amenities", None)
        state["amenity_suggestions"] = suggested_amenities
        state["awaiting_amenities"] = True
        amenity_prices = ", ".join(f"{item['name']} {int(item.get('hourly_rate', 0)):,} VND/hour" for item in catalog)
        amenity_prices_vi = ", ".join("%s %s₫/giờ" % (item["name"], format(int(item.get("hourly_rate", 0)), ",")) for item in catalog)
        suggested_en = (" You mentioned " + ", ".join(suggested_amenities) + "; would you like to add any of these?" if suggested_amenities else "")
        suggested_vi = (" Bạn đã nhắc " + ", ".join(suggested_amenities) + "; bạn muốn chọn tiện ích nào trong số đó?" if suggested_amenities else "")
        prompt = (f"{room['name']} is available. Amenities cost per hour: {amenity_prices}.{suggested_en} Choose fan, light, speaker, or ‘none’."
                  if state.get("language") == "en" else
                  f"{room['name']} còn trống. Giá tiện ích theo giờ: {amenity_prices_vi}.{suggested_vi} Hãy nhắn đèn, quạt, loa hoặc ‘không cần’ để bỏ qua.")
        return _logged_chat_reply({"reply": prompt, "rooms": [room], "needs": ["amenities"]}, localized=True)
    start_local, end_local = state["start"].astimezone(VN_TZ), state["end"].astimezone(VN_TZ)
    if state.get("language") == "en":
        summary = (f"{room['name']} for {state['people']} people on {start_local:%d/%m/%Y}, "
                   f"{start_local:%H:%M}–{end_local:%H:%M}; room {state['room_cost']:,} VND + amenities {state['amenity_cost']:,} VND, total {state['cost']:,} VND. "
                   "The room has enough capacity and is available.")
        if state.get("amenities"):
            summary += " Requested amenities: " + ", ".join(state["amenities"]) + "."
    else:
        summary = (f"{room['name']} cho {state['people']} người, ngày {start_local:%d/%m/%Y}, {start_local:%H:%M}–{end_local:%H:%M} "
                   f"tiền phòng {state['room_cost']:,}₫ + tiện ích {state['amenity_cost']:,}₫, tổng dự kiến {state['cost']:,}₫. Phòng đủ sức chứa và còn trống.")
        if state.get("amenities"):
            summary += " Đáp ứng tiện nghi: " + ", ".join(state["amenities"]) + "."
    if state.get("pending_confirm") and (skip_amenities or short_reply in {"không xác nhận", "chưa đặt", "don't book"}):
        state.pop("pending_confirm", None)
        reply = ("Okay. What would you like to change? I still have your booking details." if english else
                 "Được, mình vẫn giữ thông tin vừa nhập. Bạn muốn đổi phòng, thời gian hay tiện ích?")
        return _logged_chat_reply({"reply": reply, "rooms": [room]}, localized=True)
    if re.fullmatch(
        r"(?:xác nhận(?: đặt phòng)?|xac nhan|đồng ý(?: đặt phòng)?|đặt phòng|đặt đi|chốt|"
        r"confirm(?: booking)?|yes|yeah|yep|booking|book it|make the booking|go ahead)(?: nhé| nha| ạ| please)?",
        short_reply,
    ):
        if state.get("pending_confirm"):
            try:
                selected_amenities = {str(value).casefold() for value in state.get("amenities", [])}
                amenity_ids = [str(item["id"]) for item in get_amenities() if item.get("name", "").casefold() in selected_amenities]
                booking = create_booking(BookingIn(room_id=room["id"], start=state["start"], end=state["end"], people=state["people"], amenity_ids=amenity_ids, idempotency_key="chat-" + uuid.uuid4().hex), identity)
            except HTTPException as exc:
                return _logged_chat_reply({"reply": "Không thể tạo booking: " + str(exc.detail), "rooms": choices})
            reply_language = state.get("language", "vi")
            state.clear()
            message = ("Booking " + booking["id"][:8] + " created. Status: CONFIRMED."
                       if reply_language == "en" else
                       "Đã tạo booking " + booking["id"][:8] + ". Trạng thái CONFIRMED.")
            return _logged_chat_reply({"reply": message, "booking": booking}, localized=True)
        state["pending_confirm"] = True
        prompt = ("Please confirm this booking: " + summary + " Reply ‘confirm’ to continue."
                  if state.get("language") == "en" else
                  "Trước khi đặt, hãy xác nhận đề xuất: " + summary + " Nhắn ‘xác nhận’ để tiếp tục.")
        return _logged_chat_reply({"reply": prompt, "rooms": choices}, localized=True)
    state["pending_confirm"] = True
    proposal = ("Booking proposal: " + summary + " Reply ‘confirm’ to place the booking."
                if state.get("language") == "en" else
                "Đề xuất: " + summary + " Nếu phù hợp, nhắn ‘xác nhận’ để đặt.")
    return _logged_chat_reply({"reply": proposal, "rooms": choices}, localized=True)
@app.get("/api/admin/audit")
def get_audit(identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    if FIRESTORE is not None:
        return [doc.to_dict() for doc in FIRESTORE.collection("audit").order_by("at", direction=firestore.Query.DESCENDING).limit(50).stream()]
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 50").fetchall()]


@app.get("/api/admin/devices")
def admin_devices(identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    if FIRESTORE is not None:
        result = []
        for room in fs_rooms():
            configs = room.get("device_config", {})
            for device in DEVICE_COLUMNS:
                config = configs.get(device, {})
                result.append({
                    "id": f"{room['id']}_{device}", "room_id": room["id"], "device": device,
                    "name": config.get("name", ROOM_AMENITIES[device][0]),
                    "enabled": bool(config.get("enabled", True)),
                    "on": bool(room.get(DEVICE_COLUMNS[device], False)),
                    "topic_command": f"rooms/{room['id']}/devices/{device}/command",
                    "topic_status": f"rooms/{room['id']}/devices/{device}/status",
                })
        return result
    with db() as c:
        result = []
        for row in c.execute("SELECT d.*,r." + ",r.".join(DEVICE_COLUMNS.values()) + " FROM devices d JOIN rooms r ON r.id=d.room_id ORDER BY d.room_id,d.device").fetchall():
            item = dict(row)
            item["on"] = bool(item.pop(DEVICE_COLUMNS[item["device"]]))
            item["enabled"] = bool(item["enabled"])
            result.append(item)
        return result


@app.patch("/api/admin/devices/{room_id}/{device}")
def configure_device(room_id: int, device: str, values: DeviceConfigIn, identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    if device not in DEVICE_COLUMNS:
        raise HTTPException(404, "Không tìm thấy loại thiết bị")
    updates = values.model_dump(exclude_unset=True)
    if not updates or ("name" in updates and (not updates["name"].strip() or len(updates["name"]) > 40)):
        raise HTTPException(400, "Cần tên thiết bị hợp lệ hoặc trạng thái enabled")
    if FIRESTORE is not None:
        ref = FIRESTORE.collection("rooms").document(str(room_id))
        snapshot = ref.get()
        if not snapshot.exists:
            raise HTTPException(404, "Không tìm thấy thiết bị")
        room = snapshot.to_dict() or {}
        configs = room.get("device_config", {})
        if device not in configs:
            configs[device] = {"name": ROOM_AMENITIES[device][0], "enabled": True}
        configs[device].update(updates)
        ref.set({"device_config": configs}, merge=True)
        FIRESTORE.collection("devices").document(f"{room_id}_{device}").set({
            "room_id": room_id, "device": device, **configs[device],
        }, merge=True)
        fs_add_audit(identity["user_id"], "DEVICE_CONFIG_UPDATED", "room=%s; device=%s; %s" % (room_id, device, json.dumps(updates, ensure_ascii=False)))
    else:
        with db() as c:
            columns = ",".join(key + "=?" for key in updates)
            result = c.execute("UPDATE devices SET " + columns + " WHERE room_id=? AND device=?", (*updates.values(), room_id, device))
            if result.rowcount == 0:
                raise HTTPException(404, "Không tìm thấy thiết bị")
            audit(c, identity["user_id"], "DEVICE_CONFIG_UPDATED", "room=%s; device=%s; %s" % (room_id, device, json.dumps(updates, ensure_ascii=False)))
    return {"ok": True, "room_id": room_id, "device": device, **updates}


@app.patch("/api/admin/rooms/{room_id}")
def update_room(room_id: int, values: dict[str, Any], identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    allowed = {"name", "capacity", "hourly_rate"}
    if not values or set(values) - allowed:
        raise HTTPException(400, "Chỉ cập nhật name, capacity, hourly_rate")
    if ("capacity" in values and int(values["capacity"]) < 1) or ("hourly_rate" in values and int(values["hourly_rate"]) < 0):
        raise HTTPException(400, "Sức chứa hoặc giá không hợp lệ")
    if FIRESTORE is not None:
        if not fs_update_room(room_id, values):
            raise HTTPException(404, "Không tìm thấy phòng")
        fs_add_audit("admin", "ROOM_UPDATED", "room=" + str(room_id))
        return {"ok": True, "room_id": room_id}
    update = values
    clause = ",".join(k + "=?" for k in update)
    with db() as c:
        result = c.execute("UPDATE rooms SET " + clause + " WHERE id=?", (*update.values(), room_id))
        if result.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy phòng")
        audit(c, "admin", "ROOM_UPDATED", "room=" + str(room_id))
        return {"ok": True, "room_id": room_id}


@app.get("/api/admin/bookings")
def admin_bookings(identity: dict[str, str] = Depends(current_user)):
    require_admin(identity["role"])
    if FIRESTORE is not None:
        rooms_by_id = {r["id"]: r["name"] for r in fs_rooms()}
        items = [dict(booking_view(b), room_name=rooms_by_id.get(b.get("room_id"), "Phòng")) for b in fs_bookings(limit=100)]
        return items
    with db() as c:
        return [dict(booking_view(r), room_name=r["room_name"]) for r in c.execute("SELECT b.*,r.name room_name FROM bookings b JOIN rooms r ON r.id=b.room_id ORDER BY b.created DESC, b.id DESC LIMIT 100").fetchall()]
