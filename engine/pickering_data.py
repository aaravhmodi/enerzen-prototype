"""Read-only access to the durable Pickering GIS snapshot and address index."""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("PICKERING_DATA_DIR", ROOT / "data" / "pickering_cache"))
SOURCES_PATH = ROOT / "data" / "pickering_sources.json"
ADDRESS_URL = "https://maps.pickering.ca/arcgisinter/rest/services/public/OpenData/MapServer/0/query"


def cache_path(value: str) -> Path:
    path = (DATA_DIR / value).resolve()
    if not path.is_relative_to(DATA_DIR.resolve()):
        raise ValueError("Cache path outside data directory")
    return path


@lru_cache(maxsize=12)
def _read_collection(path: str, modified: int) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_collection(value: str) -> dict:
    path = cache_path(value)
    return _read_collection(str(path), path.stat().st_mtime_ns)


def pickering_manifest() -> dict:
    sources = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    local_path = DATA_DIR / "manifest.json"
    if local_path.exists():
        try:
            local = json.loads(local_path.read_text(encoding="utf-8"))
            local["sources"] = sources["documents"]
            local["source_notes"] = sources["notes"]
            return local
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "municipality": "Pickering", "status": "not_synced", "layers": [],
        "documents": sources["documents"], "source_notes": sources["notes"],
        "sync_command": "python scripts/sync_pickering_data.py",
    }


