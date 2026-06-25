"""
nammakasa_scraper.py  —  rebuilt
Scrapes nammakasa.in and emits THREE clean, separate CSV/Excel files:
  1. <base>_reports.csv        — garbage dump reports
  2. <base>_mla.csv            — MLA / politician records
  3. <base>_ward_boundaries.csv — ward GeoJSON properties (no coordinate blobs)
  4. <base>_api_debug.csv      — raw API intercept log (unchanged)
"""

import json
import re
import time
from datetime import datetime

import pandas as pd
from tqdm import tqdm
from playwright.sync_api import sync_playwright


# ── helpers ───────────────────────────────────────────────────────────────────

def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")


def try_parse_json(text):
    try:
        return json.loads(text)
    except Exception:
        return None


def flatten(obj, prefix="", sep="_"):
    """Recursively flatten dicts/lists into a single-level dict."""
    items = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            new_key = f"{prefix}{sep}{k}" if prefix else k
            items.update(flatten(v, new_key, sep))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            new_key = f"{prefix}{sep}{i}" if prefix else str(i)
            items.update(flatten(v, new_key, sep))
    else:
        items[prefix] = obj
    return items


def flatten_no_geometry(obj, prefix="", sep="_"):
    """
    Like flatten() but stops recursing into 'geometry' / 'coordinates' keys.
    This keeps ward boundary *properties* without exploding polygon coordinates
    into thousands of columns.
    """
    items = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            new_key = f"{prefix}{sep}{k}" if prefix else k
            if k in ("geometry", "coordinates"):
                # store a short WKT-like summary instead of exploding
                if isinstance(v, dict) and "type" in v:
                    items[new_key + "_type"] = v.get("type")
                elif isinstance(v, list):
                    items[new_key + "_point_count"] = _count_coords(v)
                else:
                    items[new_key] = str(v)[:200]
            else:
                items.update(flatten_no_geometry(v, new_key, sep))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            new_key = f"{prefix}{sep}{i}" if prefix else str(i)
            items.update(flatten_no_geometry(v, new_key, sep))
    else:
        items[prefix] = obj
    return items


def _count_coords(lst):
    """Rough count of leaf numbers in a nested coordinate list."""
    if not isinstance(lst, list):
        return 1
    return sum(_count_coords(x) for x in lst)


# ── record classifier ─────────────────────────────────────────────────────────

def classify_record(rec: dict) -> str:
    """
    Returns one of: 'report' | 'mla' | 'ward_geojson' | 'unknown'

    Detection rules
    ───────────────
    report      → has 'severity' key  (unique to dump reports)
    mla         → has 'party' key     (unique to politician rows)
    ward_geojson→ has 'type'=='Feature' and a 'geometry' sub-dict
    unknown     → anything else
    """
    if "severity" in rec and rec["severity"] is not None:
        return "report"
    if "party" in rec and rec["party"] is not None:
        return "mla"
    if rec.get("type") == "Feature" and isinstance(rec.get("geometry"), dict):
        return "ward_geojson"
    return "unknown"


# ── scraper ───────────────────────────────────────────────────────────────────

# Columns to keep for each type (in preferred display order)
REPORT_COLS = [
    "id", "created_at", "latitude", "longitude", "address",
    "ward_number_369", "severity", "category", "complaint_type",
    "status", "resolution_status", "resolved_at", "resolved_by_name",
    "resolved_lat", "resolved_lng", "upvote_count", "dispute_status",
    "is_archived", "photo_url", "resolved_photo_url",
]

MLA_COLS = [
    "id", "name", "name_kn", "role", "party", "constituency",
    "phone", "email", "twitter_handle", "active", "created_at", "photo_url",
]

WARD_COLS = [
    "id", "properties_ward_number", "properties_ward_number_369",
    "properties_slug", "properties_ward_name", "properties_ward_name_kn",
    "properties_corporation", "properties_corporation_kn",
    "properties_corporation_id", "properties_corporation_ward_number",
    "properties_zone_name", "properties_zone",
    "properties_assembly_constituency", "properties_assembly_constituency_kn",
    "properties_ac_number", "properties_parliamentary_constituency",
    "properties_ro_division", "properties_aro_subdivision",
    "properties_population_total",
    "properties_center_lat", "properties_center_lng",
    "geometry_type", "geometry_coordinates_point_count",
]


