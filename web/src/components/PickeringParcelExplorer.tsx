"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import mapboxgl, { type Map, type Marker } from "mapbox-gl";

type SearchResult = {
  address: string;
  geometry: { type: "Point"; coordinates: [number, number] } | null;
  source_url: string;
};

type SavedLot = {
  id: string;
  boundary_xy_m: [number, number][];
  area_m2: number;
  address: string;
  coordinates: [number, number][];
  longitude: number;
  latitude: number;
  lot_width_m: number;
  lot_depth_m: number;
  saved_at: string;
  source: string;
};

type CachedLayer = {
  service: string;
  layer_id: number;
  layer: string;
  status: string;
  count?: number;
  geometry_type?: string;
};

type DataManifest = { status?: string; completed_at?: string; layers?: CachedLayer[]; documents?: { name: string; url?: string; source_url?: string; status?: string }[] };
type ReferenceHit = { document: string; source_url: string; score: number; excerpt: string; bylaw_numbers: string[]; section_numbers: string[] };
type PropertyMatch = { layer: string; source_url: string; feature: GeoJSON.Feature<GeoJSON.Polygon | GeoJSON.MultiPolygon>; retrieved_at?: string };
type PropertyContext = { parcels: PropertyMatch[]; overlays: PropertyMatch[]; zoning: { label: string; matches?: { attributes: Record<string, string | number>; source_url: string }[] } };

const API = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";
const TOKEN = process.env.NEXT_PUBLIC_MAPBOX_TOKEN;
const PICKERING_CENTER: [number, number] = [-79.085, 43.835];

