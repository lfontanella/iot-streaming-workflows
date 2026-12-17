"""
Variante di 02_FromSQLtoBlender.py basata sul dizionario bSDD LIMlab/IoT 0.5
https://search.bsdd.buildingsmart.org/uri/LIMlab/IoT/0.5

- Il bSDD fornisce lo SCHEMA: classe SensingDevice (IoTc001), property set e nomi delle proprieta'.
- Le QUERY vengono lette dal modello IFC (aperto in Bonsai, oppure 'ifc_file_name' di
  settings.yaml): proprieta' ServerDataRetrievalQuery del property set SensingDeviceSpecs.
  Il modello viene riletto a ogni aggiornamento. Il locale colorato e' quello che contiene il sensore.
- Solo se nel modello non c'e' nessuna query si usano QUERIES.csv e Sensors.csv.

ServerDataRetrievalQuery deve essere una SELECT (SQLite) che restituisce una colonna 'value'
e comprende l'intervallo di tempo (unix time). Esempio:
    SELECT avg(mvarde) AS value FROM main
    WHERE bctinputid = '459' AND tidpunkt > 1688295600 AND tidpunkt <= 1688302800

Chiavi facoltative in settings.yaml: bsdd_dictionary_uri, bsdd_class_code
"""
print("FILE EFFETTIVO:", __file__)
import bpy
import json
import os
import sqlite3
import urllib.parse
import urllib.request
from pathlib import Path

import colorcet as cc  # registra le palette "cet_*" in matplotlib
import matplotlib as mpl
import pandas as pd
import yaml

debug_on = False  # True: attende il collegamento di VS Code (richiede debugpy)

def settings_folders():
    """Cartelle in cui cercare settings.yaml: viene usata la prima che lo contiene."""
    folders = [os.path.dirname(os.path.abspath(__file__))]
    # Dall'editor di testo di Blender __file__ non e' il percorso reale dello script:
    # si cercano anche la cartella dei testi aperti e quella del file .blend
    folders += [os.path.dirname(bpy.path.abspath(text.filepath)) for text in bpy.data.texts if text.filepath]
    if bpy.data.filepath:
        folders.append(os.path.dirname(bpy.data.filepath))
    return folders


BSDD_API = "https://api.bsdd.buildingsmart.org/api"
BSDD_DICTIONARY_URI = "https://identifier.buildingsmart.org/uri/LIMlab/IoT/0.5"
BSDD_CLASS_CODE = "IoTc001"  # SensingDevice

# Codici bSDD delle proprieta' usate dallo script (i nomi vengono letti dal bSDD)
SENSOR_ID = "IoTp001"
SENSOR_TYPE = "IoTp006"
SERVER_URI = "IoTp013"
SERVER_DATA_QUERY = "IoTp016"
USED_CODES = [SENSOR_ID, SENSOR_TYPE, SERVER_URI, SERVER_DATA_QUERY]

# Tabella e colonne del database locale
DB_TABLE = "main"
DB_COL_SENSOR = "bctinputid"
DB_COL_TIME = "tidpunkt"
DB_COL_VALUE = "mvarde"


def clean(value):
    """Testo ripulito; stringa vuota se il valore manca (il bSDD usa 'None' come segnaposto)."""
    if value is None or pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() == "none" else text


