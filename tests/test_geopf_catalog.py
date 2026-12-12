"""Catalogue GéoPlateforme : lecture des GetCapabilities, cache 24 h et recherche (sans réseau)."""
import pytest

from OpenGeoDataFR.clients import geopf_catalog as cat
from OpenGeoDataFR.clients.geoplateforme_client import GeoplateformeClient

WFS_CAPS = b"""<?xml version="1.0" encoding="UTF-8"?>
<wfs:WFS_Capabilities version="2.0.0" xmlns:wfs="http://www.opengis.net/wfs/2.0" xmlns:ows="http://www.opengis.net/ows/1.1">
  <wfs:FeatureTypeList>
    <wfs:FeatureType>
      <wfs:Name>RPG.LATEST:parcelles_graphiques</wfs:Name>
      <wfs:Title>Registre parcellaire graphique : parcelles d\xc3\xa9clar\xc3\xa9es</wfs:Title>
      <wfs:Abstract>Parcelles agricoles d\xc3\xa9clar\xc3\xa9es par les exploitants.</wfs:Abstract>
      <ows:Keywords><ows:Keyword>agriculture</ows:Keyword></ows:Keywords>
      <wfs:DefaultCRS>urn:ogc:def:crs:EPSG::2154</wfs:DefaultCRS>
    </wfs:FeatureType>
    <wfs:FeatureType>
      <wfs:Name>BDTOPO_V3:batiment</wfs:Name>
      <wfs:Title>B\xc3\xa2timent</wfs:Title>
      <wfs:DefaultCRS>urn:ogc:def:crs:EPSG::4326</wfs:DefaultCRS>
    </wfs:FeatureType>
    <wfs:FeatureType>
      <wfs:Name>BDCARTO_V5:troncon_de_route</wfs:Name>
      <wfs:Title>Tron\xc3\xa7on de route</wfs:Title>
      <wfs:Abstract>Routes de la BD CARTO, utile pour l'agriculture ? non.</wfs:Abstract>
    </wfs:FeatureType>
  </wfs:FeatureTypeList>
</wfs:WFS_Capabilities>"""

WMS_CAPS = b"""<?xml version="1.0" encoding="UTF-8"?>
<WMS_Capabilities version="1.3.0" xmlns="http://www.opengis.net/wms">
  <Capability><Layer><Title>Racine</Title>
    <Layer><Name>OCSGE.COUVERTURE</Name><Title>OCS GE - Couverture du sol</Title>
      <Abstract>Occupation du sol \xc3\xa0 grande \xc3\xa9chelle.</Abstract><CRS>EPSG:2154</CRS><CRS>EPSG:3857</CRS></Layer>
  </Layer></Capability>
</WMS_Capabilities>"""


@pytest.fixture(autouse=True)
def _empty_memory():
    cat._MEMORY.clear()
    cat._FAILED.clear()
    yield
    cat._MEMORY.clear()
    cat._FAILED.clear()


def _fetch_counter():
    calls = []

    def fetch(url, timeout_ms=0):
        calls.append(url)
        return WFS_CAPS if "WFS" in url else WMS_CAPS
    return fetch, calls


def test_parse_wfs():
    layers = cat.parse_wfs_capabilities(WFS_CAPS)
    assert [lyr["name"] for lyr in layers] == ["RPG.LATEST:parcelles_graphiques", "BDTOPO_V3:batiment", "BDCARTO_V5:troncon_de_route"]
    assert layers[0]["crs"] == "EPSG:2154"
    assert layers[0]["keywords"] == ["agriculture"]


def test_parse_wms_skips_group_layers():
    layers = cat.parse_wms_capabilities(WMS_CAPS)
    assert [lyr["name"] for lyr in layers] == ["OCSGE.COUVERTURE"]
    assert layers[0]["crs"] == "EPSG:3857"


def test_doctype_refused():
    with pytest.raises(ValueError):
        cat.parse_wfs_capabilities(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x/>')


def test_search_all_words_accents_and_ranking(tmp_path):
    fetch, _ = _fetch_counter()
    catalog, errors = cat.load_catalog(fetch=fetch, cache_dir=str(tmp_path))
    assert not errors
    assert [lyr["name"] for _, lyr in cat.search(catalog, "parcelles declarees")] == ["RPG.LATEST:parcelles_graphiques"]
    # « agriculture » : titre/mot-clé du RPG avant le simple résumé de la BD CARTO
    found = [lyr["name"] for _, lyr in cat.search(catalog, "agriculture")]
    assert found == ["RPG.LATEST:parcelles_graphiques", "BDCARTO_V5:troncon_de_route"]
    assert cat.search(catalog, "batiment", exclude_names=["BDTOPO_V3:batiment"]) == []
    assert [s for s, _ in cat.search(catalog, "occupation sol")] == ["wms"]


def test_disk_cache_reused(tmp_path):
    fetch, calls = _fetch_counter()
    cat.load_catalog(fetch=fetch, cache_dir=str(tmp_path))
    cat._MEMORY.clear()
    cat.load_catalog(fetch=fetch, cache_dir=str(tmp_path))
    assert len(calls) == 2  # un seul téléchargement par service


def test_service_failure_is_isolated(tmp_path):
    def fetch(url, timeout_ms=0):
        if "WMS" in url:
            raise RuntimeError("hors ligne")
        return WFS_CAPS
    catalog, errors = cat.load_catalog(fetch=fetch, cache_dir=str(tmp_path))
    assert catalog["wms"] == [] and len(catalog["wfs"]) == 3
    assert errors and errors[0].startswith("WMS")
    # Nouvel essai différé : pas de second appel au service en échec
    _, errors = cat.load_catalog(fetch=fetch, cache_dir=str(tmp_path))
    assert errors == []


def test_client_items(tmp_path, monkeypatch):
    fetch, _ = _fetch_counter()
    monkeypatch.setattr(cat, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cat, "fetch_url_bytes", fetch)
    items = GeoplateformeClient().search("registre parcellaire")
    rpg = [i for i in items if i.extra["layer_name"] == "RPG.LATEST:parcelles_graphiques"]
    assert len(rpg) == 1
    assert rpg[0].data_type == "wfs" and rpg[0].extra["wfs_url"] == GeoplateformeClient.WFS_URL
    assert rpg[0].crs == "EPSG:2154"
