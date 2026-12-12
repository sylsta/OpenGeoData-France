# -*- coding: utf-8 -*-
"""
Lecture des descripteurs OpenAPI 3 / Swagger 2 des API REST référencées sur data.gouv.fr.
Repère les points d'accès GET qui renvoient des données géographiques (GeoJSON ou coordonnées),
leurs paramètres territoriaux et leur pagination, puis télécharge les entités page par page.
Module sans dépendance QGIS : la fonction de téléchargement est injectée (fetch(url) -> bytes).
"""

import json
import re
import urllib.parse

try:
    import yaml  # facultatif : descripteurs publiés uniquement en YAML
except ImportError:
    yaml = None


GEOJSON_MEDIA = ("geo+json", "geojson")
FORMAT_PARAM_NAMES = ("format", "f", "outputformat", "output_format")

# Noms de paramètres reconnus, par niveau territorial (comparaison en minuscules)
TERRITORY_PARAM_NAMES = {
    "commune": ("code_commune", "code_insee", "codes_insee", "insee", "citycode", "code_commune_insee", "commune", "codecommune"),
    "departement": ("code_departement", "code_dept", "departement", "dep", "code_dep", "codedepartement"),
    "region": ("code_region", "region", "reg", "coderegion"),
    "epci": ("code_epci", "siren_epci", "epci"),
    "bbox": ("bbox", "in_bbox"),
}

PAGE_PARAM_NAMES = ("page",)
SIZE_PARAM_NAMES = ("size", "page_size", "per_page", "limit", "rows")
OFFSET_PARAM_NAMES = ("offset", "start", "startindex")

LON_FIELDS = ("longitude", "lon", "lng", "long", "x", "coordonnee_x", "coord_x")
LAT_FIELDS = ("latitude", "lat", "y", "coordonnee_y", "coord_y")

# Réglages par famille d'API, quand l'heuristique ne suffit pas
FAMILY_RULES = {
    "hubeau.eaufrance.fr": {"page_size": 5000},
}

# Ordre de présentation : référentiels d'objets d'abord, séries de mesures et temps réel en dernier
PREFERRED_WORDS = ("station", "site", "point", "lieu", "equipement", "etablissement", "commune", "zone", "batiment")
DEFERRED_WORDS = ("chronique", "mesure", "observation", "analyse", "resultat", "releve", "historique", "_tr", "temps_reel")

DEFAULT_PAGE_SIZE = 1000
MAX_FEATURES = 50000
MAX_PAGES = 200


class OpenApiError(RuntimeError):
    """Descripteur absent, illisible ou sans ressource géographique exploitable."""


def parse_descriptor(raw):
    """Décode un descripteur JSON (ou YAML si PyYAML est disponible)."""
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else str(raw)
    stripped = text.lstrip()
    if stripped.startswith("<"):
        raise OpenApiError("La documentation de l'API est une page HTML, pas un descripteur OpenAPI.")
    try:
        spec = json.loads(text)
    except ValueError:
        if yaml is None:
            raise OpenApiError("Descripteur YAML non lisible : PyYAML est absent de cette installation QGIS.") from None
        try:
            spec = yaml.safe_load(text)
        except yaml.YAMLError as err:
            raise OpenApiError(f"Descripteur illisible : {err}") from None
    if not isinstance(spec, dict) or not (spec.get("openapi") or spec.get("swagger")):
        raise OpenApiError("Le document n'est pas un descripteur OpenAPI / Swagger.")
    return spec


def _resolve(spec, node, depth=0):
    """Résout une référence interne « #/... » (sur quelques niveaux seulement)."""
    while isinstance(node, dict) and "$ref" in node and depth < 10:
        ref = node["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/"):
            return {}
        target = spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            target = target.get(part, {}) if isinstance(target, dict) else {}
        node = target
        depth += 1
    return node if isinstance(node, dict) else {}