export default function PickeringParcelExplorer() {
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<Map | null>(null);
  const addressMarkerRef = useRef<Marker | null>(null);
  const vertexMarkersRef = useRef<Marker[]>([]);
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [address, setAddress] = useState("");
  const [coordinates, setCoordinates] = useState<[number, number][]>([]);
  const [searching, setSearching] = useState(false);
  const [drawing, setDrawing] = useState(false);
  const [message, setMessage] = useState("");
  const [mapReady, setMapReady] = useState(false);
  const [manifest, setManifest] = useState<DataManifest | null>(null);
  const [visibleLayers, setVisibleLayers] = useState<string[]>([]);
  const [selectedPoint, setSelectedPoint] = useState<[number, number] | null>(null);
  const [referenceQuery, setReferenceQuery] = useState("");
  const [references, setReferences] = useState<ReferenceHit[]>([]);
  const [property, setProperty] = useState<PropertyContext | null>(null);
  const [boundarySource, setBoundarySource] = useState("User-drawn boundary");
  const [saving, setSaving] = useState(false);
  const [viewport, setViewport] = useState(0);
  const propertyRequest = useRef(0);

  useEffect(() => {
    if (!containerRef.current || mapRef.current) return;
    if (TOKEN) mapboxgl.accessToken = TOKEN;
    const map = new mapboxgl.Map({
      container: containerRef.current,
      style: TOKEN ? "mapbox://styles/mapbox/streets-v12" : {
        version: 8,
        sources: { basemap: { type: "raster", tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"], tileSize: 256,
          attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>' } },
        layers: [{ id: "basemap", type: "raster", source: "basemap" }],
      },
      center: PICKERING_CENTER,
      zoom: 13,
      doubleClickZoom: false,
      attributionControl: true,
    });
    map.addControl(new mapboxgl.NavigationControl(), "top-right");
    map.on("moveend", () => setViewport((value) => value + 1));
    map.on("error", () => setMessage("A map source could not load. You can retry or import a GeoJSON boundary."));
    map.on("load", () => {
      map.addSource("edited-lot", {
        type: "geojson",
        data: { type: "FeatureCollection", features: [] },
      });
      map.addLayer({
        id: "edited-lot-fill", type: "fill", source: "edited-lot",
        paint: { "fill-color": "#81a786", "fill-opacity": 0.24 },
      });
      map.addLayer({
        id: "edited-lot-outline", type: "line", source: "edited-lot",
        paint: { "line-color": "#326b4e", "line-width": 3 },
      });
      setMapReady(true);
    });
    mapRef.current = map;
    return () => {
      vertexMarkersRef.current.forEach((marker) => marker.remove());
      vertexMarkersRef.current = [];
      addressMarkerRef.current?.remove();
      addressMarkerRef.current = null;
      map.remove();
      mapRef.current = null;
    };
  }, []);

  useEffect(() => {
    const refresh = () => fetch(`${API}/pickering/manifest`).then((response) => {
      if (!response.ok) throw new Error("Data inventory unavailable");
      return response.json();
    }).then(setManifest).catch(() => setManifest(null));
    void refresh();
    const interval = window.setInterval(refresh, 30000);
    try {
      const saved = JSON.parse(localStorage.getItem("enerzen.pickeringLot") ?? "null") as SavedLot | null;
      if (saved?.coordinates?.length >= 3) {
        setCoordinates(saved.coordinates); setAddress(saved.address); setQuery(saved.address);
        setSelectedPoint([saved.longitude, saved.latitude]); setBoundarySource(saved.source);
      }
    } catch { /* Ignore an invalid browser draft; the server copy remains available. */ }
    return () => window.clearInterval(interval);
  }, []);

  const updatePolygon = useCallback((next: [number, number][]) => {
    const map = mapRef.current;
    const source = map?.getSource("edited-lot") as mapboxgl.GeoJSONSource | undefined;
    if (source) {
      const ring = next.length >= 3 ? [...next, next[0]] : [];
      source.setData({
        type: "FeatureCollection",
        features: ring.length ? [{
          type: "Feature", properties: {},
          geometry: { type: "Polygon", coordinates: [ring] },
        }] : [],
      });
    }
    vertexMarkersRef.current.forEach((marker) => marker.remove());
    vertexMarkersRef.current = next.map((point, index) => {
      const el = document.createElement("button");
      el.type = "button";
      el.setAttribute("aria-label", `Move lot corner ${index + 1}`);
      el.className = "lot-vertex-handle";
      const marker = new mapboxgl.Marker({ element: el, draggable: !drawing })
        .setLngLat(point).addTo(map!);
      marker.on("dragend", () => {
        const pos = marker.getLngLat();
        setCoordinates((current) => current.map((existing, i) =>
          i === index ? [pos.lng, pos.lat] : existing,
        ));
      });
      return marker;
    });
  }, [drawing]);

  useEffect(() => {
    if (!mapReady) return;
    updatePolygon(coordinates);
  }, [coordinates, mapReady, updatePolygon]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !mapReady) return;
    const onClick = (event: mapboxgl.MapMouseEvent) => {
      if (!drawing) return;
      setCoordinates((current) => [...current, [event.lngLat.lng, event.lngLat.lat]]);
      setMessage("Corner added. Finish the boundary, then drag the corner handles to refine it.");
    };
    map.on("click", onClick);
    return () => { map.off("click", onClick); };
  }, [drawing, mapReady]);

  useEffect(() => {
    if (drawing) vertexMarkersRef.current.forEach((marker) => marker.setDraggable(false));
    else vertexMarkersRef.current.forEach((marker) => marker.setDraggable(true));
  }, [drawing]);

  async function searchAddresses(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (query.trim().length < 3) return;
    setSearching(true);
    setMessage("");
    try {
      const response = await fetch(`${API}/pickering/search?q=${encodeURIComponent(query.trim())}`);
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.detail ?? "Address search failed");
      setResults(payload.results ?? []);
      if (!payload.results?.length) setMessage("No matching Pickering address found. Search by street number and name.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Pickering address search is unavailable.");
      setResults([]);
    } finally {
      setSearching(false);
    }
  }

  async function chooseAddress(result: SearchResult) {
    const requestId = ++propertyRequest.current;
    setAddress(result.address);
    setQuery(result.address);
    setResults([]);
    setCoordinates([]); setProperty(null); setDrawing(false);
    if (result.geometry) {
      const [lng, lat] = result.geometry.coordinates;
      setSelectedPoint([lng, lat]);
      mapRef.current?.flyTo({ center: [lng, lat], zoom: 19, duration: 900 });
      addressMarkerRef.current?.remove();
      if (mapRef.current) {
        addressMarkerRef.current = new mapboxgl.Marker({ color: "#456c8a" })
          .setLngLat([lng, lat]).setPopup(new mapboxgl.Popup({ offset: 16 }).setText(result.address))
          .addTo(mapRef.current);
      }
    }
    setMessage("Loading the parcel and planning overlays…");
    if (result.geometry) {
      try {
        const [longitude, latitude] = result.geometry.coordinates;
        const response = await fetch(`${API}/pickering/property?latitude=${latitude}&longitude=${longitude}`);
        if (!response.ok) throw new Error("Property lookup unavailable");
        const data: PropertyContext = await response.json();
        if (requestId !== propertyRequest.current) return;
        setProperty(data);
        if (data.parcels.length === 1) loadParcel(data.parcels[0]);
        else setMessage(data.parcels.length ? "Multiple parcels intersect this address. Select the intended parcel below." : "No cached parcel contains this address. Draw or import its boundary.");
      } catch {
        if (requestId === propertyRequest.current) setMessage("The parcel lookup failed. You can draw or import a boundary and retry the address later.");
      }
    }
  }

  function loadParcel(parcel: PropertyMatch) {
    const geometry = parcel.feature.geometry;
    if (geometry.type !== "Polygon" || geometry.coordinates.length !== 1) {
      setMessage("This parcel has multiple parts or holes. Import a surveyed single boundary for the intended development area."); return;
    }
    const ring = geometry.coordinates[0].slice(0, -1) as [number, number][];
    setCoordinates(ring); setDrawing(false); setBoundarySource(parcel.source_url);
    if (mapRef.current && ring.length) {
      const bounds = new mapboxgl.LngLatBounds(ring[0], ring[0]);
      ring.forEach((point) => bounds.extend(point));
      mapRef.current.fitBounds(bounds, { padding: 60, maxZoom: 19 });
    }
    setMessage(`Loaded ${parcel.layer}. Drag corners to adjust the draft boundary; check it against a current survey.`);
  }

  useEffect(() => {
    const map = mapRef.current;
    if (!mapReady || !map || !manifest?.layers) return;
    const controller = new AbortController();
    const active = manifest.layers.filter((layer) => visibleLayers.includes(`${layer.service}/${layer.layer_id}`) && layer.status === "downloaded");
    const activeIds = new Set(active.map((layer) => `${layer.service}/${layer.layer_id}`));
    for (const layer of manifest.layers) {
      const mapKey = `${layer.service}/${layer.layer_id}`;
      const sourceId = `municipal-${mapKey.replace(/[^a-z0-9]/gi, "-").toLowerCase()}`;
      const layerIds = [`${sourceId}-circle`, `${sourceId}-line`, `${sourceId}-fill`];
      if (!activeIds.has(mapKey)) {
        layerIds.forEach((id) => { if (map.getLayer(id)) map.removeLayer(id); });
        if (map.getSource(sourceId)) map.removeSource(sourceId);
      }
    }
    for (const layer of active) {
      const sourceId = `municipal-${`${layer.service}/${layer.layer_id}`.replace(/[^a-z0-9]/gi, "-").toLowerCase()}`;
      const bounds = map.getBounds();
      if (!bounds) continue;
      const params = new URLSearchParams({
        west: String(bounds.getWest()), south: String(bounds.getSouth()), east: String(bounds.getEast()), north: String(bounds.getNorth()),
      });
      const serviceKey = layer.service.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
      fetch(`${API}/pickering/map-layers/${encodeURIComponent(serviceKey)}/${layer.layer_id}?${params}`, { signal: controller.signal })
        .then(async (response) => {
          if (!response.ok) throw new Error("GIS layer request failed");
          const geojson = await response.json();
          if (controller.signal.aborted || !mapRef.current) return;
          const existing = map.getSource(sourceId) as mapboxgl.GeoJSONSource | undefined;
          if (existing) { existing.setData(geojson); return; }
          map.addSource(sourceId, { type: "geojson", data: geojson });
          const geometryType = layer.geometry_type ?? "esriGeometryPolygon";
          if (geometryType.includes("Point")) {
            map.addLayer({ id: `${sourceId}-circle`, type: "circle", source: sourceId,
              paint: { "circle-color": "#cb6c3e", "circle-radius": 5, "circle-stroke-color": "#fff", "circle-stroke-width": 1.5 } }, "edited-lot-fill");
          } else if (geometryType.includes("Polyline")) {
            map.addLayer({ id: `${sourceId}-line`, type: "line", source: sourceId,
              paint: { "line-color": "#b85f42", "line-width": 2.5 } }, "edited-lot-fill");
          } else {
            map.addLayer({ id: `${sourceId}-fill`, type: "fill", source: sourceId,
              paint: { "fill-color": "#78a78d", "fill-opacity": 0.25 } }, "edited-lot-fill");
            map.addLayer({ id: `${sourceId}-line`, type: "line", source: sourceId,
              paint: { "line-color": "#39765c", "line-width": 1.3 } }, "edited-lot-fill");
          }
        })
        .catch(() => { if (!controller.signal.aborted) setMessage(`Could not load the ${layer.layer} overlay.`); });
    }
    return () => controller.abort();
  }, [manifest, mapReady, selectedPoint, visibleLayers, viewport]);

  async function saveLot() {
    if (coordinates.length < 3) {
      setMessage("Draw a boundary with at least three corners before saving it.");
      return;
    }
    setSaving(true);
    try {
      const response = await fetch(`${API}/pickering/lots`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ address, coordinates, source: boundarySource }) });
      const saved = await response.json();
      if (!response.ok) throw new Error(typeof saved.detail === "string" ? saved.detail : "Boundary validation failed");
      localStorage.setItem("enerzen.pickeringLot", JSON.stringify(saved));
      setMessage(`Lot saved on the server: ${Math.round(saved.area_m2).toLocaleString()} m². Return to the project form to use this boundary.`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "Could not save the lot."); }
    finally { setSaving(false); }
  }

  async function searchReferences(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    try {
      const response = await fetch(`${API}/pickering/references?q=${encodeURIComponent(referenceQuery.trim())}`);
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.detail ?? "Reference search failed");
      setReferences(payload.results ?? []);
      if (!payload.results?.length) setMessage("No text matches yet. Run the server sync to archive and index Pickering's by-law and planning documents.");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Municipal reference search is unavailable.");
    }
  }

  return (
    <main className="mx-auto w-full max-w-7xl px-4 py-8 sm:px-6 lg:px-8">
      <a className="text-sm font-semibold text-emerald-800 underline" href="/">← Back to EnerZen</a>
      <div className="mt-6 grid gap-6 lg:grid-cols-[minmax(0,1fr)_340px]">
        <section className="overflow-hidden rounded-3xl border border-stone-200 bg-white shadow-sm">
          <div className="flex flex-wrap items-start justify-between gap-4 border-b border-stone-100 p-5">
            <div>
              <p className="text-xs font-semibold uppercase tracking-[0.15em] text-emerald-800">Pickering site explorer</p>
              <h1 className="mt-1 text-2xl font-semibold text-stone-950">Find and shape a lot</h1>
              <p className="mt-1 max-w-2xl text-sm text-stone-500">Search a City of Pickering address, draw the lot on the map, and drag its corners to adjust the boundary.</p>
            </div>
    <form onSubmit={searchAddresses} className="relative flex w-full gap-2 sm:w-auto">
              <input className="input min-w-0 flex-1 sm:w-72" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Address or street name" aria-label="Search Pickering addresses" />
              <button className="rounded-xl bg-stone-950 px-4 py-2 text-sm font-semibold text-white disabled:opacity-50" disabled={searching || query.trim().length < 3}>{searching ? "Searching…" : "Search"}</button>
              {results.length > 0 && <div className="absolute left-0 right-0 top-full z-20 mt-2 overflow-hidden rounded-xl border border-stone-200 bg-white shadow-xl">{results.map((result, index) => <button key={`${result.address}-${index}`} type="button" onClick={() => chooseAddress(result)} className="block w-full border-b border-stone-100 px-4 py-3 text-left text-sm hover:bg-emerald-50">{result.address}</button>)}</div>}
            </form>
          </div>
          {TOKEN ? <div ref={containerRef} className="h-[58vh] min-h-[430px] w-full bg-stone-100" aria-label="Interactive Mapbox map" /> : <div className="flex h-[58vh] min-h-[430px] items-center justify-center bg-stone-100 p-8 text-center"><div className="max-w-md"><p className="font-semibold text-stone-800">Mapbox token needed to load the map</p><p className="mt-2 text-sm leading-6 text-stone-500">Set NEXT_PUBLIC_MAPBOX_TOKEN in the server environment and rebuild the web container. Address lookup and the data archive can run without it.</p></div></div>}
          <div className="flex flex-wrap gap-2 border-t border-stone-100 p-4">
            <button type="button" disabled={!mapReady} onClick={() => { setCoordinates([]); setDrawing(true); setMessage("Click the map to place lot corners. Add at least three, then choose Finish boundary."); }} className="rounded-xl border border-stone-300 px-4 py-2 text-sm font-semibold text-stone-700 disabled:opacity-40">Draw / redraw lot</button>
            {drawing && <button type="button" onClick={() => { setDrawing(false); setMessage(coordinates.length < 3 ? "Add at least three corners to form a boundary." : "Boundary ready. Drag the corner handles to adjust it."); }} className="rounded-xl bg-emerald-800 px-4 py-2 text-sm font-semibold text-white">Finish boundary</button>}
            <button type="button" onClick={() => { setCoordinates((current) => current.slice(0, -1)); setMessage("Last boundary corner removed."); }} disabled={!coordinates.length || drawing} className="rounded-xl border border-stone-300 px-4 py-2 text-sm font-semibold text-stone-700 disabled:opacity-40">Undo corner</button>
            <button type="button" onClick={saveLot} disabled={coordinates.length < 3 || drawing} className="rounded-xl bg-stone-950 px-4 py-2 text-sm font-semibold text-white disabled:opacity-40">Use this lot in project</button>
            {message && <p className="basis-full text-xs leading-5 text-stone-600" role="status">{message}</p>}
          </div>
        </section>

        <aside className="space-y-4">
          <section className="rounded-2xl border border-stone-200 bg-white p-5">
            <p className="text-xs font-semibold uppercase tracking-[0.13em] text-stone-400">Selected property</p>
            <p className="mt-2 text-sm font-semibold text-stone-800">{address || "No address selected"}</p>
            <p className="mt-2 text-xs leading-5 text-stone-500">The City GIS address point locates an address. It does not establish the legal property boundary. Use a survey or verified plan to draw the lot.</p>
            {coordinates.length >= 3 && <p className="mt-3 rounded-lg bg-emerald-50 p-3 text-xs text-emerald-900">{coordinates.length} boundary corners · editable by dragging</p>}
          </section>
          <section className="rounded-2xl border border-stone-200 bg-white p-5">
            <div className="flex items-center justify-between gap-2">
              <p className="text-xs font-semibold uppercase tracking-[0.13em] text-stone-400">Loaded GIS layers</p>
              <span className="text-[10px] text-stone-400">{manifest?.layers?.filter((layer) => layer.status === "downloaded").length ?? 0} cached</span>
            </div>
            {manifest?.layers?.some((layer) => layer.status === "downloaded") ? (
              <div className="mt-3 max-h-52 space-y-2 overflow-auto">
                {manifest.layers.filter((layer) => layer.status === "downloaded").map((layer) => {
                  const key = `${layer.service}/${layer.layer_id}`;
                  return <label key={key} className="flex cursor-pointer items-start gap-2 text-xs leading-4 text-stone-700">
                    <input type="checkbox" checked={visibleLayers.includes(key)} onChange={(event) => setVisibleLayers((current) => event.target.checked ? [...current, key] : current.filter((value) => value !== key))} />
                    <span>{layer.layer}<span className="mt-0.5 block text-[10px] text-stone-400">{layer.count?.toLocaleString()} features · {layer.service}</span></span>
                  </label>;
                })}
              </div>
            ) : <p className="mt-3 text-xs leading-5 text-stone-500">No GIS snapshots are cached yet. The server sync archives Pickering address points, buildings, open-space and Official Plan layers.</p>}
            <p className="mt-3 text-[10px] text-stone-400">Retrieved {manifest?.completed_at ? new Date(manifest.completed_at).toLocaleString() : "not synced yet"}</p>
          </section>
          <section className="rounded-2xl border border-stone-200 bg-white p-5">
            <p className="text-xs font-semibold uppercase tracking-[0.13em] text-stone-400">By-law references</p>
            <ul className="mt-3 space-y-2 text-xs leading-5 text-stone-600">
              <li><strong>Pickering Zoning By-law 8149/24</strong>: Schedule 1 for zone and overlays; Sections 4–5 for general and parking rules; zone-specific sections 6–14; Section 15 for exceptions.</li>
              <li>Active amendments and legacy-area exceptions must be checked for the selected address.</li>
              <li>Pickering’s Official Plan Edition 9 and applicable provincial / conservation-authority layers are separate planning checks.</li>
            </ul>
            <p className="mt-3 text-[10px] leading-4 text-amber-800">This MVP does not assign a legal zoning conclusion to a hand-drawn lot. Confirm the zone and exception number in the City map before relying on standards.</p>
            <form onSubmit={searchReferences} className="mt-4 border-t border-stone-100 pt-4">
              <label htmlFor="bylaw-search" className="text-xs font-semibold text-stone-700">Search archived by-laws and planning sources</label>
              <div className="mt-2 flex gap-2">
                <input id="bylaw-search" className="input min-w-0 flex-1" value={referenceQuery} onChange={(event) => setReferenceQuery(event.target.value)} placeholder="e.g. front yard setback" />
                <button type="submit" disabled={referenceQuery.trim().length < 2} className="rounded-lg bg-stone-800 px-3 py-2 text-xs font-semibold text-white disabled:opacity-40">Search</button>
              </div>
            </form>
            {references.length > 0 && <div className="mt-3 max-h-72 space-y-3 overflow-auto">{references.map((hit, index) => <article key={`${hit.source_url}-${index}`} className="rounded-lg bg-stone-50 p-3 text-[10px] leading-4 text-stone-600">
              <a href={hit.source_url} target="_blank" rel="noreferrer" className="font-semibold text-emerald-900 underline">{hit.document} ↗</a>
              <p className="mt-1"><strong>By-law numbers:</strong> {hit.bylaw_numbers.join(", ") || "See source"}</p>
              <p><strong>Sections:</strong> {hit.section_numbers.join(", ") || "See source"}</p>
              <p className="mt-1">…{hit.excerpt}…</p>
            </article>)}</div>}
          </section>
          <section className="rounded-2xl border border-stone-200 bg-white p-5">
            <p className="text-xs font-semibold uppercase tracking-[0.13em] text-stone-400">Official source links</p>
            <div className="mt-3 space-y-2 text-xs">
              <SourceLink href="https://www.pickering.ca/business-building-development/planning-and-development/zoning/" label="Zoning map, by-law, exceptions and amendments" />
              <SourceLink href="https://corporate.pickering.ca/WebLink/DocView.aspx?dbid=1&id=258309&repo=PICKERING" label="Consolidated Zoning By-law 8149/24" />
              <SourceLink href="https://www.pickering.ca/business-building-development/planning-and-development/official-plan/" label="Official Plan Edition 9" />
              <SourceLink href="https://www.pickering.ca/business-building-development/planning-and-development/site-plan-approval/" label="Site Plan Approval" />
              <SourceLink href="https://maps.pickering.ca/arcgisinter/rest/services/public/OpenData/MapServer" label="Pickering Open Data GIS service" />
            </div>
            {manifest?.documents && <details className="mt-4 border-t border-stone-100 pt-3">
              <summary className="cursor-pointer text-xs font-semibold text-stone-700">Archived source register ({manifest.documents.length})</summary>
              <div className="mt-3 max-h-56 space-y-2 overflow-auto text-[10px] leading-4">
                {manifest.documents.map((doc, index) => <a key={`${doc.url}-${index}`} href={doc.url} target="_blank" rel="noreferrer" className="block text-emerald-800 underline">
                  {doc.name} <span className="text-stone-400">· {doc.status ?? "source link"}</span>
                </a>)}
              </div>
            </details>}
          </section>
        </aside>
      </div>
    </main>
  );
}

function SourceLink({ href, label }: { href: string; label: string }) {
  return <a className="block text-emerald-800 underline decoration-emerald-300 underline-offset-2 hover:text-emerald-950" href={href} target="_blank" rel="noreferrer">{label} ↗</a>;
}
