"""Build a durable, source-attributed Pickering GIS and planning-document cache.

Run on the server with:
    python scripts/sync_pickering_data.py

Set PICKERING_DATA_DIR to the persistent data mount. The importer is restartable:
each feature layer is atomically replaced only after every page downloads.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import tempfile
import time
from html.parser import HTMLParser
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SOURCES = json.loads((ROOT / "data" / "pickering_sources.json").read_text(encoding="utf-8"))
DATA_DIR = Path(os.environ.get("PICKERING_DATA_DIR", ROOT / "data" / "pickering_cache"))
USER_AGENT = "EnerZen Pickering Planning Data Sync/0.1 (municipal source attribution enabled)"
PAGE_SIZE = 200
PLANNING_TERMS = ("zoning", "by-law", "bylaw", "official-plan", "site-plan", "mzo", "amendment", "exception")


def get_json(url: str, timeout: int = 45) -> dict:
    value = None
    for attempt in range(4):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(request, timeout=timeout) as response:
                value = json.load(response)
            break
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    if value is None:
        raise RuntimeError(f"No response returned for {url}")
    if "error" in value:
        raise RuntimeError(f"ArcGIS returned an error for {url}: {value['error']}")
    return value


def get_bytes(url: str, timeout: int = 60) -> tuple[bytes, str]:
    for attempt in range(4):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(request, timeout=timeout) as response:
                return response.read(), response.headers.get("Content-Type", "application/octet-stream")
        except (HTTPError, URLError, TimeoutError, OSError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError(f"No response returned for {url}")


def write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(payload)
    temp.replace(path)


def safe_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def service_layers(service: dict) -> list[dict]:
    meta = get_json(service["url"] + "?f=pjson")
    layer_map = {layer["id"]: layer for layer in meta.get("layers", [])}
    requested = service["layers"]
    ids = sorted(layer_map) if requested == "all" else requested
    return [{**service, "layer_id": layer_id, "layer_meta": layer_map.get(layer_id)} for layer_id in ids]


def discover_public_services() -> list[dict]:
    """Inventory every public City map/feature service; imagery is metadata-only."""
    catalog = get_json(SOURCES["gis_service_catalog"])
    by_name: dict[str, dict] = {}
    for entry in catalog.get("services", []):
        service_type = entry.get("type")
        name = entry.get("name", "")
        if service_type not in ("MapServer", "FeatureServer") or not name.startswith("public/"):
            continue
        if re.search(r"air.?photo", name, re.IGNORECASE):
            continue
        key = name.casefold()
        candidate = {"name": name, "url": f"https://maps.pickering.ca/arcgisinter/rest/services/{name}/{service_type}",
                     "layers": "all"}
        current = by_name.get(key)
        if current is None or service_type == "FeatureServer":
            by_name[key] = candidate
    return list(by_name.values())


def discover_external_map_services() -> tuple[list[dict], list[dict]]:
    """Read public ArcGIS app configs and collect their referenced GIS services."""
    services: dict[str, dict] = {}
    status = []
    service_pattern = re.compile(r"https?[^\"'\s<>]+?/(?:MapServer|FeatureServer)(?:/\d+)?", re.IGNORECASE)
    for app in SOURCES.get("external_arcgis_apps", []):
        base = f"{app['portal']}/sharing/rest/content/items/{app['item_id']}"
        try:
            item = get_json(base + "?f=json")
            app_data = get_json(base + "/data?f=json")
            map_item_ids: set[str] = set()
            def collect_map_ids(value):
                if isinstance(value, dict):
                    for key, child in value.items():
                        if (key.casefold() in ("webmapid", "webmapitemid", "mapitemid") or
                            key == "itemId" and value.get("type") == "WEB_MAP" and "pickering" in value.get("sourceLabel", "").casefold()) and isinstance(child, str):
                            map_item_ids.add(child)
                        collect_map_ids(child)
                elif isinstance(value, list):
                    for child in value:
                        collect_map_ids(child)
            collect_map_ids(app_data)
            linked_items = [app_data]
            for map_item_id in map_item_ids:
                try:
                    linked_items.append(get_json(f"{app['portal']}/sharing/rest/content/items/{map_item_id}/data?f=json"))
                except Exception:
                    continue
            text = json.dumps(linked_items, ensure_ascii=False)
            urls = set(service_pattern.findall(text))
            for url in urls:
                if urlsplit(url).scheme not in ("http", "https"):
                    continue
                match = re.search(r"/(MapServer|FeatureServer)(?:/(\d+))?$", url, re.IGNORECASE)
                if not match:
                    continue
                root = url[:match.end(1)]
                layer_ids = [int(match.group(2))] if match.group(2) else "all"
                key = root.casefold()
                previous = services.get(key, {}).get("layers", [])
                merged = "all" if "all" in (previous, layer_ids) else sorted(set(previous + layer_ids))
                services[key] = {"name": root.split("/")[-2], "url": root, "layers": merged}
            status.append({"name": app["name"], "item_id": app["item_id"],
                           "title": item.get("title"), "status": "read", "services_found": len(urls)})
        except Exception as exc:
            status.append({"name": app["name"], "item_id": app["item_id"],
                           "status": "unavailable", "error": f"{type(exc).__name__}: {exc}"})
    return list(services.values()), status


def download_layer(layer: dict) -> dict:
    meta = layer["layer_meta"]
    if not meta or meta.get("subLayerIds"):
        return {"status": "skipped", "reason": "Map image layer or unavailable layer metadata"}
    layer_url = f"{layer['url']}/{layer['layer_id']}"
    detail = get_json(layer_url + "?f=pjson")
    if detail.get("type") != "Feature Layer":
        return {"status": "skipped", "reason": f"Layer type is {detail.get('type', 'unknown')}"}

    id_field = detail.get("objectIdField") or next(
        (field["name"] for field in detail.get("fields", []) if field.get("type") == "esriFieldTypeOID"),
        None,
    )
    if not id_field:
        return {"status": "skipped", "reason": "No object id field"}

    ids = get_json(layer_url + "/query?" + urlencode({
        "where": "1=1", "returnIdsOnly": "true", "returnGeometry": "false", "f": "json"
    })).get("objectIds", [])
    ids = sorted(ids or [])
    features = []
    page_size = min(PAGE_SIZE, detail.get("maxRecordCount", PAGE_SIZE))
    for start in range(0, len(ids), page_size):
        page_ids = ids[start:start + page_size]
        query = urlencode({
            "objectIds": ",".join(str(value) for value in page_ids),
            "outFields": "*", "returnGeometry": "true", "outSR": "4326", "f": "geojson",
        })
        data = get_json(layer_url + "/query?" + query)
        page_features = data.get("features", [])
        received = {str(feature.get("properties", {}).get(id_field, feature.get("id"))) for feature in page_features}
        if received != {str(value) for value in page_ids} or len(page_features) != len(page_ids):
            raise RuntimeError(f"Incomplete GIS batch: expected {len(page_ids)}, received {len(page_features)}")
        features.extend(page_features)
        if start and start % (PAGE_SIZE * 5) == 0:
            print(f"  {layer['name']} / {meta['id']}: {len(features):,}/{len(ids):,}", flush=True)
        time.sleep(0.05)

    payload = {
        "type": "FeatureCollection",
        "name": f"{safe_name(layer['name'])}_{layer['layer_id']}",
        "features": features,
        "metadata": {
            "municipality": "Pickering", "service": layer["name"], "service_url": layer["url"],
            "layer_id": layer["layer_id"], "layer_name": meta["name"],
            "description": detail.get("description", ""), "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "record_count": len(features), "source_spatial_reference": detail.get("sourceSpatialReference"),
        },
    }
    digest = hashlib.sha256(layer['url'].casefold().encode()).hexdigest()[:10]
    path = DATA_DIR / "gis" / f"{safe_name(layer['name'])}_{digest}_{layer['layer_id']}.geojson"
    write_atomic(path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return {"status": "downloaded", "path": path.relative_to(DATA_DIR).as_posix(), "count": len(features), "expected_count": len(ids), "bytes": path.stat().st_size,
            "copyright": detail.get("copyrightText", ""), "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "geometry_type": detail.get("geometryType"), "fields": [f["name"] for f in detail.get("fields", [])]}


def save_document(doc: dict) -> dict:
    path = DATA_DIR / "documents"
    name = safe_name(doc["name"])[:120] + "_" + hashlib.sha256(doc["url"].encode()).hexdigest()[:10]
    try:
        content, content_type = get_bytes(doc["url"])
        extension = ".pdf" if "pdf" in content_type.lower() or content[:4] == b"%PDF" else ".html"
        target = path / (name + extension)
        write_atomic(target, content)
        text_path = None
        if extension == ".html":
            parser = TextCollector()
            parser.feed(content.decode("utf-8", errors="replace"))
            text_path = target.with_suffix(".txt")
            write_atomic(text_path, "\n".join(parser.parts).encode("utf-8"))
        elif extension == ".pdf":
            try:
                import io
                from pypdf import PdfReader
                reader = PdfReader(io.BytesIO(content))
                page_text = [f"\n\n--- PAGE {index + 1} ---\n\n{page.extract_text() or ''}" for index, page in enumerate(reader.pages)]
                text_path = target.with_suffix(".txt")
                write_atomic(text_path, "".join(page_text).encode("utf-8"))
            except Exception as exc:
                print(f"  PDF text extraction unavailable for {doc['name']}: {type(exc).__name__}", flush=True)
        return {"name": doc["name"], "source_url": doc["url"], "retrieved_at": datetime.now(timezone.utc).isoformat(), "content_type": content_type,
                "path": target.relative_to(DATA_DIR).as_posix(), "text_path": text_path.relative_to(DATA_DIR).as_posix() if text_path else None,
                "bytes": len(content), "status": "downloaded"}
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        return {"name": doc["name"], "source_url": doc["url"], "status": "source_link_only",
                "error": f"{type(exc).__name__}: {exc}"}


class LinkCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.current_href: str | None = None
        self.current_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag.casefold() != "a":
            return
        self.current_href = dict(attrs).get("href")
        self.current_text = []

    def handle_data(self, data):
        if self.current_href:
            self.current_text.append(" ".join(data.split()))

    def handle_endtag(self, tag):
        if tag.casefold() == "a" and self.current_href:
            self.links.append((self.current_href, " ".join(self.current_text).strip()))
            self.current_href = None
            self.current_text = []


class TextCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.casefold() in ("script", "style", "noscript"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag.casefold() in ("script", "style", "noscript") and self.skip_depth:
            self.skip_depth -= 1
        elif tag.casefold() in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            value = " ".join(data.split())
            if value:
                self.parts.append(value)


def discover_amendment_documents() -> list[dict]:
    """Follow the City's live zoning page so newly listed amendments are included."""
    zoning_url = "https://www.pickering.ca/business-building-development/planning-and-development/zoning/"
    content, _ = get_bytes(zoning_url)
    parser = LinkCollector()
    parser.feed(content.decode("utf-8", errors="replace"))
    found = {}
    for href, link_text in parser.links:
        url = urljoin(zoning_url, href)
        lowered = url.casefold()
        searchable = f"{lowered} {link_text.casefold()}"
        if not lowered.startswith(("https://", "http://")) or not any(term in searchable for term in PLANNING_TERMS):
            continue
        if "pickering.ca" not in lowered:
            continue
        if url == zoning_url or "?" not in url and not (".pdf" in lowered or "weblink" in lowered or "/media/" in lowered):
            continue
        label = link_text or url.rsplit("/", 1)[-1].split("?", 1)[0] or "City planning document"
        found[url] = {"name": label, "url": url, "kind": "live-zoning-page-link"}
    return list(found.values())


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    report = {"municipality": "Pickering", "started_at": datetime.now(timezone.utc).isoformat(),
              "license": SOURCES["license"], "service_catalog": SOURCES["gis_service_catalog"],
              "status": "running", "layers": [], "documents": []}
    def checkpoint():
        report["updated_at"] = datetime.now(timezone.utc).isoformat()
        write_atomic(DATA_DIR / "manifest.json", json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    checkpoint()
    services = list(SOURCES["gis_services"])
    try:
        discovered = discover_public_services()
        known_urls = {service["url"].casefold() for service in services}
        services.extend(service for service in discovered if service["url"].casefold() not in known_urls)
        report["public_services_discovered"] = len(discovered)
    except Exception as exc:
        report["service_catalog_error"] = f"{type(exc).__name__}: {exc}"
    try:
        external, app_status = discover_external_map_services()
        known_urls = {service["url"].casefold() for service in services}
        services.extend(service for service in external if service["url"].casefold() not in known_urls)
        report["external_arcgis_apps"] = app_status
    except Exception as exc:
        report["external_app_discovery_error"] = f"{type(exc).__name__}: {exc}"
    for service in services:
        print(f"Discovering {service['name']}", flush=True)
        try:
            for layer in service_layers(service):
                label = layer["layer_meta"]["name"] if layer["layer_meta"] else str(layer["layer_id"])
                print(f"Downloading {service['name']} / {label}", flush=True)
                try:
                    result = download_layer(layer)
                except Exception as exc:  # continue the full crawl; record broken sources
                    result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
                report["layers"].append({"service": service["name"], "service_url": service["url"],
                                         "layer_id": layer["layer_id"], "layer": label, **result})
                checkpoint()
                print(f"  {result['status']}: {result.get('count', result.get('reason', result.get('error', '')))}", flush=True)
        except Exception as exc:
            report["layers"].append({"service": service["name"], "service_url": service["url"],
                                     "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            print(f"  Service failed: {exc}", flush=True)

    docs = list(SOURCES["documents"])
    try:
        discovered = discover_amendment_documents()
        seen = {doc["url"] for doc in docs}
        docs.extend(doc for doc in discovered if doc["url"] not in seen)
        report["zoning_page_links_discovered"] = len(discovered)
    except Exception as exc:
        report["zoning_page_discovery_error"] = f"{type(exc).__name__}: {exc}"
    for doc in docs:
        print(f"Archiving {doc['name']}", flush=True)
        report["documents"].append(save_document(doc))
        checkpoint()

    report["completed_at"] = datetime.now(timezone.utc).isoformat()
    report["status"] = "partial" if any(x.get("status") == "failed" for x in report["layers"]) else "complete"
    report["notes"] = SOURCES["notes"]
    target = DATA_DIR / "manifest.json"
    write_atomic(target, json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    succeeded = sum(layer.get("status") == "downloaded" for layer in report["layers"])
    print(f"Finished: {succeeded} feature layers downloaded; manifest: {target}", flush=True)


if __name__ == "__main__":
    main()