def _schema_fields(spec, schema, depth=0, seen=None):
    """Noms de propriétés (en minuscules) d'un schéma, en descendant dans les tableaux et objets imbriqués."""
    seen = seen if seen is not None else set()
    fields = set()
    if depth > 4 or not isinstance(schema, dict):
        return fields
    ref = schema.get("$ref")
    if ref:
        if ref in seen:
            return fields
        seen.add(ref)
    schema = _resolve(spec, schema)
    for key in ("allOf", "anyOf", "oneOf"):
        for sub in schema.get(key) or []:
            fields |= _schema_fields(spec, sub, depth + 1, seen)
    if isinstance(schema.get("items"), dict):
        fields |= _schema_fields(spec, schema["items"], depth + 1, seen)
    for name, prop in (schema.get("properties") or {}).items():
        fields.add(str(name).lower())
        fields |= _schema_fields(spec, prop, depth + 1, seen)
    return fields


def base_url(spec, descriptor_url=""):
    """URL de base de l'API : servers[0] (OpenAPI 3) ou schemes/host/basePath (Swagger 2)."""
    if spec.get("openapi"):
        servers = spec.get("servers") or []
        url = servers[0].get("url", "") if servers and isinstance(servers[0], dict) else ""
        for name, var in ((servers[0].get("variables") or {}).items() if url else []):
            url = url.replace("{" + name + "}", str((var or {}).get("default", "")))
        return urllib.parse.urljoin(descriptor_url, url) if descriptor_url else url
    host = spec.get("host")
    if not host:
        parsed = urllib.parse.urlparse(descriptor_url)
        host = parsed.netloc
    schemes = spec.get("schemes") or ["https"]
    scheme = "https" if "https" in schemes else schemes[0]
    return f"{scheme}://{host}{spec.get('basePath', '') or ''}"


def _param_info(spec, raw):
    """Paramètre normalisé : nom, emplacement, obligation, type, valeurs permises, défaut, maximum."""
    p = _resolve(spec, raw)
    schema = _resolve(spec, p.get("schema") or {}) if p.get("schema") else p
    items = _resolve(spec, schema.get("items") or {})
    enum = schema.get("enum") or items.get("enum") or []
    return {
        "name": p.get("name", ""),
        "in": p.get("in", "query"),
        "required": bool(p.get("required")),
        "type": schema.get("type", "string"),
        "enum": [str(v) for v in enum],
        "default": schema.get("default"),
        "maximum": schema.get("maximum"),
        "description": (p.get("description") or "").strip(),
    }


def _media_types(spec, op):
    """Types de contenu annoncés pour la réponse 200 d'une opération."""
    medias = list(op.get("produces") or spec.get("produces") or [])
    responses = op.get("responses") or {}
    ok = _resolve(spec, responses.get("200") or responses.get(200) or responses.get("default") or {})
    medias += list((ok.get("content") or {}).keys())
    return [m.lower() for m in medias]


def _response_schemas(spec, op):
    responses = op.get("responses") or {}
    ok = _resolve(spec, responses.get("200") or responses.get(200) or responses.get("default") or {})
    schemas = []
    if ok.get("schema"):
        schemas.append(ok["schema"])
    for content in (ok.get("content") or {}).values():
        if isinstance(content, dict) and content.get("schema"):
            schemas.append(content["schema"])
    return schemas


def _pick(params, names):
    for p in params:
        if p["in"] == "query" and p["name"].lower() in names:
            return p
    return None