class BsddClass:
    """Proprieta' di una classe bSDD: codice -> nome, property set, obbligatorieta'."""

    def __init__(self, dictionary_uri, class_code, cache_dir):
        self.class_uri = f"{dictionary_uri.rstrip('/')}/class/{class_code}"
        name, version = dictionary_uri.rstrip("/").split("/")[-2:]
        self.cache_file = Path(cache_dir) / f"bsdd_{name}_{version}_{class_code}.json"
        self.properties = {p["propertyCode"]: p for p in self._load()}
        missing = [code for code in USED_CODES if code not in self.properties]
        if missing:
            raise ValueError(f"Proprieta' non presenti in {self.class_uri}: {missing}")

    def _load(self):
        """Scarica dal bSDD; se non raggiungibile usa l'ultima copia salvata."""
        try:
            properties = self._download()
        except (OSError, ValueError) as e:
            if not self.cache_file.exists():
                raise RuntimeError(f"bSDD non raggiungibile e nessuna copia locale: {e}") from e
            print(f"bSDD non raggiungibile ({e}): uso la copia locale {self.cache_file.name}")
            return json.loads(self.cache_file.read_text(encoding="utf-8"))
        self.cache_file.write_text(json.dumps(properties, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"bSDD: lette {len(properties)} proprieta' da {self.class_uri}")
        return properties

    def _download(self):
        properties = []
        while True:
            params = urllib.parse.urlencode(
                {"ClassUri": self.class_uri, "Offset": len(properties), "Limit": 1000})
            request = urllib.request.Request(
                f"{BSDD_API}/Class/Properties/v1?{params}",
                headers={"Accept": "application/json", "User-Agent": "python-bsdd-client"})
            with urllib.request.urlopen(request, timeout=20) as response:
                page = json.load(response)
            items = page.get("classProperties") or []
            properties.extend(items)
            if not items or len(properties) >= page["totalCount"]:
                break
        if not properties:
            raise ValueError(f"nessuna proprieta' per {self.class_uri}")
        return properties

    def name(self, code):
        return self.properties[code]["name"]

    def read_values(self, get_pset):
        """Valori bSDD {codice: testo}; get_pset(nome) restituisce il property set come dict."""
        psets = {name: get_pset(name) or {}
                 for name in {p["propertySet"] for p in self.properties.values()}}
        return {code: clean(psets[p["propertySet"]].get(p["name"]))
                for code, p in self.properties.items()}

    def missing_required(self, values):
        return [p["name"] for code, p in self.properties.items()
                if p.get("isRequired") and not values.get(code)]


class snsr2bim:
    def __init__(self):
        for folder in settings_folders():
            if (Path(folder) / "settings.yaml").exists():
                self.current_dir = folder
                break
        else:
            raise FileNotFoundError("settings.yaml non trovato: copiarlo nella cartella dello script o del file .blend")
        self.value_cache = {}
        self.printed = set()
        self.ifc_file_model = (None, None)  # (data di modifica, modello)

    def read(self):
        folder = Path(self.current_dir)
        with open(folder / "settings.yaml", 'r', encoding='utf-8') as file:
            self.settings_content = yaml.safe_load(file)
        self.export_workbook(folder / self.settings_content.get('excel_file_name', 's_bctinputid.xlsx'))
        self.df_sensors = pd.read_csv(folder / self.settings_content['sensors_file_name'], dtype=str)
        self.df_styles = pd.read_csv(folder / self.settings_content['styles_file_name'])
        self.data_file_pathandname = folder / self.settings_content['data_file_name']
        self.queries_file_pathandname = folder / self.settings_content['queries_file_name']
        self.refresh_interval = self.settings_content['refresh_interval']

        self.bsdd = BsddClass(
            self.settings_content.get('bsdd_dictionary_uri', BSDD_DICTIONARY_URI),
            self.settings_content.get('bsdd_class_code', BSDD_CLASS_CODE),
            folder)

    def export_workbook(self, excel_file):
        """Esporta ogni foglio della cartella di lavoro in un CSV, nella stessa cartella."""
        for sheet_name, df in pd.read_excel(excel_file, sheet_name=None).items():
            csv_file = excel_file.parent / f"{sheet_name}.csv"
            df.to_csv(csv_file, index=False, encoding="utf-8")
            print(f"Creato: {csv_file}")

    def print_once(self, message):
        """Evita di ripetere lo stesso avviso a ogni aggiornamento."""
        if message not in self.printed:
            self.printed.add(message)
            print(message)

    # ---------- Sensori ----------

    def open_ifc(self):
        """Modello aperto in Bonsai/BlenderBIM, altrimenti il file indicato in settings.yaml."""
        for module in ("bonsai", "blenderbim"):
            try:
                tool = __import__(f"{module}.tool", fromlist=["Ifc"])
            except ImportError:
                continue
            model = tool.Ifc.get()
            if model:
                return model
        ifc_file = Path(self.current_dir) / self.settings_content.get('ifc_file_name', '?')
        if ifc_file.is_file():
            mtime = ifc_file.stat().st_mtime
            if self.ifc_file_model[0] != mtime:
                import ifcopenshell
                self.ifc_file_model = (mtime, ifcopenshell.open(str(ifc_file)))
            return self.ifc_file_model[1]
        return None

    def read_ifc_requests(self):
        """Una richiesta per ogni elemento IFC con ServerDataRetrievalQuery compilata."""
        model = self.open_ifc()
        if model is None:
            return []
        import ifcopenshell.util.element as ifc_element
        requests = []
        for element in model.by_type("IfcElement"):
            values = self.bsdd.read_values(lambda pset: ifc_element.get_pset(element, pset))
            if not any(values.values()):
                continue
            label = f"{element.is_a()} {values[SENSOR_ID] or element.GlobalId}"
            missing = self.bsdd.missing_required(values)
            if missing:
                self.print_once(f"{label}: proprieta' bSDD obbligatorie non compilate: {missing}")
            container = ifc_element.get_container(element)
            if container is None:
                self.print_once(f"{label}: non assegnato a un locale, ignorato")
                continue
            if not values[SERVER_DATA_QUERY]:
                self.print_once(f"{label}: {self.bsdd.name(SERVER_DATA_QUERY)} non compilata, ignorato")
                continue
            requests.append({
                "label": f"{values[SENSOR_TYPE]} / {container.Name}",
                "sensor_id": values[SENSOR_ID],
                "sensor_type": values[SENSOR_TYPE],
                "object_name": f"{container.is_a()}/{container.Name}",
                "server_uri": values[SERVER_URI],
                "query": values[SERVER_DATA_QUERY],
                "params": {},
            })
        return requests

    def read_csv_requests(self):
        """Ripiego: richieste da QUERIES.csv, con i sensori di Sensors.csv."""
        df_queries = pd.read_csv(self.queries_file_pathandname, skiprows=2,
                                 dtype={'Sensor - Type': str, 'Sensor - Ref. Position': str})
        df = self.df_sensors
        requests = []
        for _, row in df_queries.iterrows():
            sensor_type = clean(row['Sensor - Type'])
            position = clean(row['Sensor - Ref. Position'])
            sensors = df[(df['title'] == sensor_type) & (df['apartmentnum'] == position)]
            if sensors.empty:
                print(f"{sensor_type} / {position}: sensore non trovato")
                continue
            sensor = sensors.iloc[0]
            requests.append({
                "label": f"{sensor_type} / {position}",
                "sensor_id": clean(sensor['id']),
                "sensor_type": sensor_type,
                "object_name": clean(sensor['IfcEntity_id']),
                "server_uri": self.data_file_pathandname.name,
                "query": f"SELECT avg({DB_COL_VALUE}) AS value FROM {DB_TABLE} WHERE {DB_COL_SENSOR} = :sensor "
                         f"AND {DB_COL_TIME} > :start AND {DB_COL_TIME} <= :stop",
                "params": {"sensor": clean(sensor['id_alias']),
                           "start": float(row['Date and Time - Start']),
                           "stop": float(row['Date and Time - Stop'])},
            })
        return requests

    # ---------- Misure ----------

    def database_path(self, server_uri):
        """ServerURI se e' un file locale, altrimenti il database di settings.yaml."""
        if server_uri and "://" not in server_uri:
            path = Path(self.current_dir) / server_uri
            if path.is_file():
                return path
        self.print_once(f"ServerURI '{server_uri}' non e' un file locale: uso {self.data_file_pathandname.name}")
        return self.data_file_pathandname

    def read_value(self, request):
        query, params = request["query"], request["params"]
        db = self.database_path(request["server_uri"])

        # Il database e' grande: si rilegge solo se cambiano la query o il file
        key = (str(db), db.stat().st_mtime, query, tuple(params.values()))
        if key not in self.value_cache:
            # Sola lettura: la query puo' provenire dal modello IFC
            con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                df = pd.read_sql_query(query, con=con, params=params)
            finally:
                con.close()
            if 'value' not in df.columns:
                raise ValueError(f"la query deve restituire una colonna 'value': {query}")
            value = pd.to_numeric(df['value']).mean()
            self.value_cache[key] = None if pd.isna(value) else float(value)
        return self.value_cache[key]

    # ---------- Visualizzazione ----------

    def get_color(self, sensor_type, value):
        style = self.df_styles[self.df_styles['Code'] == sensor_type]
        if style.empty:
            raise ValueError(f"nessuno stile per '{sensor_type}' in Styles.csv")
        style = style.iloc[0]
        norm = mpl.colors.Normalize(vmin=style['Value_Min'], vmax=style['Value_Max'])
        return mpl.colormaps[style['Palette']](norm(value))

    def apply_color(self, object_name, color_rgb):
        obj = bpy.data.objects.get(object_name)
        if not obj or not obj.data:
            print(f"Oggetto '{object_name}' non trovato in Blender o privo di geometria")
            return
        material_name = object_name + '_material'
        material = bpy.data.materials.get(material_name)
        if not material:
            material = bpy.data.materials.new(name=material_name)
        material.diffuse_color = color_rgb
        obj.data.materials.clear()
        obj.data.materials.append(material)

    def read_queries(self):
        try:
            requests = self.read_ifc_requests()
            if requests:
                print(f"Query lette dal modello IFC: {len(requests)}")
            else:
                requests = self.read_csv_requests()
                print(f"Nessuna query nel modello IFC: uso {self.queries_file_pathandname.name} ({len(requests)})")
        except Exception as e:
            print(f"Errore nella lettura delle query: {e}")
            return
        for request in requests:
            try:
                value = self.read_value(request)
                if value is None:
                    print(f"{request['label']}: nessuna misura nell'intervallo")
                    continue
                print(f"{request['label']}: {self.bsdd.name(SENSOR_ID)}={request['sensor_id']} "
                      f"value={value:.3f} -> {request['object_name']}")
                self.apply_color(request["object_name"], self.get_color(request["sensor_type"], value))
            except Exception as e:
                print(f"{request['label']}: errore: {e}")


#DA mettere in scheduler.py?
def start(snsr2bim):
    snsr2bim.running = True
    def timer():
        if not snsr2bim.running:
            return None
        snsr2bim.read_queries()
        return snsr2bim.refresh_interval
    bpy.app.timers.register(timer)


if __name__ == "__main__":
    sensor2bim = snsr2bim()

    if debug_on:
        try:
            import debugpy
            print('! Debugger ready: Waiting for VS Code on port 5678...', flush=True)
            debugpy.listen(('127.0.0.1', 5678), in_process_debug_adapter=True)
            debugpy.wait_for_client()
            print('Connected')
            debugpy.debug_this_thread()
            debugpy.trace_this_thread(True)
            debugpy.breakpoint()
        except Exception as e:
            print(f"Error in debug inizialization: {e}", flush=True)

    sensor2bim.read()
    start(sensor2bim)
