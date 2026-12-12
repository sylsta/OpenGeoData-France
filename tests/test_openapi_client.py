"""Analyse des descripteurs OpenAPI / Swagger et import paginé des API REST (sans réseau)."""
import io
import json
import urllib.parse

import pytest

from OpenGeoDataFR.services import openapi_client as oa
from OpenGeoDataFR.models import DataItem

# Extrait au format de Hub'Eau Piézométrie (Swagger 2.0)
SWAGGER_HUBEAU = {
    "swagger": "2.0",
    "host": "hubeau.eaufrance.fr",
    "basePath": "/api",
    "schemes": ["https"],
    "paths": {
        "/v1/niveaux_nappes/stations": {"get": {
            "summary": "Lister les stations piézométriques",
            "produces": ["application/json", "application/vnd.geo+json"],
            "parameters": [
                {"name": "format", "in": "query", "type": "string", "enum": ["json", "geojson"], "default": "json"},
                {"name": "code_departement", "in": "query", "type": "array", "items": {"type": "string"}},
                {"name": "code_commune", "in": "query", "type": "array", "items": {"type": "string"}},
                {"name": "bbox", "in": "query", "type": "array", "items": {"type": "number"}},
                {"name": "page", "in": "query", "type": "integer", "default": 1},
                {"name": "size", "in": "query", "type": "integer", "default": 20, "maximum": 20000},
            ],
            "responses": {"200": {"description": "OK"}},
        }},
        "/v1/niveaux_nappes/stations.csv": {"get": {"produces": ["text/csv"], "responses": {"200": {}}}},
        "/v1/niveaux_nappes/chroniques": {"get": {
            "produces": ["application/json"],
            "parameters": [{"name": "code_bss", "in": "query", "type": "string", "required": True}],
            "responses": {"200": {"schema": {"type": "object", "properties": {"data": {"type": "array"}}}}},
        }},
    },
}

# API OpenAPI 3 renvoyant des enregistrements à coordonnées, paginée par offset/limit
OPENAPI3_POINTS = {
    "openapi": "3.0.1",
    "servers": [{"url": "/api/v2"}],
    "paths": {
        "/bornes": {"get": {
            "summary": "Bornes",
            "parameters": [
                {"name": "code_insee", "in": "query", "schema": {"type": "string"}},
                {"name": "offset", "in": "query", "schema": {"type": "integer"}},
                {"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 2}},
                {"name": "annee", "in": "query", "required": True, "schema": {"type": "integer"}},
            ],
            "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Page"}}}}},
        }},
        "/bornes/{id}": {"get": {"responses": {"200": {}}}},
    },
    "components": {"schemas": {
        "Page": {"type": "object", "properties": {"results": {"type": "array", "items": {"$ref": "#/components/schemas/Borne"}}}},
        "Borne": {"type": "object", "properties": {"nom": {"type": "string"}, "lon": {"type": "number"}, "lat": {"type": "number"}}},
    }},
}


def test_swagger2_detection():
    res = oa.find_geo_resources(oa.parse_descriptor(json.dumps(SWAGGER_HUBEAU)))
    assert [r["path"] for r in res] == ["/v1/niveaux_nappes/stations"]
    r = res[0]
    assert r["url"] == "https://hubeau.eaufrance.fr/api/v1/niveaux_nappes/stations"
    assert r["output"] == "geojson"
    assert (r["format_param"], r["format_value"]) == ("format", "geojson")
    assert r["territory"] == {"commune": "code_commune", "departement": "code_departement", "bbox": "bbox"}
    assert r["paging"] == {"style": "page", "page": "page", "size": "size", "page_size": 5000, "first_page": 1}


def test_resource_order_stations_before_realtime():
    # Comme Hub'Eau : chroniques_tr (points, bbox) passe après stations (GeoJSON)
    spec = json.loads(json.dumps(SWAGGER_HUBEAU))
    spec["paths"]["/v1/niveaux_nappes/chroniques_tr"] = {"get": {
        "summary": "Lister les chroniques piézométriques en temps réel",
        "produces": ["application/json"],
        "parameters": [{"name": "bbox", "in": "query", "type": "array", "items": {"type": "number"}}],
        "responses": {"200": {"schema": {"type": "object", "properties": {"data": {"type": "array", "items": {
            "type": "object", "properties": {"longitude": {"type": "number"}, "latitude": {"type": "number"}}}}}}}},
    }}
    paths = [r["path"] for r in oa.find_geo_resources(spec)]
    assert paths == ["/v1/niveaux_nappes/stations", "/v1/niveaux_nappes/chroniques_tr"]