def find_geo_resources(spec, descriptor_url=""):
    """
    Liste les points d'accès GET qui renvoient de la géographie.
    Chaque ressource : url, path, title, params, format_value, territory (niveau -> paramètre),
    paging (page/size ou offset/limit), output ('geojson' ou 'points').
    """
    root = base_url(spec, descriptor_url).rstrip("/")
    host = urllib.parse.urlparse(root).netloc.lower()
    rules = FAMILY_RULES.get(host, {})
    resources = []

    for path, item in (spec.get("paths") or {}).items():
        item = _resolve(spec, item)
        op = item.get("get")
        if not isinstance(op, dict) or "{" in path:
            continue  # points d'accès de détail (identifiant dans le chemin) ignorés
        params = [_param_info(spec, p) for p in (item.get("parameters") or []) + (op.get("parameters") or [])]
        params = [p for p in params if p["name"] and p["in"] in ("query", "path")]

        medias = _media_types(spec, op)
        fmt_param = next((p for p in params if p["name"].lower() in FORMAT_PARAM_NAMES), None)
        fmt_value = None
        if fmt_param:
            fmt_value = next((v for v in fmt_param["enum"] if v.lower() in GEOJSON_MEDIA or "geo+json" in v.lower()), None)

        output = None
        if fmt_value or any(any(g in m for g in GEOJSON_MEDIA) for m in medias) or path.lower().endswith(".geojson"):
            output = "geojson"
        else:
            fields = set()
            for schema in _response_schemas(spec, op):
                fields |= _schema_fields(spec, schema)
            if "geometry" in fields and "features" in fields:
                output = "geojson"
            elif fields & set(LON_FIELDS) and fields & set(LAT_FIELDS):
                output = "points"
        if not output or path.lower().endswith(".csv"):
            continue

        territory = {}
        for level, names in TERRITORY_PARAM_NAMES.items():
            p = _pick(params, names)
            if p:
                territory[level] = p["name"]

        paging = {}
        page_p, size_p, offset_p = _pick(params, PAGE_PARAM_NAMES), _pick(params, SIZE_PARAM_NAMES), _pick(params, OFFSET_PARAM_NAMES)
        size_max = (size_p or {}).get("maximum")
        page_size = int(rules.get("page_size") or (size_max if size_max else DEFAULT_PAGE_SIZE))
        if size_max:
            page_size = min(page_size, int(size_max))
        if size_p and page_p:
            paging = {"style": "page", "page": page_p["name"], "size": size_p["name"], "page_size": page_size,
                      "first_page": 0 if (page_p.get("default") == 0) else 1}
        elif size_p and offset_p:
            paging = {"style": "offset", "offset": offset_p["name"], "size": size_p["name"], "page_size": page_size}

        title = (op.get("summary") or op.get("operationId") or path).strip()
        resources.append({
            "url": root + path,
            "path": path,
            "title": title,
            "params": params,
            "format_param": fmt_param["name"] if (fmt_param and fmt_value) else None,
            "format_value": fmt_value,
            "territory": territory,
            "paging": paging,
            "output": output,
        })

    resources.sort(key=resource_rank)
    return resources


def resource_rank(resource):
    """
    Clé de tri : ressources filtrables par territoire, puis séries de mesures et temps réel relégués,
    puis GeoJSON natif, puis noms d'objets (stations, sites...), moins de paramètres obligatoires, chemin.
    """
    last = resource["path"].lower().rstrip("/").rsplit("/", 1)[-1]
    deferred = any(w in last for w in DEFERRED_WORDS)
    preferred = any(w in last for w in PREFERRED_WORDS)
    required = sum(1 for p in resource["params"] if p["required"])
    return (not resource["territory"], deferred, resource["output"] != "geojson", not preferred, required, resource["path"])


def split_territory(territory_filter):
    """Convertit le filtre territorial du plugin (« 38185,dep:38,reg:84,epci:2000... ») en codes par niveau."""
    out = {"commune": [], "departement": [], "region": [], "epci": []}
    for raw in str(territory_filter or "").split(","):
        code = raw.strip()
        low = code.lower()
        if not code or low in ("france", "all", "toutes les échelles"):
            continue
        if low.startswith("reg:"):
            out["region"].append(code[4:].strip())
        elif low.startswith("dep:"):
            out["departement"].append(code[4:].strip())
        elif low.startswith("epci:"):
            out["epci"].append(code[5:].strip())
        elif low.startswith("com:"):
            out["commune"].append(code[4:].strip())
        elif len(code) == 9 and code.isdigit():
            out["epci"].append(code)
        elif len(code) == 5:
            out["commune"].append(code)
        elif len(code) in (2, 3):
            out["departement"].append(code)
    return out


def territory_values(resource, territory_filter, bbox=None):
    """
    Valeurs des paramètres territoriaux de la ressource : le niveau le plus fin disponible,
    sinon l'emprise bbox (minx, miny, maxx, maxy en WGS84) si l'API l'accepte.
    """
    codes = split_territory(territory_filter)
    terr = resource.get("territory") or {}
    for level in ("commune", "epci", "departement", "region"):
        if codes[level] and level in terr:
            return {terr[level]: ",".join(codes[level])}
    if bbox and "bbox" in terr:
        return {terr["bbox"]: ",".join(f"{v:.6f}" for v in bbox)}
    return {}


