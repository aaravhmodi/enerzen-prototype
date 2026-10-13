"""Validated draft parcel geometry and durable revisions for private deployments."""
import json
import math
import sqlite3
import uuid
from datetime import datetime, timezone

from shapely.geometry import Polygon
from shapely.validation import explain_validity

from engine.pickering_data import DATA_DIR


def validate_lot(coordinates: list) -> dict:
    if not 3 <= len(coordinates) <= 2000:
        raise ValueError("A lot must have between 3 and 2,000 corners.")
    if any(len(p) != 2 or not all(math.isfinite(v) for v in p) for p in coordinates):
        raise ValueError("Every corner must contain a finite longitude and latitude.")
    if any(not (-79.4 <= x <= -78.8 and 43.7 <= y <= 44.2) for x, y in coordinates):
        raise ValueError("The boundary must be within the Pickering study area.")
    polygon = Polygon(coordinates)
    if not polygon.is_valid or polygon.is_empty:
        raise ValueError(f"Invalid boundary: {explain_validity(polygon)}")
    west, south, east, north = polygon.bounds
    lat = polygon.centroid.y
    sx, sy = 111320 * math.cos(math.radians(lat)), 111132
    points = [[(x-west)*sx, (north-y)*sy] for x,y in polygon.exterior.coords[:-1]]
    local = Polygon(points)
    if local.area < 1 or max((east-west)*sx, (north-south)*sy) > 10000:
        raise ValueError("Lot must exceed 1 square metre and be less than 10 km across.")
    return {"coordinates": list(polygon.exterior.coords)[:-1], "boundary_xy_m": points,
            "longitude": polygon.centroid.x, "latitude": lat, "area_m2": local.area,
            "lot_width_m": (east-west)*sx, "lot_depth_m": (north-south)*sy,
            "measurement_method": "Local geographic approximation; survey dimensions take precedence"}


def save_lot(address: str, coordinates: list, source: str) -> dict:
    lot = {**validate_lot(coordinates), "id": uuid.uuid4().hex, "address": address,
           "source": source, "saved_at": datetime.now(timezone.utc).isoformat()}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DATA_DIR / "lots.sqlite3") as db:
        db.execute("CREATE TABLE IF NOT EXISTS lots (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("INSERT INTO lots VALUES (?, ?)", (lot["id"], json.dumps(lot)))
    return lot


def get_lot(lot_id: str) -> dict:
    if len(lot_id) != 32 or not all(c in "0123456789abcdef" for c in lot_id):
        raise FileNotFoundError(lot_id)
    db_path = DATA_DIR / "lots.sqlite3"
    if not db_path.exists():
        raise FileNotFoundError(lot_id)
    with sqlite3.connect(db_path) as db:
        row = db.execute("SELECT payload FROM lots WHERE id = ?", (lot_id,)).fetchone()
    if row is None:
        raise FileNotFoundError(lot_id)
    return json.loads(row[0])
