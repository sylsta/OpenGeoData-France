"""
Audit de couverture : parcourt les API (dataservices) de data.gouv.fr, lit leur descripteur OpenAPI
et compte celles dont au moins une ressource géographique est détectée par le plugin.

    python scripts/audit_api.py [--csv audit_api.csv] [--max 0]

Sans dépendance QGIS (PyYAML facultatif pour les descripteurs YAML).
"""
import argparse
import csv
import importlib.util
import json
import os
import sys
import urllib.request
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASERVICES_URL = "https://www.data.gouv.fr/api/1/dataservices/?page_size=100&page={page}"
USER_AGENT = "OpenGeoDataFR-audit/1.0"


def _load_openapi_client():
    # Chargement direct du module, sans importer le paquet du plugin (qui dépend de QGIS)
    path = os.path.join(ROOT, "OpenGeoDataFR", "services", "openapi_client.py")
    spec = importlib.util.spec_from_file_location("openapi_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fetch(url, timeout=20):
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"URL non HTTP : {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, */*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - schéma vérifié ci-dessus
        return resp.read(50 * 1024 ** 2)


def iter_dataservices(limit=0):
    page, count = 1, 0
    while True:
        data = json.loads(fetch(DATASERVICES_URL.format(page=page)))
        for svc in data.get("data") or []:
            yield svc
            count += 1
            if limit and count >= limit:
                return
        if not data.get("next_page"):
            return
        page += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--csv", default="audit_api.csv", help="fichier de détail (une ligne par API)")
    parser.add_argument("--max", type=int, default=0, help="nombre maximal d'API à examiner (0 = toutes)")
    args = parser.parse_args()
    oa = _load_openapi_client()

    stats = Counter()
    rows = []
    for svc in iter_dataservices(args.max):
        title = svc.get("title", "")
        doc_url = svc.get("machine_documentation_url") or ""
        access = svc.get("access_type") or "open"
        status, resources, detail = "", [], ""
        if access != "open":
            status = "restreinte"
        elif not doc_url:
            status = "sans_descripteur"
        else:
            try:
                resources = oa.find_geo_resources(oa.parse_descriptor(fetch(doc_url)), doc_url)
                status = "geo" if resources else "non_geo"
            except Exception as err:  # noqa: BLE001 - l'audit continue quoi qu'il arrive
                status, detail = "descripteur_illisible", str(err)[:200]
        stats[status] += 1
        rows.append({
            "titre": title,
            "statut": status,
            "ressources_geo": len(resources),
            "filtrables_territoire": sum(1 for r in resources if r["territory"]),
            "exemples": " | ".join(r["path"] for r in resources[:3]),
            "descripteur": doc_url,
            "detail": detail,
        })
        print(f"[{status:>21}] {title}", file=sys.stderr)

    with open(args.csv, "w", newline="", encoding="utf-8") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=list(rows[0].keys()) if rows else ["titre"])
        writer.writeheader()
        writer.writerows(rows)

    total = sum(stats.values())
    print(f"\n{total} API examinées")
    for status, n in stats.most_common():
        print(f"  {status:<22} {n:>5}  ({100 * n / max(total, 1):.0f} %)")
    print(f"Détail : {args.csv}")


if __name__ == "__main__":
    main()
