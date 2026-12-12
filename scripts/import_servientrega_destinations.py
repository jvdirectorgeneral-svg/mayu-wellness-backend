"""Import the destination selector (the origin selector is a different list).

Usage: python scripts/import_servientrega_destinations.py [path to cotizador.html]
"""
import json
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import urlopen

SOURCE = "https://www.servientrega.com.ec/Cotizador/Nacional"
OUTPUT = Path(__file__).resolve().parents[1] / "assets/pharmacy_shipping_destinations.json"

# Municipality of Quito's parish register, plus listed sectors within these parishes.
# Review any new Pichincha destination against the canton boundaries before publishing.
QUITO = set("""ALANGASI|AMAGUANA|CALACALI|CALDERON|CONOCOTO|CUMBAYA|GUAYLLABAMBA|LA ARMENIA|LLANO CHICO|LLANO GRANDE|MIRAVALLE|MONJAS|NANEGALITO|PIFO|PINTAG|POMASQUI|PUEMBO|PUSUQUI|QUINCHE|QUITO|SAN ANTONIO DE PICHINCHA|SAN JOSE DE MORAN|SAN JUAN DE CALDERON|TABABELA|ZAMBISA""".split("|"))
OTHER_PICHINCHA = set("""ALOAG|ALOASI|AYORA|CAYAMBE|CUSUBAMBA|GUACHALA|JUAN MONTALVO|MACHACHI|MEJIA|PEDRO VICENTE MALDONADO|PUERTO QUITO|SAN MIGUEL DE LOS BANCOS|SAN RAFAEL|SANGOLQUI|TABACUNDO|TAMBILLO|UYUMBICHO""".split("|"))
PROVINCES = "Azuay|Bolívar|Cañar|Carchi|Chimborazo|Cotopaxi|El Oro|Esmeraldas|Galápagos|Guayas|Imbabura|Loja|Los Ríos|Manabí|Morona Santiago|Napo|Orellana|Pastaza|Pichincha|Santa Elena|Santo Domingo|Sucumbíos|Tungurahua|Zamora".split("|")


def normalized(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.upper()) if not unicodedata.combining(c))


class Destinations(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = self.option = False
        self.rows = set()
        self.text = ""

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "select":
            self.inside = data.get("id") == "ciudadDestino"
        elif tag == "option" and self.inside:
            self.option = data.get("value", "0") != "0"
            self.text = ""

    def handle_data(self, data):
        if self.option:
            self.text += data

    def handle_endtag(self, tag):
        if tag == "option" and self.option:
            city, province = self.text.strip().rsplit("-", 1)
            self.rows.add((province.strip(), city.strip()))
            self.option = False
        elif tag == "select":
            self.inside = self.option = False


def main():
    page = Path(sys.argv[1]).read_text() if len(sys.argv) > 1 else urlopen(SOURCE, timeout=20).read().decode("utf-8")
    parser = Destinations()
    parser.feed(page)
    province_names = {normalized(name): name for name in PROVINCES}
    province_names.update({"SANTO DOMINGO": "Santo Domingo de los Tsáchilas", "ZAMORA": "Zamora Chinchipe"})
    if {p for p, _ in parser.rows} != set(province_names) or len(parser.rows) < 450:
        raise ValueError("Incomplete or changed destination catalog; review the source.")
    locations = {}
    for province, city in sorted(parser.rows):
        if province == "PICHINCHA" and city not in QUITO | OTHER_PICHINCHA:
            raise ValueError(f"Confirm canton for {city}")
        zone = "coordinar" if province == "GALAPAGOS" else "continental"
        if province == "PICHINCHA":
            zone = "quito" if city in QUITO else "pichincha"
        locations.setdefault(province_names[province], {})[city.title()] = zone
    OUTPUT.write_text(json.dumps(locations, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