def scrape_nammakasa():
    reports, mlas, wards = [], [], []
    raw_api_responses = []

    log("Starting scraper")

    with sync_playwright() as p:
        log("Launching Chromium")
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        def handle_response(response):
            url = response.url
            content_type = response.headers.get("content-type", "")
            is_data = (
                "json" in content_type
                or "firestore" in url or "firebase" in url
                or "supabase" in url or "/api/" in url
                or any(kw in url.lower() for kw in
                       ("reports", "dumps", "markers", "pins", "mla", "ward"))
            )
            if not is_data:
                return
            try:
                body = response.body()
                text = body.decode("utf-8", errors="replace")
                parsed = try_parse_json(text)
                raw_api_responses.append({
                    "url": url,
                    "status": response.status,
                    "body_preview": text[:500],
                    "parsed": parsed,
                })
                print(f"[API] {response.status} | {len(text):,} bytes | {url[:120]}")
            except Exception as e:
                print(f"[ERR] {url} → {e}")

        page.on("response", handle_response)

        log("Opening site")
        page.goto("https://www.nammakasa.in/", wait_until="domcontentloaded", timeout=60_000)
        log("Waiting 12 s for map data")
        time.sleep(12)

        # Check embedded JS state
        log("Checking JS globals")
        js_data = page.evaluate("""
            () => {
                const candidates = [
                    window.__NEXT_DATA__, window.__NUXT__, window.__APP_STATE__,
                    window.__INITIAL_STATE__, window.reports, window.dumps,
                    window.markers, window.appData,
                ];
                for (const c of candidates) { if (c) return JSON.stringify(c); }
                const nd = document.getElementById('__NEXT_DATA__');
                if (nd) return nd.textContent;
                return null;
            }
        """)
        if js_data:
            parsed_js = try_parse_json(js_data)
            if parsed_js:
                raw_api_responses.append({
                    "url": "js_globals",
                    "status": 200,
                    "body_preview": js_data[:500],
                    "parsed": parsed_js,
                })
                log("Found embedded JS data")

        # Scroll to trigger lazy loads
        log("Scrolling page")
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(2)
        page.evaluate("window.scrollTo(0, 0)")
        time.sleep(2)

        # Scan inline HTML for JSON arrays
        html = page.content()
        log(f"HTML length: {len(html):,}")
        for arr_str in re.findall(r'\[{.*?}\]', html, re.DOTALL)[:10]:
            parsed = try_parse_json(arr_str)
            if parsed and isinstance(parsed, list):
                raw_api_responses.append({
                    "url": "inline_html",
                    "status": 200,
                    "body_preview": arr_str[:500],
                    "parsed": parsed,
                })

        browser.close()

    log(f"Captured {len(raw_api_responses)} API responses — classifying records …")

    seen_ids: set = set()

    for resp in tqdm(raw_api_responses, desc="Processing", unit="resp"):
        parsed = resp.get("parsed")
        if not parsed:
            continue

        # Extract candidate records from whatever structure we got
        candidates = []
        if isinstance(parsed, list):
            candidates = parsed
        elif isinstance(parsed, dict):
            # Direct list values
            for v in parsed.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    candidates.extend(v)
                    break
            # Next.js pageProps
            try:
                for v in (parsed.get("props", {}).get("pageProps", {}) or {}).values():
                    if isinstance(v, list) and v and isinstance(v[0], dict):
                        candidates.extend(v)
                        break
            except Exception:
                pass
            # GeoJSON FeatureCollection
            if parsed.get("type") == "FeatureCollection":
                candidates.extend(parsed.get("features", []))

        for rec in candidates:
            if not isinstance(rec, dict):
                continue

            kind = classify_record(rec)

            # Deduplicate
            uid = (
                rec.get("id") or rec.get("_id") or rec.get("reportId")
                or str(sorted(rec.items()))[:120]
            )
            if uid in seen_ids:
                continue
            seen_ids.add(uid)

            if kind == "report":
                reports.append(rec)
            elif kind == "mla":
                mlas.append(rec)
            elif kind == "ward_geojson":
                # flatten but suppress coordinate explosion
                wards.append(flatten_no_geometry(rec))
            # unknown → discard

    log(f"Reports: {len(reports):,}  |  MLAs: {len(mlas):,}  |  Wards: {len(wards):,}")
    return reports, mlas, wards, raw_api_responses