def test_openapi3_points_detection():
    res = oa.find_geo_resources(OPENAPI3_POINTS, "https://exemple.gouv.fr/openapi.json")
    assert len(res) == 1
    r = res[0]
    assert r["url"] == "https://exemple.gouv.fr/api/v2/bornes"
    assert r["output"] == "points"
    assert r["paging"]["style"] == "offset" and r["paging"]["page_size"] == 2
    assert oa.missing_required(r, {}) == ["annee"]
    assert oa.missing_required(r, {"annee": "2025"}) == []


def test_html_documentation_refused():
    with pytest.raises(oa.OpenApiError):
        oa.parse_descriptor(b"<!DOCTYPE html><html></html>")


@pytest.mark.parametrize("tf,expected", [
    ("38185", {"code_commune": "38185"}),
    ("38185,38421", {"code_commune": "38185,38421"}),
    ("dep:38", {"code_departement": "38"}),
    ("reg:84", {}),
])
def test_territory_values(tf, expected):
    res = oa.find_geo_resources(SWAGGER_HUBEAU)[0]
    assert oa.territory_values(res, tf) == expected


def test_territory_bbox_fallback():
    res = oa.find_geo_resources(SWAGGER_HUBEAU)[0]
    assert oa.territory_values(res, "reg:84", bbox=(1.0, 2.0, 3.0, 4.0)) == {"bbox": "1.000000,2.000000,3.000000,4.000000"}


def _fake_points_api(total):
    rows = [{"nom": f"b{i}", "lon": 5.7 + i / 100, "lat": 45.1, "detail": {"x": 1}} for i in range(total)]
    calls = []

    def fetch(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))
        calls.append(q)
        off, lim = int(q["offset"]), int(q["limit"])
        return json.dumps({"results": rows[off:off + lim]}).encode()
    return fetch, calls


def test_fetch_features_offset_paging():
    res = oa.find_geo_resources(OPENAPI3_POINTS, "https://exemple.gouv.fr/openapi.json")[0]
    fetch, calls = _fake_points_api(5)
    feats, capped = oa.fetch_features(res, {"annee": "2025", "code_insee": "38185"}, fetch)
    assert len(feats) == 5 and not capped
    assert [c["offset"] for c in calls] == ["0", "2", "4"]
    assert calls[0]["code_insee"] == "38185"
    assert feats[0]["geometry"] == {"type": "Point", "coordinates": [5.7, 45.1]}
    assert "detail" not in feats[0]["properties"]


def test_fetch_features_cap():
    res = oa.find_geo_resources(OPENAPI3_POINTS, "https://exemple.gouv.fr/openapi.json")[0]
    fetch, _ = _fake_points_api(9)
    feats, capped = oa.fetch_features(res, {"annee": "2025"}, fetch, max_features=3)
    assert len(feats) == 3 and capped


def test_fetch_features_geojson_page_param():
    res = oa.find_geo_resources(SWAGGER_HUBEAU)[0]
    urls = []

    def fetch(url):
        urls.append(url)
        feat = {"type": "Feature", "geometry": {"type": "Point", "coordinates": [5.7, 45.1]}, "properties": {"code": "1"}}
        return json.dumps({"type": "FeatureCollection", "features": [feat]}).encode()
    feats, _ = oa.fetch_features(res, {"code_departement": "38"}, fetch)
    assert len(feats) == 1 and len(urls) == 1
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(urls[0]).query))
    assert q == {"code_departement": "38", "format": "geojson", "page": "1", "size": "5000"}


def test_dataservice_becomes_api_item():
    from OpenGeoDataFR.clients.data_gouv_client import DataGouvClient
    item = DataGouvClient()._parse_dataservice({
        "id": "x", "title": "Hub'Eau - Piézométrie", "base_api_url": "https://hubeau.eaufrance.fr/api",
        "machine_documentation_url": "https://hubeau.eaufrance.fr/api/v1/niveaux_nappes/api-docs",
        "access_type": "open", "organization": {"name": "Hub'eau"},
    })
    assert item.data_type == "api"
    assert item.extra["doc_url"].endswith("/api-docs")
    assert item.extra["format"] == "API REST"


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def test_import_manager_loads_api_layer(tmp_path, monkeypatch):
    from OpenGeoDataFR.services.import_manager import ImportManager
    manager = ImportManager(cache_dir=str(tmp_path))
    res = oa.find_geo_resources(OPENAPI3_POINTS, "https://exemple.gouv.fr/openapi.json")[0]
    fetch, _ = _fake_points_api(3)
    monkeypatch.setattr(manager, "_fetch_url", lambda url, timeout=30: _Resp(fetch(url)))
    item = DataItem("api_x", "API : Bornes test", "test", "api", url="https://exemple.gouv.fr/api/v2",
                    service_type="API", extra={"api_resource": res, "api_values": {"annee": "2025"}})
    ok, msg, layers = manager.import_item(item, target_crs="Native")
    assert ok, msg
    assert len(layers) == 1 and layers[0].featureCount() == 3
    assert layers[0].name() == "Bornes test - Bornes"
