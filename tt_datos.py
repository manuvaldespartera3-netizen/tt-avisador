"""
tt_datos.py - DESCARGA EN BRUTO DEL HISTORICO DE UNA LIGA (para buscar patrones).

Baja de BetsAPI TODOS los partidos terminados de una liga entre DESDE y HASTA
dias atras (sets y puntos de cada set) y, para cada partido, las cuotas de
Bet365 ANTES de empezar: la de APERTURA (la primera) y la de CIERRE (la ultima),
de ganador, handicap de sets y total de puntos. Lo guarda en
datos/<liga>/<desde>_<hasta>.json.gz para analizarlo despues sin gastar mas
consultas.

Es reanudable: si un trozo ya esta guardado, no se vuelve a pedir. Va despacio
(MAX_HORA consultas/hora) para no quitar consultas a los bots.
Variables: BETSAPI_TOKEN, LIGA (15004), DESDE (300), HASTA (225), MAX_HORA (1100),
MAX_MIN (330: minutos maximos de trabajo, para no pasar del limite de GitHub).
"""
import gzip
import json
import os
import time
from datetime import datetime, timedelta, timezone

os.environ.setdefault("FUENTE_DATOS", "betsapi")
import tt_betsapi as B

LIGA = os.getenv("LIGA", "15004")
DESDE = int(os.getenv("DESDE", "300"))
HASTA = int(os.getenv("HASTA", "225"))
MAX_HORA = int(os.getenv("MAX_HORA", "1100"))
MAX_MIN = int(os.getenv("MAX_MIN", "330"))
CARPETA = os.path.join("datos", LIGA)
FICHERO = os.path.join(CARPETA, f"{DESDE}_{HASTA}.json.gz")
INICIO = time.time()
_T = []


def frena():
    ahora = time.time()
    while _T and _T[0] < ahora - 3600:
        _T.pop(0)
    if len(_T) >= MAX_HORA:
        time.sleep(max(1, _T[0] + 3600 - ahora))
    _T.append(time.time())


def tiempo_ok():
    return time.time() - INICIO < MAX_MIN * 60


def cargar():
    try:
        with gzip.open(FICHERO, "rt", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"liga": LIGA, "desde": DESDE, "hasta": HASTA, "partidos": {}, "dias_hechos": []}


def guardar(d):
    os.makedirs(CARPETA, exist_ok=True)
    tmp = FICHERO + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, FICHERO)


def bajar_dia(dd):
    liga = B.LIGAS.get(LIGA, LIGA)
    out = {}
    for page in range(1, 15):
        frena()
        d = B.api("/v3/events/ended", sport_id=B.SPORT, league_id=liga, day=dd, page=page)
        res = d.get("results") or []
        for e in res:
            sc = e.get("scores") or {}
            out[str(e.get("id"))] = {
                "t": int(e.get("time") or 0),
                "st": str(e.get("time_status")),
                "ss": e.get("ss"),
                "h": {"id": str((e.get("home") or {}).get("id")), "n": (e.get("home") or {}).get("name")},
                "a": {"id": str((e.get("away") or {}).get("id")), "n": (e.get("away") or {}).get("name")},
                "sets": [[(sc[k] or {}).get("home"), (sc[k] or {}).get("away")]
                         for k in sorted(sc, key=lambda x: int(x) if str(x).isdigit() else 99)],
            }
        pg = d.get("pager") or {}
        if not res or page * int(pg.get("per_page") or 50) >= int(pg.get("total") or 0):
            break
    return out


def cuotas(mid):
    """Apertura y cierre (antes de empezar) de ganador, handicap y total."""
    frena()
    d = B.api("/v2/event/odds", event_id=str(mid))
    od = (d.get("results") or {}).get("odds") or {}
    out = {}
    for clave, campos in (("92_1", ("home_od", "away_od")),
                          ("92_2", ("home_od", "away_od", "handicap")),
                          ("92_3", ("over_od", "under_od", "handicap"))):
        filas = []
        for o in od.get(clave) or []:
            if o.get("ss"):
                continue                       # ya en juego
            try:
                vals = [float(str(o[c]).split(",")[0]) for c in campos]
                t = int(o.get("add_time") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if vals[0] > 1 and vals[1] > 1:
                filas.append((t, vals))
        if filas:
            filas.sort()
            out[clave] = {"ap": filas[0][1], "ci": filas[-1][1], "n": len(filas),
                          "t_ap": filas[0][0], "t_ci": filas[-1][0]}
    return out


def main():
    if not B.TOKEN:
        print("Falta BETSAPI_TOKEN")
        return
    d = cargar()
    hoy = datetime.now(timezone.utc).date()
    # 1) partidos, dia a dia
    for k in range(DESDE, HASTA, -1):
        dd = (hoy - timedelta(days=k)).strftime("%Y%m%d")
        if dd in d["dias_hechos"]:
            continue
        if not tiempo_ok():
            break
        try:
            nuevos = bajar_dia(dd)
        except Exception as ex:
            print("WARN dia", dd, ex)
            continue
        for mid, p in nuevos.items():
            d["partidos"].setdefault(mid, p)
        d["dias_hechos"].append(dd)
        print(f"dia {dd}: {len(nuevos)} partidos (total {len(d['partidos'])})")
    guardar(d)
    # 2) cuotas de cada partido
    pend = [mid for mid, p in d["partidos"].items() if "od" not in p and p.get("st") == "3"]
    print(f"cuotas pendientes: {len(pend)}")
    for i, mid in enumerate(pend):
        if not tiempo_ok():
            print("Se acaba el tiempo: se guarda lo hecho (la siguiente vez sigue)")
            break
        try:
            d["partidos"][mid]["od"] = cuotas(mid)
        except Exception as ex:
            print("WARN cuotas", mid, ex)
            continue
        if i % 300 == 0:
            print(f"cuotas {i}/{len(pend)}")
            guardar(d)
    guardar(d)
    falta = sum(1 for p in d["partidos"].values() if "od" not in p and p.get("st") == "3")
    print(f"HECHO: {len(d['partidos'])} partidos · sin cuotas aun: {falta}")
    with open(os.environ.get("GITHUB_OUTPUT", "/dev/null"), "a") as f:
        f.write(f"completo={'si' if falta == 0 else 'no'}\n")


if __name__ == "__main__":
    main()
