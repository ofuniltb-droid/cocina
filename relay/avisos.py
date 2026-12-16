#!/usr/bin/env python3
"""Mensajero de O Funil Cocina.

Lo ejecuta GitHub Actions cada pocos minutos. Lee la app (Firestore) y manda
por ntfy:
  1. Los mensajes que la app deja en la cola (config/cola): avisos de pedidos
     para los jefes, la parte ntfy del aviso importante y las pruebas.
  2. Los avisos para el equipo (avisos con eq = 'pend'), pero solo cuando el
     equipo está trabajando: un día que se abre según el Calendario y a partir
     de la hora de entrada de esa temporada (invierno o verano).
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PROJECT = "ofunil-cocina"
KEY = "AIzaSyBmmAxQIk2oYLu5B_WzKdl5Cg6USKybbfo"
BASE = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents"
APP = "https://ofuniltb-droid.github.io/cocina/"
TZ = ZoneInfo("Europe/Madrid")
DIAS = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]  # weekday() de Python
TEMP = {"invierno": ["jueves", "viernes", "sabado", "domingo"],
        "verano": ["lunes", "martes", "miercoles", "jueves", "viernes"]}


def http(method, url, body=None, headers=None):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        txt = r.read().decode()
        return json.loads(txt) if txt.strip() else {}


def fv(v):
    """Valor de Firestore REST a Python."""
    if "stringValue" in v: return v["stringValue"]
    if "integerValue" in v: return int(v["integerValue"])
    if "doubleValue" in v: return float(v["doubleValue"])
    if "booleanValue" in v: return v["booleanValue"]
    if "nullValue" in v: return None
    if "timestampValue" in v: return v["timestampValue"]
    if "mapValue" in v: return {k: fv(x) for k, x in v["mapValue"].get("fields", {}).items()}
    if "arrayValue" in v: return [fv(x) for x in v["arrayValue"].get("values", [])]
    return None


def get_doc(path):
    try:
        d = http("GET", f"{BASE}/{path}?key={KEY}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return {k: fv(x) for k, x in d.get("fields", {}).items()}


def patch(path, fields, mask):
    q = "&".join("updateMask.fieldPaths=" + urllib.parse.quote(m) for m in mask)
    body = {"fields": fields}
    http("PATCH", f"{BASE}/{path}?key={KEY}&{q}", body)


def query_eq_pend():
    body = {"structuredQuery": {"from": [{"collectionId": "avisos"}],
            "where": {"fieldFilter": {"field": {"fieldPath": "eq"}, "op": "EQUAL", "value": {"stringValue": "pend"}}}}}
    res = http("POST", f"{BASE}:runQuery?key={KEY}", body)
    out = []
    for r in res:
        d = r.get("document")
        if d:
            a = {k: fv(x) for k, x in d.get("fields", {}).items()}
            a["_id"] = d["name"].rsplit("/", 1)[-1]
            out.append(a)
    return out


def ntfy(msg):
    body = {k: v for k, v in msg.items() if k in ("topic", "title", "message", "tags", "priority", "click") and v not in (None, "", [])}
    if "priority" in body:
        body["priority"] = int(body["priority"])
    http("POST", "https://ntfy.sh/", body)


# ---------- calendario (igual que en la app) ----------
def per_de(cal, iso):
    return [p for p in (cal.get("periodos") or []) if p.get("desde", "") <= iso <= p.get("hasta", "")]


def temp_de(cal, iso):
    s = [p for p in per_de(cal, iso) if p.get("tipo") != "cerrado"]
    return s[-1]["tipo"] if s else (cal.get("temporada") or "invierno")


def d_ov(cal, iso):
    x = (cal.get("dias") or {}).get(iso)
    if not x:
        return None
    return {"t": x, "n": ""} if isinstance(x, str) else x


def abre(cal, d):
    iso = d.strftime("%Y-%m-%d")
    ov = d_ov(cal, iso)
    if ov and ov.get("t") == "abre": return True
    if ov and ov.get("t") == "cierra": return False
    if any(p.get("tipo") == "cerrado" for p in per_de(cal, iso)): return False
    t = temp_de(cal, iso)
    return DIAS[d.weekday()] in TEMP.get(t, TEMP["invierno"])


def hora_entrada(cfg, cal, d):
    iso = d.strftime("%Y-%m-%d")
    h = cfg.get("horaEntradaVerano") if temp_de(cal, iso) == "verano" else None
    h = h or cfg.get("horaEntrada") or "15:30"
    try:
        hh, mm = [int(x) for x in h.split(":")]
    except Exception:
        hh, mm = 15, 30
    return d.replace(hour=hh, minute=mm, second=0, microsecond=0)


def en_turno(cfg, cal, now):
    return abre(cal, now) and now >= hora_entrada(cfg, cal, now)


# ---------- trabajo ----------
def main():
    now = datetime.now(TZ)
    now_ms = int(time.time() * 1000)
    cfg = get_doc("config/general") or {}
    cal = get_doc("config/calendario") or {}
    errores = 0

    # 1. Cola de mensajes
    cola = (get_doc("config/cola") or {}).get("msgs") or {}
    for mid, m in sorted(cola.items(), key=lambda kv: (kv[1] or {}).get("ts", 0)):
        try:
            if m and m.get("topic") and now_ms - int(m.get("ts") or now_ms) < 6 * 3600 * 1000:
                ntfy(m)
                print("enviado de la cola:", m.get("title"))
            else:
                print("descartado de la cola (viejo o vacío):", mid)
            patch("config/cola", {}, [f"msgs.`{mid}`"])
        except Exception as e:
            errores += 1
            print("ERROR cola", mid, e, file=sys.stderr)

    # 2. Avisos para el equipo
    topic = cfg.get("ntfyEq")
    if topic:
        pend = [a for a in query_eq_pend() if a.get("estado") != "hecho"]
        turno = en_turno(cfg, cal, now)
        print(f"avisos pendientes para el equipo: {len(pend)} · en turno: {turno} · {now:%A %d/%m %H:%M}")
        if pend and turno:
            pend.sort(key=lambda a: a.get("ts") or 0)
            lineas = []
            for a in pend:
                f = a.get("fotos") or []
                lineas.append("• " + (a.get("texto") or "") + (f" (📷 {len(f)})" if f else ""))
            n = len(pend)
            try:
                ntfy({"topic": topic,
                      "title": "Tienes un aviso en la app de cocina, ábrela" if n == 1 else f"Tienes {n} avisos en la app de cocina, ábrela",
                      "message": ("\n".join(lineas))[:3500] + "\n\nToca aquí para abrir la app.",
                      "tags": ["clipboard"], "priority": 4, "click": APP + "#avisos"})
                for a in pend:
                    patch("avisos/" + a["_id"], {"eq": {"stringValue": "ok"}, "eqTs": {"integerValue": str(now_ms)}}, ["eq", "eqTs"])
                print("avisos enviados al equipo:", n)
            except Exception as e:
                errores += 1
                print("ERROR equipo", e, file=sys.stderr)

    # Marca de vida, para que la app sepa que el mensajero funciona
    try:
        patch("config/general", {"relayTs": {"integerValue": str(now_ms)}}, ["relayTs"])
    except Exception as e:
        print("ERROR relayTs", e, file=sys.stderr)
    return 1 if errores else 0


if __name__ == "__main__":
    sys.exit(main())
