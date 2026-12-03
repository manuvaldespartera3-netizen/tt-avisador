"""
tt_estudio.py - ESTUDIO DE TODAS LAS OPCIONES CON EL HISTORICO REAL (BetsAPI).

Para cada liga (TT Cup, Liga Pro y, de prueba, Setka Cup) baja los ultimos DIAS
dias, forma los grupos como el bot y, en los 3 ultimos partidos de cada grupo
(con los anteriores ya jugados, igual que cuando el bot avisa), clasifica cada
partido:

  OFICIAL   rival eliminado y el pick pasa seguro si gana  (lo que ya te llega)
  CASI      igual, pero con 1 de los 3 marcadores ganadores en duda (ya te llega)
  B         rival eliminado, el pick esta obligado a ganar pero no siempre le basta
  POTENCIAL rival ya clasificado (no se juega nada) y el pick lo necesita
  MUERTO    ninguno de los dos se juega nada (pase lo que pase, nada cambia)
  NORMAL    los dos se juegan algo (de control)

Con la cuota real de Bet365 antes del partido calcula acierto y yield (1 u por
apuesta) de cada opcion, por tramos de cuota, en dos mitades de fechas (para no
fiarse de la suerte) y tambien en otros mercados: handicap de puntos y total de
puntos. Para Setka Cup comprueba ademas si la regla de desempate acierta quien
llega a la final (si no, esa liga no sirve).

Solo LEE datos: no toca los bots. Variables: BETSAPI_TOKEN, DIAS (60),
LIGAS_ESTUDIO ("15005,19039,15004"), MAX_HORA (1000 consultas/hora),
MAX_CUOTAS (1000 por liga), TELEGRAM_TOKEN, MY_CHAT_ID.
"""
import os

os.environ.setdefault("STATE_FILE", "/tmp/state_estudio.json")
os.environ.setdefault("PICKS_FILE", "/tmp/picks_estudio.csv")
os.environ["TEST_MODE"] = "0"
os.environ["ESTRELLAS"] = "0"
os.environ["FILTRO_NOCHE"] = "0"
os.environ.setdefault("FUENTE_DATOS", "betsapi")

import json
import random
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import tt_engine
from tt_engine import Group, Match
import tt_feed
from tt_feed import parse, TZ
import tt_betsapi as B
import tt_alerts as A
from tt_tipo_b import eval_b

DIAS = int(os.getenv("DIAS", "60"))
LIGAS_EST = [x.strip() for x in os.getenv("LIGAS_ESTUDIO", "15005,19039,15004").split(",") if x.strip()]
MAX_HORA = int(os.getenv("MAX_HORA", "1000"))
MAX_CUOTAS = int(os.getenv("MAX_CUOTAS", "2500"))
OUT = os.getenv("EST_OUT", "backtest")
NOMBRE = {"15005": "TT Cup", "19039": "Liga Pro", "15004": "Setka Cup"}
REGLA = {"15005": "ttcup", "19039": "ligapro", "15004": "ttcup"}
CINCO = {"19039": True}
TG = os.getenv("TELEGRAM_TOKEN", "")
CHAT = os.getenv("MY_CHAT_ID", "")
LIM_GRUPO = 7 * 3600


# ----------------------------------------------------------------- consultas
_T = []


def _frena():
    """No pasar de MAX_HORA consultas por hora (los bots siguen funcionando)."""
    ahora = time.time()
    while _T and _T[0] < ahora - 3600:
        _T.pop(0)
    if len(_T) >= MAX_HORA:
        time.sleep(max(1, _T[0] + 3600 - ahora))
    _T.append(time.time())