# ── output ────────────────────────────────────────────────────────────────────

def _keep_cols(df: pd.DataFrame, preferred: list[str]) -> pd.DataFrame:
    """
    Keep only `preferred` cols that actually exist in df,
    then append any remaining columns not in preferred list
    (so nothing is lost).
    """
    existing_preferred = [c for c in preferred if c in df.columns]
    extra = [c for c in df.columns if c not in preferred]
    return df[existing_preferred + extra]


def save_outputs(reports, mlas, wards, raw_responses, base_name):
    outputs = {}

    # ── Reports ──────────────────────────────────────────────────────────────
    if reports:
        rdf = pd.DataFrame(reports)
        rdf = _keep_cols(rdf, REPORT_COLS)
        # Drop geometry / map-style-only columns that leaked in
        drop_pat = re.compile(r'^(geometry|properties_|fields_|paint_|layout_|filter_)')
        rdf = rdf[[c for c in rdf.columns if not drop_pat.match(c)]]
        csv_path = f"{base_name}_reports.csv"
        rdf.to_csv(csv_path, index=False)
        outputs["reports"] = (rdf, csv_path)
        log(f"Reports CSV → {csv_path}  ({len(rdf):,} rows × {len(rdf.columns)} cols)")
    else:
        log("No report records found")

    # ── MLAs ─────────────────────────────────────────────────────────────────
    if mlas:
        mdf = pd.DataFrame(mlas)
        mdf = _keep_cols(mdf, MLA_COLS)
        csv_path = f"{base_name}_mla.csv"
        mdf.to_csv(csv_path, index=False)
        outputs["mla"] = (mdf, csv_path)
        log(f"MLA CSV → {csv_path}  ({len(mdf):,} rows × {len(mdf.columns)} cols)")
    else:
        log("No MLA records found")

    # ── Ward boundaries ───────────────────────────────────────────────────────
    if wards:
        wdf = pd.DataFrame(wards)
        wdf = _keep_cols(wdf, WARD_COLS)
        csv_path = f"{base_name}_ward_boundaries.csv"
        wdf.to_csv(csv_path, index=False)
        outputs["wards"] = (wdf, csv_path)
        log(f"Ward CSV → {csv_path}  ({len(wdf):,} rows × {len(wdf.columns)} cols)")
    else:
        log("No ward records found")

    # ── Excel (all sheets in one file) ────────────────────────────────────────
    excel_path = f"{base_name}.xlsx"
    try:
        with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
            for sheet_name, (df, _) in outputs.items():
                df.to_excel(writer, sheet_name=sheet_name.capitalize(), index=False)
        log(f"Excel → {excel_path}  (sheets: {list(outputs.keys())})")
    except Exception as e:
        log(f"Excel export failed: {e}")

    # ── API debug log ─────────────────────────────────────────────────────────
    debug_path = f"{base_name}_api_debug.csv"
    pd.DataFrame([
        {"url": r["url"], "status": r["status"], "preview": r["body_preview"][:300]}
        for r in raw_responses
    ]).to_csv(debug_path, index=False)
    log(f"Debug CSV → {debug_path}")


# ── entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import time as _time
    start = _time.time()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = f"nammakasa_{ts}"

    rpts, mlas, wards, raw = scrape_nammakasa()
    save_outputs(rpts, mlas, wards, raw, base)

    log(f"Done in {_time.time() - start:.1f} s")