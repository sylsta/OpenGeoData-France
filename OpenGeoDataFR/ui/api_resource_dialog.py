# -*- coding: utf-8 -*-
"""
Dialogue de choix d'une ressource géographique d'API REST (décrite par OpenAPI / Swagger)
et de ses paramètres, pré-remplis à partir du filtre territorial du plugin.
"""

from qgis.PyQt.QtWidgets import (
    QDialog, QVBoxLayout, QFormLayout, QLabel, QComboBox, QLineEdit,
    QDialogButtonBox, QScrollArea, QWidget, QMessageBox, QCheckBox
)

from ..services import openapi_client
from . import qt_compat


class ApiResourceDialog(QDialog):
    """Choix de la ressource, saisie des paramètres et du territoire avant l'import."""

    def __init__(self, item, resources, territory_filter="", bbox_provider=None, parent=None):
        super().__init__(parent)
        self.item = item
        self.resources = resources
        self.bbox_provider = bbox_provider  # territoire -> (minx, miny, maxx, maxy) WGS84 ou None
        self.resource = None
        self.values = {}
        self.territory_filter = (territory_filter or "").strip()
        self._fields = {}

        self.setWindowTitle(f"Importer depuis l'API - {item.title}")
        self.resize(560, 520)
        self._setup_ui()
        self._on_resource_changed(0)

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Ressource géographique :"))
        self.cmb_resource = QComboBox()
        for res in self.resources:
            kind = "GeoJSON" if res["output"] == "geojson" else "points"
            self.cmb_resource.addItem(f"{res['title']} ({res['path']}, {kind})")
        self.cmb_resource.currentIndexChanged.connect(self._on_resource_changed)
        layout.addWidget(self.cmb_resource)

        self.lbl_url = QLabel()
        self.lbl_url.setWordWrap(True)
        self.lbl_url.setStyleSheet("color: #5f6368; font-size: 10px;")
        layout.addWidget(self.lbl_url)

        terr_form = QFormLayout()
        self.txt_territory = QLineEdit(self.territory_filter)
        self.txt_territory.setPlaceholderText("Commune (38185), département (dep:38), région (reg:84), EPCI")
        self.txt_territory.editingFinished.connect(self._refresh_territory_fields)
        terr_form.addRow("Territoire :", self.txt_territory)
        layout.addLayout(terr_form)

        self.chk_clip = QCheckBox("Découper le résultat selon le territoire")
        self.chk_clip.setChecked(bool(self.territory_filter))
        layout.addWidget(self.chk_clip)

        layout.addWidget(QLabel("Paramètres (* obligatoire) :"))
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        layout.addWidget(self.scroll, 1)

        buttons = QDialogButtonBox(qt_compat.ButtonOk | qt_compat.ButtonCancel)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _auto_params(self, res):
        """Paramètres gérés par le plugin (format de sortie et pagination) : non affichés."""
        paging = res.get("paging") or {}
        return {res.get("format_param")} | {paging.get(k) for k in ("page", "size", "offset")}

    def _on_resource_changed(self, index):
        if index < 0 or index >= len(self.resources):
            return
        res = self.resources[index]
        self.lbl_url.setText(res["url"])

        container = QWidget()
        form = QFormLayout(container)
        self._fields = {}
        auto = self._auto_params(res)
        for p in res["params"]:
            if p["name"] in auto:
                continue
            edit = QLineEdit()
            hint = p["description"][:120]
            if p["enum"]:
                hint = "Valeurs : " + ", ".join(p["enum"][:12])
            edit.setPlaceholderText(hint)
            edit.setToolTip(p["description"])
            label = p["name"] + (" *" if p["required"] else "")
            form.addRow(label, edit)
            self._fields[p["name"]] = edit
        self.scroll.setWidget(container)
        self._refresh_territory_fields()

    def _refresh_territory_fields(self):
        """Remplit les paramètres territoriaux à partir du territoire saisi (sauf bbox, calculée à la validation)."""
        res = self.resources[self.cmb_resource.currentIndex()]
        for name in (res.get("territory") or {}).values():
            if name in self._fields:
                self._fields[name].clear()
        for name, value in openapi_client.territory_values(res, self.txt_territory.text()).items():
            if name in self._fields:
                self._fields[name].setText(value)

    def _on_accept(self):
        res = self.resources[self.cmb_resource.currentIndex()]
        values = {name: edit.text().strip() for name, edit in self._fields.items() if edit.text().strip()}
        territory = self.txt_territory.text().strip()

        # Aucun code reconnu par l'API : repli sur l'emprise du territoire si l'API accepte une bbox
        terr_names = set((res.get("territory") or {}).values())
        if territory and not (terr_names & set(values)) and "bbox" in (res.get("territory") or {}) and self.bbox_provider:
            bbox = self.bbox_provider(territory)
            if bbox:
                values.update(openapi_client.territory_values(res, "", bbox=bbox))

        missing = openapi_client.missing_required(res, values)
        if missing:
            QMessageBox.warning(self, "Paramètres manquants", "Renseignez : " + ", ".join(missing))
            return
        if territory and not (terr_names & set(values)):
            # L'API ne filtre pas par territoire : tout est téléchargé (plafonné), puis découpé si demandé
            answer = QMessageBox.question(
                self, "Territoire non filtrable",
                "Cette ressource ne peut pas être filtrée par territoire côté API.\n"
                "Le téléchargement sera plafonné et éventuellement incomplet. Continuer ?")
            if answer != qt_compat.get_enum_val(QMessageBox, 'StandardButton', 'Yes', 16384):
                return

        self.resource = res
        self.values = values
        self.territory_filter = territory if self.chk_clip.isChecked() else ""
        self.accept()
