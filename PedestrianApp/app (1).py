
import os
import json
import time
import math
import hashlib
from datetime import datetime

import requests
import polyline


# =========================
# CONFIG
# =========================
SERPAPI_KEY = os.getenv("SERPAPI_KEY", "").strip()
BASE_URL = "https://serpapi.com/search.json"

# Catégories que TU veux (piéton/tourisme/commerce/restaurants)
CATEGORIES = [
    {"label": "monument", "q": "monument"},
    {"label": "attraction touristique", "q": "tourist attraction"},
    {"label": "musée", "q": "museum"},
    {"label": "centre commercial", "q": "shopping mall"},
    {"label": "grand magasin", "q": "department store"},
    {"label": "supermarché", "q": "supermarket"},
    {"label": "café", "q": "cafe"},
    {"label": "restaurant", "q": "restaurant"},
]

# Limites => baisse si tu veux économiser des requêtes
POINTS_LIMIT_PROFILE = 6          # nb de points route pour score "heatmap"
PLACES_PER_POINT_PROFILE = 1      # nb de lieux utilisés pour score route à chaque point

POINTS_LIMIT_PINS = 6             # nb de points route pour pins "lieux"
PLACES_PER_POINT_PINS = 2         # nb de lieux par point

# Filtre pins
CROWD_MIN_FOR_CROWDED_LIST = 70   # >= 70 => bondé
CROWD_MAX_FOR_CALM_LIST = 40      # <= 40 => calme

# Si tu veux voir plus de "lieux calmes", mets CROWD_MAX_FOR_CALM_LIST = 60 par ex.

# Pause entre requêtes (anti 429)
DETAILS_PAUSE = 0.25

# Score route: "mean" (moyenne) ou "max" (éviter pics)
ROUTE_METRIC = "mean"  # "mean" ou "max"


# =========================
# CACHE (disque)
# =========================
CACHE_DIR = "cache"
os.makedirs(CACHE_DIR, exist_ok=True)

CACHE_FILES = {
    "directions": os.path.join(CACHE_DIR, "cache_directions.json"),
    "nearby": os.path.join(CACHE_DIR, "cache_nearby.json"),
    "place": os.path.join(CACHE_DIR, "cache_place_details.json"),
}

TTL = {
    "directions": 7 * 24 * 3600,  # 7 jours
    "nearby": 24 * 3600,          # 1 jour
    "place": 30 * 24 * 3600,      # 30 jours
}