def bajar(liga_sofa):
    liga = B.LIGAS.get(liga_sofa, liga_sofa)
    hoy = datetime.now(timezone.utc).date()
    evs = {}
    for k in range(DIAS, 0, -1):
        dd = (hoy - timedelta(days=k)).strftime("%Y%m%d")
        for page in range(1, 11):
            _frena()
            try:
                d = B.api("/v3/events/ended", sport_id=B.SPORT, league_id=liga, day=dd, page=page)
            except Exception as ex:
                print("WARN dia", dd, ex)
                break
            res = d.get("results") or []
            for e in res:
                evs[str(e.get("id"))] = e
            pg = d.get("pager") or {}
            if not res or page * int(pg.get("per_page") or 50) >= int(pg.get("total") or 0):
                break
    return [B.convertir(e) for e in evs.values()]


def cuotas(mid):
    """Ultimas cuotas de Bet365 ANTES de empezar: ganador, handicap y total."""
    _frena()
    try:
        d = B.api("/v2/event/odds", event_id=str(mid).lstrip("b"))
    except Exception as ex:
        print("WARN cuotas", mid, ex)
        return None
    od = (d.get("results") or {}).get("odds") or {}
    out = {}
    for clave, campos in (("92_1", ("home_od", "away_od")), ("92_2", ("home_od", "away_od", "handicap")),
                          ("92_3", ("over_od", "under_od", "handicap"))):
        mejor = None
        for o in od.get(clave) or []:
            if o.get("ss"):
                continue
            try:
                vals = [float(str(o[c]).split(",")[0]) for c in campos]
                t = int(o.get("add_time") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if vals[0] > 1 and vals[1] > 1 and (mejor is None or t > mejor[1]):
                mejor = (vals, t)
        if mejor:
            out[clave] = mejor[0]
    return out


# ------------------------------------------------------------------ grupos
def grupos(parsed, liga):
    dias = defaultdict(list)
    for x in parsed:
        dias[datetime.fromtimestamp(x["t"], TZ).date()].append(x)
    out = []
    for d in sorted(dias):
        ini = datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp()
        trozo = [x for x in parsed if ini <= x["t"] < ini + 86400 + LIM_GRUPO]
        ts = {x["id"]: x["t"] for x in trozo}
        gs, _ = tt_feed.build_groups([x["_ev"] for x in trozo])
        for g in gs:
            if getattr(g, "dudoso", False) or any(not m.final for m in g.matches):
                continue
            t0 = min(ts[m.mid] for m in g.matches)
            if ini <= t0 < ini + 86400:
                out.append((t0, g))
    return out


def estados(g, m, jugador, finales):
    return {x[jugador] for _, x in g.completions({m.order: finales})}


def clasificar(g, m):
    """Tipo del partido m (con los anteriores ya jugados) y lado de la apuesta."""
    for pick in (m.a, m.b):
        if A.safe_pick(g, m, pick, {}):
            return "OFICIAL", pick
    r = g._eval_match(m, {})
    if r and A.kind(r) == "POTENCIAL" and (not r["warn"] or A.win_sure(g, m, r["pick"], {})):
        return "POTENCIAL", r["pick"]
    for pick in (m.a, m.b):
        if A.casi_pick(g, m, pick, {}):
            return "CASI", pick
    rb = eval_b(g, m)
    if rb:
        return "B", rb["pick"]
    fins = m.possible_finals()
    muerto = True
    for p in (m.a, m.b):
        gana = [f for f in fins if (f[0] > f[1]) == (p == m.a)]
        pierde = [f for f in fins if f not in gana]
        if estados(g, m, p, gana) != estados(g, m, p, pierde):
            muerto = False
            break
    return ("MUERTO" if muerto else "NORMAL"), None


def top2_bot(g):
    res = {frozenset((m.a, m.b)): (m.a, m.b, m.final[0], m.final[1],
                                   *(m.points if m.points else (None, None))) for m in g.matches}
    top, pos = [], 0
    for t in tt_engine._rank(g.players, res):
        if pos + len(t) <= 2:
            top += t
        elif pos < 2:
            return None
        pos += len(t)
    return set(top)


def finalistas(g, parsed, ids):
    pts = {p: 0 for p in g.players}
    for m in g.matches:
        w, l = (m.a, m.b) if m.final[0] > m.final[1] else (m.b, m.a)
        pts[w] += 2
        pts[l] += 1
    tfin = max(x["t"] for x in parsed if x["id"] in ids)
    pares = []
    for x in parsed:
        if tfin < x["t"] <= tfin + 3 * 3600 and x["id"] not in ids and x["a"] in pts and x["b"] in pts:
            pr = frozenset((x["a"], x["b"]))
            if all(not (pr & q) for q in pares):
                pares.append(pr)
            if len(pares) == 2:
                break
    if len(pares) < 2:
        return None
    s0, s1 = (sum(pts[p] for p in q) for q in pares)
    if s0 == s1:
        return None
    return set(pares[0] if s0 > s1 else pares[1])


# ------------------------------------------------------------------ estudio
def estudiar(liga):
    nombre = NOMBRE.get(liga, liga)
    tt_engine.TIEBREAK = REGLA.get(liga, "ttcup")
    tt_feed.GRUPOS5 = CINCO.get(liga, False)
    print(f"== {nombre}: bajando {DIAS} dias")
    evs = bajar(liga)
    parsed = []
    for e in evs:
        p = parse(e)
        if p and not p.get("dudoso"):
            p["_ev"] = e
            parsed.append(p)
    parsed.sort(key=lambda x: (x["t"], x["id"]))
    gs = grupos(parsed, liga)
    print(f"   {len(parsed)} partidos, {len(gs)} grupos completos")
    if not gs:
        return {"liga": nombre, "error": "sin datos"}
    corte = sorted(t for t, _ in gs)[int(len(gs) * 2 / 3)]

    # regla de desempate: quien llega a la final
    ok = tot = 0
    for _, g in gs:
        real = finalistas(g, parsed, {m.mid for m in g.matches})
        bot = top2_bot(g)
        if real and bot:
            tot += 1
            ok += real == bot

    casos = []
    for t0, g in gs:
        n = len(g.matches)
        for j in range(n - 3, n):
            ms = [Match(x.a, x.b, x.order, time=x.time, final=x.final if i < j else None,
                        points=x.points if i < j else None, mid=x.mid)
                  for i, x in enumerate(g.matches)]
            gx = Group(g.players, ms)
            m = gx.matches[j]
            try:
                tipo, lado = clasificar(gx, m)
            except Exception as ex:
                print("WARN clasificar", ex)
                continue
            real = g.matches[j]
            casos.append(dict(t=t0, mes=datetime.fromtimestamp(t0, TZ).strftime("%m/%y"),
                              tipo=tipo, lado=lado, mid=m.mid, a=m.a, b=m.b,
                              final=real.final, puntos=real.points, mitad=1 if t0 < corte else 2,
                              n5=len(g.players) == 5))
    # cuotas: todas las de picks; de MUERTO y NORMAL, una muestra
    random.seed(7)
    prio = [c for c in casos if c["tipo"] in ("OFICIAL", "CASI", "B", "POTENCIAL")]
    resto = [c for c in casos if c["tipo"] in ("MUERTO", "NORMAL")]
    random.shuffle(resto)
    quedan = max(0, MAX_CUOTAS - len(prio))
    muestra = prio + [c for c in resto if c["tipo"] == "MUERTO"][:quedan // 2] + \
        [c for c in resto if c["tipo"] == "NORMAL"][:quedan // 2]
    print(f"   {len(casos)} partidos clasificados; cuotas a pedir: {len(muestra)}")
    for i, c in enumerate(muestra):
        c["cuotas"] = cuotas(c["mid"])
        if i % 200 == 0:
            print(f"   cuotas {i}/{len(muestra)}")
    dias_n = max(1, len({datetime.fromtimestamp(t, TZ).date() for t, _ in gs}))
    return {"liga": nombre, "dias": dias_n, "regla_ok": ok, "regla_tot": tot,
            "casos": [c for c in muestra if c.get("cuotas")],
            "conteo": {tp: sum(1 for c in casos if c["tipo"] == tp)
                       for tp in ("OFICIAL", "CASI", "B", "POTENCIAL", "MUERTO", "NORMAL")}}


# ------------------------------------------------------------------ cuentas
def apuesta(c, mercado, lado):
    """(cuota, ganada) de apostar 'lado' ('a'/'b' o 'over'/'under') o None."""
    od = c["cuotas"] or {}
    f, pts = c["final"], c["puntos"]
    if mercado == "ganador":
        if "92_1" not in od:
            return None
        h, a = od["92_1"]
        gana_a = f[0] > f[1]
        return (h, gana_a) if lado == "a" else (a, not gana_a)
    if mercado == "handicap" and "92_2" in od:
        # el handicap de BetsAPI en tenis de mesa es en SETS (±1.5), para el local
        h, a, lin = od["92_2"]
        dif = f[0] - f[1] + lin
        if dif == 0:
            return None
        return (h, dif > 0) if lado == "a" else (a, dif < 0)
    if not pts:
        return None
    if mercado == "total" and "92_3" in od:
        o, u, lin = od["92_3"]
        tot = pts[0] + pts[1]
        if tot == lin:
            return None
        return (o, tot > lin) if lado == "over" else (u, tot < lin)
    return None


def fila(nombre, lista):
    if not lista:
        return f"{nombre}: 0"
    n = len(lista)
    g = sum(1 for q, w in lista if w)
    u = sum((q - 1) if w else -1 for q, w in lista)
    cm = sum(q for q, _ in lista) / n
    return f"{nombre}: {n} · {100 * g / n:.0f}% · yield {100 * u / n:+.0f}% · cuota {cm:.2f}"


def no_favorito(c):
    x, y = apuesta(c, "ganador", "a"), apuesta(c, "ganador", "b")
    if not (x and y):
        return None
    return x if x[0] > y[0] else y


def meses(sel, fn):
    """Yield mes a mes (para ver si aguanta o fue suerte de unas semanas)."""
    por = defaultdict(list)
    for c in sel:
        x = fn(c)
        if x:
            por[c.get("mes", "?")].append(x)
    out = []
    for mes in sorted(por, key=lambda k: (k[3:], k[:2])):
        L = por[mes]
        u = sum((q - 1) if w else -1 for q, w in L)
        out.append(f"{mes} {100 * u / len(L):+.0f}% ({len(L)})")
    return " · ".join(out) or "-"


def lado_pick(c):
    return "a" if c["lado"] == c["a"] else "b"


def informe(R):
    L = [f"🔬 ESTUDIO DE OPCIONES · últimos {DIAS} días · cuota Bet365 · 1 u por apuesta", ""]
    for r in R:
        if r.get("error"):
            L.append(f"== {r['liga']}: {r['error']}")
            continue
        L.append(f"== {r['liga']} ({r['dias']} días)")
        if r["regla_tot"]:
            L.append(f"Regla de desempate: acierta quién va a la final en "
                     f"{100 * r['regla_ok'] / r['regla_tot']:.0f}% ({r['regla_ok']}/{r['regla_tot']})")
        cs = r["casos"]
        for tp, txt in (("OFICIAL", "🟢 OFICIAL (ya te llega)"), ("CASI", "🟡 CASI (ya te llega)"),
                        ("B", "🔵 B"), ("POTENCIAL", "⚪ POTENCIAL")):
            sel = [c for c in cs if c["tipo"] == tp]
            if not sel:
                L.append(f"{txt}: 0")
                continue
            todo = [x for x in (apuesta(c, "ganador", lado_pick(c)) for c in sel) if x]
            m1 = [x for c in sel if c["mitad"] == 1 for x in [apuesta(c, "ganador", lado_pick(c))] if x]
            m2 = [x for c in sel if c["mitad"] == 2 for x in [apuesta(c, "ganador", lado_pick(c))] if x]
            L.append(fila(txt, todo) + f" · {len(todo) / r['dias']:.1f}/día")
            L.append("   " + fila("1.ª parte", m1) + " | " + fila("2.ª parte", m2))
            for lo, hi in ((1.0, 1.45), (1.45, 1.6), (1.6, 1.8), (1.8, 2.2), (2.2, 99)):
                tr = [x for x in todo if lo <= x[0] < hi]
                if tr:
                    L.append("   " + fila(f"cuota {lo:.2f}-{hi if hi < 99 else '+'}", tr))
            L.append("   por meses: " + meses(sel, lambda c: apuesta(c, "ganador", lado_pick(c))))
            hc = [x for x in (apuesta(c, "handicap", lado_pick(c)) for c in sel) if x]
            if hc:
                L.append("   " + fila("hándicap ±1,5 sets del pick", hc))
                L.append("      por meses: " + meses(sel, lambda c: apuesta(c, "handicap", lado_pick(c))))
            for ou in ("over", "under"):
                tt = [x for x in (apuesta(c, "total", ou) for c in sel) if x]
                if tt:
                    L.append("   " + fila(f"total de puntos {ou}", tt))
        for tp, txt in (("MUERTO", "💤 MUERTO (nadie se juega nada)"), ("NORMAL", "⚔️ NORMAL (control)")):
            sel = [c for c in cs if c["tipo"] == tp]
            fav, und = [], []
            for c in sel:
                x = apuesta(c, "ganador", "a")
                y = apuesta(c, "ganador", "b")
                if not (x and y):
                    continue
                (fav if x[0] <= y[0] else und).append(x)
                (und if x[0] <= y[0] else fav).append(y)
            L.append(f"{txt} · en el histórico: {r['conteo'].get(tp, 0)} partidos")
            if fav:
                L.append("   " + fila("favorito", fav) + " | " + fila("no favorito", und))
                L.append("   no favorito por meses: " + meses(sel, no_favorito))
                for lo, hi in ((1.0, 2.0), (2.0, 2.4), (2.4, 99)):
                    tr = [x for x in und if lo <= x[0] < hi]
                    if tr:
                        L.append("   " + fila(f"no favorito cuota {lo:.2f}-{hi if hi < 99 else '+'}", tr))
        L.append("")
    L.append("Cómo leerlo: n · % acierto · yield · cuota media. Solo es fiable si el yield es "
             "positivo en las DOS partes y hay bastantes apuestas (50+).")
    return "\n".join(L)


def tg(texto):
    print(texto)
    if not (TG and CHAT):
        return
    import urllib.parse
    import urllib.request
    trozos, actual = [], ""
    for linea in texto.split("\n"):
        if len(actual) + len(linea) > 3800:
            trozos.append(actual)
            actual = ""
        actual += linea + "\n"
    trozos.append(actual)
    for t in trozos:
        data = urllib.parse.urlencode({"chat_id": CHAT, "text": t}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{TG}/sendMessage", data, timeout=20)
        except Exception as ex:
            print("WARN telegram", ex)


def main():
    if not B.TOKEN:
        tg("🔬 ESTUDIO: falta BETSAPI_TOKEN")
        return
    R = []
    for liga in LIGAS_EST:
        try:
            R.append(estudiar(liga))
        except Exception as ex:
            print("ERROR liga", liga, ex)
            R.append({"liga": NOMBRE.get(liga, liga), "error": f"fallo: {ex}"})
    txt = informe(R)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "estudio.txt"), "w", encoding="utf-8") as f:
        f.write(txt + "\n")
    with open(os.path.join(OUT, "estudio_datos.json"), "w", encoding="utf-8") as f:
        json.dump(R, f, ensure_ascii=False)
    tg(txt)


if __name__ == "__main__":
    main()