def missing_required(resource, values):
    """Paramètres obligatoires restés vides (hors pagination et format, gérés automatiquement)."""
    auto = {resource.get("format_param")} | {v for k, v in (resource.get("paging") or {}).items() if k in ("page", "size", "offset")}
    return [p["name"] for p in resource["params"]
            if p["required"] and p["name"] not in auto and not str(values.get(p["name"], "") or p.get("default") or "").strip()]


def _query_url(resource, values, page_index):
    query = {k: v for k, v in values.items() if str(v).strip() != ""}
    if resource.get("format_param"):
        query[resource["format_param"]] = resource["format_value"]
    paging = resource.get("paging") or {}
    if paging.get("style") == "page":
        query[paging["page"]] = paging["first_page"] + page_index
        query[paging["size"]] = paging["page_size"]
    elif paging.get("style") == "offset":
        query[paging["offset"]] = page_index * paging["page_size"]
        query[paging["size"]] = paging["page_size"]
    url = resource["url"]
    for p in resource["params"]:
        if p["in"] == "path" and p["name"] in query:
            url = url.replace("{" + p["name"] + "}", urllib.parse.quote(str(query.pop(p["name"]))))
    sep = "&" if "?" in url else "?"
    return url + sep + urllib.parse.urlencode(query)


def _records(data):
    """Enregistrements d'une réponse JSON non GeoJSON (liste directe ou enveloppe data/results/items)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "results", "items", "records", "features", "content"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def _to_float(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def records_to_features(records):
    """Enregistrements à coordonnées -> entités GeoJSON ponctuelles (attributs simples conservés)."""
    features = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == "Feature":
            features.append(rec)
            continue
        low = {str(k).lower(): k for k in rec}
        lon_key = next((low[f] for f in LON_FIELDS if f in low), None)
        lat_key = next((low[f] for f in LAT_FIELDS if f in low), None)
        lon = _to_float(rec.get(lon_key)) if lon_key else None
        lat = _to_float(rec.get(lat_key)) if lat_key else None
        if lon is None or lat is None or not (-180 <= lon <= 180 and -90 <= lat <= 90):
            continue
        props = {k: v for k, v in rec.items() if not isinstance(v, (dict, list))}
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]}, "properties": props})
    return features


def fetch_features(resource, values, fetch, max_features=MAX_FEATURES, progress_callback=None):
    """
    Télécharge les entités page par page jusqu'à épuisement ou au plafond.
    Retourne (features, plafonné).
    """
    features = []
    seen_first = set()
    paging = resource.get("paging") or {}
    for page_index in range(MAX_PAGES if paging else 1):
        url = _query_url(resource, values, page_index)
        raw = fetch(url)
        head = raw.lstrip()[:1] if raw else b""
        if head in (b"", b"<"):
            if page_index == 0:
                raise OpenApiError("L'API n'a pas renvoyé de JSON.")
            break
        data = json.loads(raw.decode("utf-8-sig"))
        if resource["output"] == "geojson" and isinstance(data, dict) and isinstance(data.get("features"), list):
            page = [f for f in data["features"] if isinstance(f, dict)]
        else:
            page = records_to_features(_records(data))
        if not page:
            break
        # API ignorant la pagination : même première entité, on arrête
        marker = json.dumps(page[0].get("properties") or page[0].get("geometry"), sort_keys=True, default=str)
        if marker in seen_first:
            break
        seen_first.add(marker)
        features.extend(page)
        if progress_callback:
            progress_callback(f"API : {len(features)} entité(s) reçue(s)...")
        if len(features) >= max_features:
            return features[:max_features], True
        if not paging or len(page) < paging["page_size"]:
            break
        if isinstance(data, dict) and "next" in data and not data.get("next"):
            break
    return features, False


def slug(text, max_len=40):
    """Nom de fichier sûr à partir d'un chemin d'API."""
    return (re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_") or "api")[:max_len]
