# -*- coding: utf-8 -*-
"""
Catalogue complet de la GéoPlateforme IGN, lu dans les GetCapabilities WFS et WMS raster de data.geopf.fr.
Liste compacte (nom, titre, résumé, mots-clés, CRS) mise en cache en mémoire et sur disque pendant 24 h.
"""

import json
import os
import re
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET  # nosec B405 - DOCTYPE/ENTITY rejetés avant parsing

from ..utils.ssl_helper import fetch_url_bytes

WFS_CAPABILITIES_URL = "https://data.geopf.fr/wfs/ows?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetCapabilities"
WMS_CAPABILITIES_URL = "https://data.geopf.fr/wms-r/ows?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetCapabilities"

CACHE_TTL_S = 24 * 3600
CACHE_DIR = os.path.join(tempfile.gettempdir(), "opengeodata_cache", "catalog")
MAX_RESULTS = 40

RETRY_AFTER_S = 600  # après un échec, pas de nouvel essai pendant 10 min (évite d'attendre à chaque recherche)

_MEMORY = {}  # service -> (horodatage, couches)
_FAILED = {}  # service -> horodatage du dernier échec
_LOCK = threading.Lock()


def normalize(text):
    """Minuscules sans accents, pour la comparaison des mots-clés."""
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return text.lower()


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child_text(elem, name):
    for child in elem:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _crs_code(value):
    """urn:ogc:def:crs:EPSG::2154 ou EPSG:2154 -> EPSG:2154."""
    match = re.search(r"EPSG:+(\d+)", value or "")
    return f"EPSG:{match.group(1)}" if match else "EPSG:4326"


def _safe_root(raw):
    head = raw[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError("GetCapabilities refusé : DOCTYPE/ENTITY présent.")
    return ET.fromstring(raw)  # nosec B314 - DOCTYPE/ENTITY rejetés ci-dessus


def parse_wfs_capabilities(raw):
    """FeatureType WFS 2.0 -> [{name, title, abstract, keywords, crs}]."""
    layers = []
    for ft in _safe_root(raw).iter():
        if _local(ft.tag) != "FeatureType":
            continue
        name = _child_text(ft, "Name")
        if not name:
            continue
        keywords = [(k.text or "").strip() for k in ft.iter() if _local(k.tag) == "Keyword" and k.text]
        layers.append({
            "name": name,
            "title": _child_text(ft, "Title") or name,
            "abstract": _child_text(ft, "Abstract")[:500],
            "keywords": keywords[:20],
            "crs": _crs_code(_child_text(ft, "DefaultCRS") or _child_text(ft, "DefaultSRS")),
        })
    return layers


def parse_wms_capabilities(raw):
    """Couches WMS 1.3.0 nommées (les couches de regroupement sans Name sont ignorées)."""
    layers = []
    for lyr in _safe_root(raw).iter():
        if _local(lyr.tag) != "Layer":
            continue
        name = _child_text(lyr, "Name")
        if not name:
            continue
        keywords = [(k.text or "").strip() for k in lyr.iter() if _local(k.tag) == "Keyword" and k.text]
        crs_list = [(c.text or "").strip() for c in lyr if _local(c.tag) == "CRS"]
        crs = "EPSG:3857" if "EPSG:3857" in crs_list else (_crs_code(crs_list[0]) if crs_list else "EPSG:3857")
        layers.append({
            "name": name,
            "title": _child_text(lyr, "Title") or name,
            "abstract": _child_text(lyr, "Abstract")[:500],
            "keywords": keywords[:20],
            "crs": crs,
        })
    return layers


def _load(service, url, parser, fetch, cache_dir):
    """Couches d'un service : mémoire, puis disque (< 24 h), puis téléchargement."""
    now = time.time()
    with _LOCK:
        cached = _MEMORY.get(service)
        if cached and now - cached[0] < CACHE_TTL_S:
            return cached[1]

    cache_file = os.path.join(cache_dir, f"geopf_{service}.json")
    layers = None
    if os.path.exists(cache_file) and now - os.path.getmtime(cache_file) < CACHE_TTL_S:
        try:
            with open(cache_file, encoding="utf-8") as f_in:
                layers = json.load(f_in)
        except (OSError, ValueError):
            layers = None
    if layers is None:
        layers = parser(fetch(url, timeout_ms=30000))
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f_out:
                json.dump(layers, f_out, ensure_ascii=False)
        except OSError:
            pass  # cache disque facultatif
    with _LOCK:
        _MEMORY[service] = (now, layers)
    return layers


def load_catalog(fetch=None, cache_dir=None):
    """Catalogue complet : {'wfs': [...], 'wms': [...]} ; un service en échec est simplement absent."""
    fetch = fetch or fetch_url_bytes
    cache_dir = cache_dir or CACHE_DIR
    catalog, errors = {}, []
    for service, url, parser in (("wfs", WFS_CAPABILITIES_URL, parse_wfs_capabilities),
                                 ("wms", WMS_CAPABILITIES_URL, parse_wms_capabilities)):
        if time.time() - _FAILED.get(service, 0) < RETRY_AFTER_S:
            catalog[service] = []
            continue
        try:
            catalog[service] = _load(service, url, parser, fetch=fetch, cache_dir=cache_dir)
        except Exception as err:  # noqa: BLE001 - l'autre service reste utilisable
            _FAILED[service] = time.time()
            catalog[service] = []
            errors.append(f"{service.upper()} : {err}")
    return catalog, errors


def search(catalog, query, exclude_names=(), max_results=MAX_RESULTS):
    """
    Couches dont le nom, le titre, le résumé ou les mots-clés contiennent TOUS les mots de la requête.
    Les correspondances dans le titre ou le nom passent en premier.
    """
    words = [w for w in normalize(query).split() if len(w) > 2]
    if not words:
        return []
    excluded = {n.upper() for n in exclude_names}
    scored = []
    for service in ("wfs", "wms"):
        for layer in catalog.get(service) or []:
            if layer["name"].upper() in excluded:
                continue
            head = normalize(layer["title"] + " " + layer["name"])
            body = head + " " + normalize(layer["abstract"] + " " + " ".join(layer["keywords"]))
            if not all(w in body for w in words):
                continue
            score = sum(1 for w in words if w in head)
            scored.append((-score, layer["title"], service, layer))
    scored.sort(key=lambda s: (s[0], s[1]))
    return [(service, layer) for _, _, service, layer in scored[:max_results]]
