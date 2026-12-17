#!/usr/bin/env python3
"""Mensajero de O Funil Cocina.

Lo ejecuta GitHub Actions cada pocos minutos. Lee la app (Firestore) y manda
por ntfy:
  1. Los mensajes que la app deja en la cola (config/cola): avisos de pedidos
     para los jefes, la parte ntfy del aviso importante y las pruebas.
  2. Los avisos para el equipo (avisos con eq = 'pend'), pero solo cuando el
     equipo está trabajando: un día que se abre según el Calendario y a partir
     de la hora de entrada. Cada aviso va a su sitio según "area":
     cocina (tema ntfyEq, hora de entrada de cocina), sala (tema ntfySala,
     hora de entrada de sala de ese día) o ambos.
  3. El recordatorio del pan (recPan): a su hora, la noche antes de cada día
     que se abre, una vez al día.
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


def hhmm(h):
    try:
        a, b = [int(x) for x in str(h).split(":")]
        if 0 <= a < 24 and 0 <= b < 60:
            return f"{a:02d}:{b:02d}"
    except Exception:
        pass
    return None


def hora_sala(cfg, cal, d):
    """Hora de entrada de sala ese día (por temporada y día de la semana)."""
    tp = "verano" if temp_de(cal, d.strftime("%Y-%m-%d")) == "verano" else "invierno"
    hs = ((cfg.get("horaSala") or {}).get(tp)) or {}
    h = hhmm(hs.get(DIAS[d.weekday()]))
    if not h:
        vals = sorted(x for x in (hhmm(v) for v in hs.values()) if x)
        h = vals[0] if vals else None
    if not h:
        return hora_entrada(cfg, cal, d)
    hh, mm = [int(x) for x in h.split(":")]
    return d.replace(hour=hh, minute=mm, second=0, microsecond=0)


def en_turno_sala(cfg, cal, now):
    return abre(cal, now) and now >= hora_sala(cfg, cal, now)


def lineas_de(avs):
    out = []
    for a in avs:
        f = a.get("fotos") or []
        out.append("• " + (a.get("texto") or "") + (f" (📷 {len(f)})" if f else ""))
    return out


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

    # 2. Avisos para el equipo (cocina y sala)
    pend = [a for a in query_eq_pend() if a.get("estado") != "hecho"]
    pend.sort(key=lambda a: a.get("ts") or 0)
    areas = {
        "C": {"topic": cfg.get("ntfyEq"), "turno": en_turno(cfg, cal, now), "campo": "eqC",
              "uno": "Tienes un aviso en la app de cocina, ábrela", "varios": "Tienes {n} avisos en la app de cocina, ábrela"},
        "S": {"topic": cfg.get("ntfySala"), "turno": en_turno_sala(cfg, cal, now), "campo": "eqS",
              "uno": "Tienes un aviso de sala en la app de O Funil, ábrela", "varios": "Tienes {n} avisos de sala en la app de O Funil, ábrela"},
    }

    def partes(a):
        ar = a.get("area") or "cocina"
        return [k for k, ok in (("C", ar in ("cocina", "ambos")), ("S", ar in ("sala", "ambos"))) if ok]

    hecho = {a["_id"]: set() for a in pend}
    for k, A in areas.items():
        avs = [a for a in pend if k in partes(a) and a.get(A["campo"]) != "ok"]
        for a in pend:
            if k in partes(a) and a.get(A["campo"]) == "ok":
                hecho[a["_id"]].add(k)
        print(f"[{k}] pendientes: {len(avs)} · tema: {'sí' if A['topic'] else 'no'} · en turno: {A['turno']} · {now:%A %d/%m %H:%M}")
        if not (avs and A["topic"] and A["turno"]):
            continue
        n = len(avs)
        try:
            ntfy({"topic": A["topic"], "title": A["uno"] if n == 1 else A["varios"].format(n=n),
                  "message": ("\n".join(lineas_de(avs)))[:3500] + "\n\nToca aquí para abrir la app.",
                  "tags": ["clipboard"], "priority": 4, "click": APP + "#avisos"})
            for a in avs:
                patch("avisos/" + a["_id"], {A["campo"]: {"stringValue": "ok"}, A["campo"] + "Ts": {"integerValue": str(now_ms)}},
                      [A["campo"], A["campo"] + "Ts"])
                hecho[a["_id"]].add(k)
            print(f"[{k}] avisos enviados:", n)
        except Exception as e:
            errores += 1
            print("ERROR equipo", k, e, file=sys.stderr)
    for a in pend:
        if set(partes(a)) <= hecho[a["_id"]]:
            try:
                patch("avisos/" + a["_id"], {"eq": {"stringValue": "ok"}, "eqTs": {"integerValue": str(now_ms)}}, ["eq", "eqTs"])
            except Exception as e:
                errores += 1
                print("ERROR eq ok", a["_id"], e, file=sys.stderr)

    # 3. Recordatorio del pan (la noche antes de cada día que se abre)
    rp = cfg.get("recPan") or {}
    if rp.get("on") and rp.get("topic"):
        h = hhmm(rp.get("hora")) or "23:00"
        t0 = now.replace(hour=int(h[:2]), minute=int(h[3:]), second=0, microsecond=0)
        hoy = now.strftime("%Y-%m-%d")
        man = (now + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        if now >= t0 and cfg.get("recPanDia") != hoy and abre(cal, man):
            dn = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"][man.weekday()]
            try:
                ntfy({"topic": rp["topic"], "title": rp.get("texto") or "Acuérdate del pedido de pan",
                      "message": f"Mañana, {dn} {man.day}, abrimos.", "tags": ["bread"], "priority": 4})
                patch("config/general", {"recPanDia": {"stringValue": hoy}}, ["recPanDia"])
                print("recordatorio del pan enviado")
            except Exception as e:
                errores += 1
                print("ERROR recordatorio", e, file=sys.stderr)

    # Marca de vida, para que la app sepa que el mensajero funciona
    try:
        patch("config/general", {"relayTs": {"integerValue": str(now_ms)}}, ["relayTs"])
    except Exception as e:
        print("ERROR relayTs", e, file=sys.stderr)
    return 1 if errores else 0


if __name__ == "__main__":
    sys.exit(main())