def _load_cache(path):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def _save_cache(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

CACHE = {
    "directions": _load_cache(CACHE_FILES["directions"]),
    "nearby": _load_cache(CACHE_FILES["nearby"]),
    "place": _load_cache(CACHE_FILES["place"]),
}

def _make_key(params: dict) -> str:
    s = json.dumps(params, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def cache_get(cache_name: str, key: str):
    entry = CACHE[cache_name].get(key)
    if not entry:
        return None
    if time.time() - entry["ts"] > TTL[cache_name]:
        return None
    return entry["value"]

def cache_set(cache_name: str, key: str, value):
    CACHE[cache_name][key] = {"ts": time.time(), "value": value}
    _save_cache(CACHE_FILES[cache_name], CACHE[cache_name])


# =========================
# SAFE GET (429 retry)
# =========================
def safe_get(url, params, timeout=60, max_retries=6):
    # On évite de mettre api_key dans la clé du cache
    r = None
    delay = 1
    for i in range(max_retries):
        r = requests.get(url, params=params, timeout=timeout)
        if r.status_code != 429:
            r.raise_for_status()
            return r

        print(f"⚠️ 429 Too Many Requests -> pause {delay}s puis retry...")
        time.sleep(delay)
        delay *= 2  # 1,2,4,8,16,32

    # Si toujours 429
    raise Exception("Trop de 429. Attends 2-5 minutes puis relance.")


# =========================
# DIRECTIONS PIETON (alternatives)
# =========================
def serpapi_directions_pedestrian(start, end, alternatives=True, hl="fr", gl="fr"):
    params = {
        "engine": "google_maps_directions",
        "start_addr": start,
        "end_addr": end,
        "travel_mode": 2,  # 2 = walking
        "hl": hl,
        "gl": gl,
        "api_key": SERPAPI_KEY,
    }
    if alternatives:
        params["alternatives"] = "true"

    key = _make_key({k: v for k, v in params.items() if k != "api_key"})
    cached = cache_get("directions", key)
    if cached:
        print("✅ CACHE directions")
        return cached

    r = safe_get(BASE_URL, params)
    data = r.json()
    cache_set("directions", key, data)
    return data


def downsample_points(points, max_points=40):
    if len(points) <= max_points:
        return points
    step = len(points) / max_points
    out, i = [], 0.0
    while int(i) < len(points) and len(out) < max_points:
        out.append(points[int(i)])
        i += step
    if out[-1] != points[-1]:
        out.append(points[-1])
    return out


def extract_route_points_from_route_obj(route_obj, max_points=60):
    """
    SerpApi directions peut renvoyer:
    - route_obj["overview_polyline"]["points"]
    """
    # polyline
    try:
        pts = polyline.decode(route_obj["overview_polyline"]["points"])
        return downsample_points(pts, max_points=max_points)
    except Exception:
        pass

    # fallback: chercher gps_coordinates
    pts = []

    def walk(obj):
        if isinstance(obj, dict):
            if "gps_coordinates" in obj and isinstance(obj["gps_coordinates"], dict):
                lat = obj["gps_coordinates"].get("latitude")
                lng = obj["gps_coordinates"].get("longitude")
                if lat is not None and lng is not None:
                    pts.append((lat, lng))
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for it in obj:
                walk(it)

    walk(route_obj)
    if not pts:
        raise ValueError("Aucun point trouvé dans une route.")
    return downsample_points(pts, max_points=max_points)


def extract_routes_points_list(directions_json, max_points=60):
    """
    Retourne une liste de routes, chaque route = liste de (lat,lng)
    """
    routes = directions_json.get("routes")
    if isinstance(routes, list) and routes:
        out = []
        for r in routes:
            try:
                out.append(extract_route_points_from_route_obj(r, max_points=max_points))
            except Exception:
                pass
        if out:
            return out

    # fallback: pas de routes => on considère la réponse comme une "route"
    # (rare)
    try:
        return [extract_route_points_from_route_obj(directions_json, max_points=max_points)]
    except Exception:
        raise ValueError("Impossible d'extraire routes depuis directions_json.")


# =========================
# NEARBY PLACES (google_maps search)
# =========================
def serpapi_nearby_places(lat, lng, query="restaurant", zoom=15, hl="fr", gl="fr"):
    params = {
        "engine": "google_maps",
        "q": query,
        "ll": f"@{lat},{lng},{zoom}z",
        "hl": hl,
        "gl": gl,
        "api_key": SERPAPI_KEY,
    }

    key = _make_key({k: v for k, v in params.items() if k != "api_key"})
    cached = cache_get("nearby", key)
    if cached:
        return cached

    r = safe_get(BASE_URL, params)
    data = r.json()
    cache_set("nearby", key, data)
    return data


def extract_places(maps_search_json, max_places=5):
    out = []
    local = maps_search_json.get("local_results")
    if isinstance(local, list):
        for it in local:
            gps = it.get("gps_coordinates") or {}
            out.append({
                "title": it.get("title") or it.get("name"),
                "place_id": it.get("place_id"),
                "data_id": it.get("data_id"),
                "lat": gps.get("latitude"),
                "lng": gps.get("longitude"),
            })

    out = [p for p in out if (p.get("place_id") or p.get("data_id"))]
    return out[:max_places]


# =========================
# PLACE DETAILS (google_maps type=place)
# =========================
def serpapi_place_details(place_id=None, data_id=None, hl="fr", gl="fr"):
    params = {
        "engine": "google_maps",
        "type": "place",
        "hl": hl,
        "gl": gl,
        "api_key": SERPAPI_KEY,
    }
    if place_id:
        params["place_id"] = place_id
    elif data_id:
        params["data_id"] = data_id
    else:
        return None

    key = _make_key({k: v for k, v in params.items() if k != "api_key"})
    cached = cache_get("place", key)
    if cached:
        return cached

    r = safe_get(BASE_URL, params)
    data = r.json()
    cache_set("place", key, data)
    return data


# =========================
# BUSYNESS SCORE (popular_times)
# =========================
def get_busyness_score(place_json, when_dt=None):
    """
    Retourne (score, source):
      - source="live" si live_busyness_score
      - source="typical" si busyness_score
      - source="estimate" sinon (rating/reviews/open)
    """
    if not place_json:
        return None, None
    if not when_dt:
        when_dt = datetime.now()

    pr = (place_json or {}).get("place_results", {})
    popular = pr.get("popular_times")

    # 1) popular_times
    if popular and "graph_results" in popular:
        day_name = when_dt.strftime("%A").lower()  # monday, tuesday...
        hour = when_dt.hour

        graph = popular.get("graph_results", {})
        day_list = graph.get(day_name)

        # Certaines réponses peuvent être indexées différemment => fallback
        if not day_list and isinstance(graph, list) and len(graph) >= 7:
            day_idx = when_dt.weekday()
            day_list = graph[day_idx]

        if isinstance(day_list, dict) and "hours" in day_list:
            day_list = day_list["hours"]

        if isinstance(day_list, list):
            for h in day_list:
                # formats possibles: "hour" ou "time" "8 AM"
                if "hour" in h and h.get("hour") == hour:
                    if "live_busyness_score" in h:
                        return float(h["live_busyness_score"]), "live"
                    if "busyness_score" in h:
                        return float(h["busyness_score"]), "typical"
                if "time" in h and isinstance(h["time"], str):
                    # ex "8 AM"
                    t = h["time"].strip().lower()
                    # on essaie de parser (simple)
                    if "am" in t or "pm" in t:
                        try:
                            raw = t.replace("am", "").replace("pm", "").strip()
                            hh = int(raw)
                            if "pm" in t and hh != 12:
                                hh += 12
                            if "am" in t and hh == 12:
                                hh = 0
                            if hh == hour and "busyness_score" in h:
                                return float(h["busyness_score"]), "typical"
                        except Exception:
                            pass

    # 2) fallback estimation
    rating = pr.get("rating")
    reviews = pr.get("reviews")
    open_state = pr.get("open_state", "")

    score_sum = 0.0
    parts = 0

    if isinstance(rating, (int, float)) and rating > 0:
        score_sum += max(0, min(100, rating * 20))
        parts += 1

    if isinstance(reviews, int) and reviews > 0:
        score_sum += min(100, math.log10(reviews + 1) * 40)
        parts += 1

    if isinstance(open_state, str) and "open" in open_state.lower():
        score_sum += 60
        parts += 1

    if parts > 0:
        return (score_sum / parts), "estimate"

    return None, None


# =========================
# SCORE ROUTE (heat points)
# =========================
def route_heat_profile(route_points, categories, points_limit=6, places_per_point=1):
    """
    Retourne:
      route_score, heat_points, used_points
    heat_points = [{lat,lng,busyness_score,source}]
    """
    pts = downsample_points(route_points, max_points=points_limit)

    cache_details = {}
    heat_points = []
    used = 0

    for (lat, lng) in pts:
        per_point_scores = []

        # on prend 1 lieu par catégorie au max (pour limiter requêtes)
        for cat in categories:
            near = serpapi_nearby_places(lat, lng, query=cat["q"])
            places = extract_places(near, max_places=places_per_point)

            for p in places:
                pid, did = p.get("place_id"), p.get("data_id")
                key = pid or did
                if not key:
                    continue

                if key not in cache_details:
                    cache_details[key] = serpapi_place_details(place_id=pid, data_id=did)
                    time.sleep(DETAILS_PAUSE)

                score, src = get_busyness_score(cache_details[key])
                if score is not None:
                    per_point_scores.append(float(score))
                    break  # on s'arrête au 1er lieu pour cette catégorie

        if per_point_scores:
            used += 1
            point_score = sum(per_point_scores) / len(per_point_scores)
            heat_points.append({
                "lat": lat,
                "lng": lng,
                "busyness_score": point_score,
            })

    if not heat_points:
        return None, [], used

    values = [p["busyness_score"] for p in heat_points]
    if ROUTE_METRIC == "max":
        route_score = max(values)
    else:
        route_score = sum(values) / len(values)

    return route_score, heat_points, used


# =========================
# PINS: lieux bondés + calmes
# =========================
def places_along_route(route_points, categories, points_limit=6, places_per_point=2):
    """
    Retourne une liste de lieux:
      {title, category, lat,lng, busyness_score, source, place_id}
    """
    pts = downsample_points(route_points, max_points=points_limit)
    cache_details = {}
    out = []

    for (lat, lng) in pts:
        for cat in categories:
            near = serpapi_nearby_places(lat, lng, query=cat["q"])
            places = extract_places(near, max_places=places_per_point)

            for p in places:
                pid, did = p.get("place_id"), p.get("data_id")
                key = pid or did
                if not key:
                    continue

                if key not in cache_details:
                    cache_details[key] = serpapi_place_details(place_id=pid, data_id=did)
                    time.sleep(DETAILS_PAUSE)

                score, src = get_busyness_score(cache_details[key])
                if score is None:
                    continue

                out.append({
                    "title": p.get("title"),
                    "category": cat["label"],
                    "lat": p.get("lat"),
                    "lng": p.get("lng"),
                    "busyness_score": float(score),
                    "source": src,
                    "place_id": pid,
                })

    # dédoublonner
    uniq = {}
    for item in out:
        k = item.get("place_id") or (item["title"], item["lat"], item["lng"])
        if k not in uniq or item["busyness_score"] > uniq[k]["busyness_score"]:
            uniq[k] = item

    out = list(uniq.values())
    out.sort(key=lambda x: x["busyness_score"], reverse=True)
    return out


# =========================
# CHOISIR ROUTE LA PLUS CALME (piéton alternatives)
# =========================
def choose_calmest_pedestrian_route(start, end, categories):
    print("=== 1) ITINERAIRE PIETON (alternatives si possible) ===")

    # tentative alternatives
    try:
        dj = serpapi_directions_pedestrian(start, end, alternatives=True)
        routes_list = extract_routes_points_list(dj, max_points=60)
    except Exception as e:
        print("⚠️ alternatives a échoué -> fallback route simple.", e)
        dj = serpapi_directions_pedestrian(start, end, alternatives=False)
        routes_list = extract_routes_points_list(dj, max_points=60)

    print(f"✅ Nb routes candidates reçues: {len(routes_list)}")

    candidates = []
    for idx, route_pts in enumerate(routes_list, 1):
        score, heat_points, used = route_heat_profile(
            route_pts,
            categories=categories,
            points_limit=POINTS_LIMIT_PROFILE,
            places_per_point=PLACES_PER_POINT_PROFILE
        )
        print(f"- Route {idx} -> route_score={score} (metric={ROUTE_METRIC}) used_points={used}")
        candidates.append({
            "route_index": idx,
            "route_points": route_pts,
            "route_score": score,
            "used_points": used,
            "heat_points": heat_points
        })

    ok = [c for c in candidates if c["route_score"] is not None and c["used_points"] > 0]
    if not ok:
        return None, candidates

    best = min(ok, key=lambda x: x["route_score"])
    return best, candidates


# =========================
# MAIN
# =========================
def main():
    if not SERPAPI_KEY:
        print("❌ SERPAPI_KEY manquante. Fais: setx SERPAPI_KEY \"TA_CLE\" puis relance PowerShell.")
        return

    # Change ici ton trajet
    start = "Châtelet, Paris"
    end = "Tour Eiffel, Paris"

    best, candidates = choose_calmest_pedestrian_route(start, end, CATEGORIES)
    if not best:
        print("❌ Impossible de calculer le score route (pas assez de données).")
        return

    print("\n=== 2) SCORE SUR LA MEILLEURE ROUTE ===")
    print("✅ MEILLEUR ITINERAIRE")
    print("route =", best["route_index"])
    print("route_score =", best["route_score"], f"(metric={ROUTE_METRIC})")
    print("used_points =", best["used_points"])

    print("\n=== ROUTE (10 premiers points lat/lng) ===")
    for p in best["route_points"][:10]:
        print(p)

    print("\n=== Heat points (pour heatmap) ===")
    for hp in best["heat_points"][:5]:
        print(f"({hp['lat']},{hp['lng']}) busyness_score={hp['busyness_score']:.1f}")

    # Pins: récupérer lieux le long de la meilleure route
    places = places_along_route(
        best["route_points"],
        categories=CATEGORIES,
        points_limit=POINTS_LIMIT_PINS,
        places_per_point=PLACES_PER_POINT_PINS
    )

    # Liste bondés
    crowded = [p for p in places if p["busyness_score"] >= CROWD_MIN_FOR_CROWDED_LIST]
    crowded.sort(key=lambda x: x["busyness_score"], reverse=True)

    # Liste calmes
    calm = [p for p in places if p["busyness_score"] <= CROWD_MAX_FOR_CALM_LIST]
    calm.sort(key=lambda x: x["busyness_score"])

    print("\n=== 3) LISTE DES LIEUX BONDÉS SUR LA ROUTE (pins) ===")
    if not crowded:
        print(f"Aucun lieu >= {CROWD_MIN_FOR_CROWDED_LIST}. (Baisse CROWD_MIN_FOR_CROWDED_LIST)")
    else:
        for i, c in enumerate(crowded[:20], 1):
            print(f"{i}. [{c['category']}] {c['title']} | busyness_score={c['busyness_score']:.1f} ({c['source']}) | ({c['lat']},{c['lng']})")

    print("\n=== 4) LISTE DES LIEUX LES PLUS CALMES SUR LA ROUTE (pins) ===")
    if not calm:
        print(f"Aucun lieu <= {CROWD_MAX_FOR_CALM_LIST}. (Monte CROWD_MAX_FOR_CALM_LIST ou augmente points)")
    else:
        for i, c in enumerate(calm[:20], 1):
            print(f"{i}. [{c['category']}] {c['title']} | busyness_score={c['busyness_score']:.1f} ({c['source']}) | ({c['lat']},{c['lng']})")

    # Export JSON pour frontend (route + heatmap + pins)
    output = {
        "start": start,
        "end": end,
        "route_metric": ROUTE_METRIC,
        "best": {
            "route_index": best["route_index"],
            "route_score": best["route_score"],
            "used_points": best["used_points"],
            "route_points": best["route_points"],     # pour tracer la route
            "heat_points": best["heat_points"],       # heatmap
        },
        "pins": {
            "crowded": crowded[:50],
            "calm": calm[:50],
        },
        "candidates": [
            {
                "route_index": c["route_index"],
                "route_score": c["route_score"],
                "used_points": c["used_points"],
            } for c in candidates
        ]
    }

    with open("result.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print("\n✅ Fichier result.json créé dans le même dossier.")


if __name__ == "__main__":
    main()