def search_pickering_references(query: str, limit: int = 8) -> dict:
    """Lexically retrieve archived planning clauses and retain source citations."""
    manifest = pickering_manifest()
    tokens = [token.casefold() for token in query.split() if len(token) > 1]
    hits = []
    number_pattern = re.compile(r"\b(?:By-?law\s*)?\d{3,5}/\d{2,4}\b|\bO\.\s*Reg\.\s*\d+/\d+\b", re.IGNORECASE)
    section_pattern = re.compile(r"\b(?:section\s+)?\d{1,2}(?:\.\d{1,3}){1,3}\b", re.IGNORECASE)
    for document in manifest.get("documents", []):
        text_path = document.get("text_path")
        if not text_path:
            continue
        try:
            content = cache_path(text_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        folded = content.casefold()
        found = [token for token in tokens if token in folded]
        if not found:
            continue
        score = sum(folded.count(token) for token in found)
        index = min((folded.find(token) for token in found), default=0)
        start = max(0, index - 260)
        end = min(len(content), index + 900)
        excerpt = " ".join(content[start:end].split())
        hits.append({
            "document": document.get("name"), "source_url": document.get("source_url"),
            "retrieved_at": document.get("retrieved_at"), "score": score, "excerpt": excerpt,
            "bylaw_numbers": sorted(set(match.group(0) for match in number_pattern.finditer(excerpt))),
            "section_numbers": sorted(set(match.group(0) for match in section_pattern.finditer(excerpt))),
        })
    hits.sort(key=lambda item: (-item["score"], item["document"] or ""))
    return {"query": query, "indexed_documents": sum(bool(doc.get("text_path")) for doc in manifest.get("documents", [])),
            "results": hits[:limit], "status": "available" if hits else "no_matches",
            "method": "keyword search across server-archived municipal text; verify the cited source and schedule"}


def lookup_cached_pickering_zoning(latitude: float, longitude: float) -> dict:
    """Find cached zoning polygons intersecting an address point; retain provenance."""
    manifest = pickering_manifest()
    candidates = [entry for entry in manifest.get("layers", [])
                  if entry.get("status") == "downloaded"
                  and entry.get("geometry_type") == "esriGeometryPolygon"
                  and "ZONING_CODE" in entry.get("fields", [])]
    if not candidates:
        return {"status": "not_loaded", "label": "No zoning polygon layer cached",
                "detail": "The Pickering zoning map service did not expose a downloadable zone polygon layer in the current sync. Use the official interactive map to confirm the zone and exception.",
                "source_url": "https://www.pickering.ca/business-building-development/planning-and-development/zoning/",
                "source_label": "City of Pickering zoning maps and By-law 8149/24"}
    try:
        from shapely.geometry import Point, shape
    except ImportError:
        return {"status": "unavailable", "label": "Spatial lookup dependency unavailable"}

    point = Point(longitude, latitude)
    matches = []
    for entry in candidates:
        try:
            collection = read_collection(entry["path"])
        except (OSError, json.JSONDecodeError):
            continue
        for feature in collection.get("features", []):
            geometry = feature.get("geometry")
            if not geometry:
                continue
            try:
                if not shape(geometry).covers(point):
                    continue
            except Exception:
                continue
            attributes = feature.get("properties", {})
            zone_attributes = {
                key: value for key, value in attributes.items()
                if value not in (None, "") and any(term in key.casefold() for term in
                    ("zon", "exception", "holding", "bylaw", "by_law", "schedule", "h_symbol"))
            }
            matches.append({
                "service": entry.get("service"), "layer": entry.get("layer"),
                "source_url": entry.get("service_url"), "attributes": zone_attributes,
                "feature_id": feature.get("id") or attributes.get("OBJECTID") or attributes.get("OBJECTID_1"),
            })
    if not matches:
        return {"status": "no_match", "label": "No zoning polygon match",
                "detail": "No cached zoning polygon contains the selected address point. Confirm the point and boundary in the City interactive zoning map.",
                "source_url": "https://www.pickering.ca/business-building-development/planning-and-development/zoning/",
                "source_label": "City of Pickering interactive zoning map"}
    return {
        "status": "point_match", "label": "Preliminary zoning layer match",
        "detail": "The selected map coordinate intersects the cached zoning polygon. Verify the legal lot boundary, zone schedule, overlays, exception and active amendments in the City source.",
        "matches": matches,
        "bylaw_references": sorted({str(value) for match in matches for key, value in match["attributes"].items() if key in ("BY_LAW", "BY_LAW_P")}),
        "source_url": "https://www.pickering.ca/business-building-development/planning-and-development/zoning/",
        "source_label": "City of Pickering zoning maps and By-law 8149/24",
    }


def _display_address(attributes: dict) -> str:
    for field in ("FullAddres", "LOOKUP1", "LOOKUP2", "LABEL2", "LABEL1"):
        value = attributes.get(field)
        if value:
            return " ".join(str(value).split())
    pieces = [attributes.get("HOUSENUMBE"), attributes.get("STREETDIRE"),
              attributes.get("STREET"), attributes.get("STREETTYPE"), attributes.get("CITY")]
    return " ".join(str(piece).strip() for piece in pieces if piece)


def _local_address_search(query: str, limit: int) -> list[dict] | None:
    entries = [entry for entry in pickering_manifest().get("layers", [])
               if entry.get("status") == "downloaded" and "LOOKUP1" in entry.get("fields", [])
               and entry.get("geometry_type") == "esriGeometryPoint"]
    if not entries:
        return None
    try:
        collection = read_collection(entries[0]["path"])
    except (OSError, json.JSONDecodeError):
        return None
    tokens = [token for token in query.casefold().split() if token]
    scored: list[tuple[int, dict]] = []
    for feature in collection.get("features", []):
        attrs = feature.get("properties", {})
        address = _display_address(attrs)
        normalized = address.casefold()
        if not all(token in normalized for token in tokens):
            continue
        score = sum(normalized.startswith(token) for token in tokens)
        scored.append((score, {
            "address": address, "attributes": attrs,
            "geometry": feature.get("geometry"), "source_url": ADDRESS_URL,
        }))
    scored.sort(key=lambda row: (-row[0], row[1]["address"]))
    return [row[1] for row in scored[:limit]]


def search_pickering_addresses(query: str, limit: int = 8) -> list[dict]:
    query = " ".join(query.split())[:100]
    if len(query) < 3:
        return []
    local = _local_address_search(query, limit)
    if local is not None:
        return local

    escaped = query.replace("'", "''")
    where = " OR ".join(f"{field} LIKE '%{escaped}%'" for field in ("LOOKUP1", "LOOKUP2", "LABEL1", "LABEL2"))
    params = urlencode({
        "where": where, "outFields": "OBJECTID_1,HOUSENUMBE,STREET,STREETTYPE,STREETDIRE,UNITTYPE,UNITNUMBER,CITY,LOOKUP1,LABEL1,LOOKUP2,LABEL2,PIC_ID",
        "returnGeometry": "true", "outSR": "4326", "resultRecordCount": limit, "f": "json",
    })
    request = Request(f"{ADDRESS_URL}?{params}", headers={"User-Agent": "EnerZen Pickering Planning/0.1"})
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.load(response)
    except Exception as exc:
        raise RuntimeError("Pickering address search is unavailable; run the local data sync or retry later.") from exc
    if payload.get("error"):
        raise RuntimeError("Pickering address search returned an error from the municipal GIS service.")
    results = []
    for feature in payload.get("features", []):
        attrs = feature.get("attributes", {})
        geometry = feature.get("geometry", {})
        if "x" in geometry and "y" in geometry:
            geojson_geometry = {"type": "Point", "coordinates": [geometry["x"], geometry["y"]]}
        else:
            geojson_geometry = None
        results.append({"address": _display_address(attrs), "attributes": attrs,
                        "geometry": geojson_geometry, "source_url": ADDRESS_URL})
    return results


def layer_geojson(name: str, bbox: tuple[float, float, float, float] | None = None) -> dict:
    manifest = pickering_manifest()
    allowed: dict[str, Path] = {}
    for entry in manifest.get("layers", []):
        if entry.get("status") != "downloaded" or not entry.get("path"):
            continue
        path = cache_path(entry["path"])
        key = f"{entry.get('service', '')}/{entry.get('layer', '')}".casefold()
        allowed[key] = path
    path = allowed.get(name.casefold())
    if path is None or not path.exists():
        raise FileNotFoundError(name)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if bbox is not None:
        west, south, east, north = bbox
        payload["features"] = [feature for feature in payload.get("features", [])
                               if _geometry_intersects_bbox(feature.get("geometry"), west, south, east, north)]
    return payload


def cached_layer_for_map(service_key: str, layer_id: int, bbox: tuple[float, float, float, float]) -> dict:
    manifest = pickering_manifest()
    for entry in manifest.get("layers", []):
        if entry.get("status") != "downloaded" or int(entry.get("layer_id", -1)) != layer_id:
            continue
        if _service_key(str(entry.get("service", ""))) == service_key:
            path = cache_path(entry["path"])
            if path.exists():
                payload = dict(read_collection(entry["path"]))
                payload["features"] = [feature for feature in payload.get("features", [])
                                       if _geometry_intersects_bbox(feature.get("geometry"), *bbox)]
                return payload
    raise FileNotFoundError(service_key)


def _service_key(value: str) -> str:
    return "_".join("".join(char.lower() if char.isalnum() else " " for char in value).split())


def _geometry_intersects_bbox(geometry: dict | None, west: float, south: float, east: float, north: float) -> bool:
    if not geometry:
        return False
    positions = []
    def walk(value):
        if isinstance(value, (tuple, list)) and len(value) >= 2 and all(isinstance(v, (int, float)) for v in value[:2]):
            positions.append(value[:2])
            return
        if isinstance(value, (tuple, list)):
            for child in value:
                walk(child)
    walk(geometry.get("coordinates"))
    if not positions:
        return False
    xs = [position[0] for position in positions]
    ys = [position[1] for position in positions]
    return max(xs) >= west and min(xs) <= east and max(ys) >= south and min(ys) <= north


@lru_cache(maxsize=12)
def _spatial_index(path: str, modified: int):
    from shapely.geometry import shape
    from shapely.strtree import STRtree
    features = _read_collection(path, modified).get("features", [])
    valid = [feature for feature in features if feature.get("geometry")]
    return valid, STRtree([shape(feature["geometry"]) for feature in valid])


def property_context(latitude: float, longitude: float) -> dict:
    from shapely.geometry import Point
    point = Point(longitude, latitude)
    parcels, overlays = [], []
    for entry in pickering_manifest().get("layers", []):
        if entry.get("status") != "downloaded" or entry.get("geometry_type") != "esriGeometryPolygon":
            continue
        # Limit property matching to the layers in the City-linked zoning web map.
        if "services7.arcgis.com/TuQ8KXxdnKZCJwrs" not in entry.get("service_url", ""):
            continue
        path = cache_path(entry["path"])
        features, index = _spatial_index(str(path), path.stat().st_mtime_ns)
        for hit in index.query(point, predicate="intersects"):
            feature = features[int(hit)]
            match = {"layer": entry["layer"], "source_url": f"{entry['service_url']}/{entry['layer_id']}",
                     "retrieved_at": entry.get("retrieved_at"), "feature": feature}
            if "Parcel_Fabric" in entry["service_url"]:
                parcels.append(match)
            else:
                overlays.append(match)
    return {"parcels": parcels, "overlays": overlays,
            "zoning": lookup_cached_pickering_zoning(latitude, longitude)}
