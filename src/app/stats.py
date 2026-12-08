"""Consultas agregadas para la web: inicio, récords, estadísticas, salud.

Todas las funciones reciben `uid` y sólo leen datos de ese usuario.
"""
from datetime import date, timedelta

from . import db, metrics
from . import shoes as shoes_mod
from . import races as races_mod
from . import plans as plans_mod
from .config import RECORD_DISTANCES

RUN_COLS = ("id, name, sport, date, start_local, distance_m, moving_s, duration_s, avg_speed, "
            "avg_hr, max_hr, elev_gain, cadence, training_load, aerobic_te, anaerobic_te, vo2max, "
            "calories, fit_status, source, gap_pace, shoe_id")

HEALTH_COLS = ("date, sleep_s, sleep_score, deep_s, rem_s, light_s, awake_s, hrv_night, hrv_weekly, "
               "hrv_status, hrv_low, hrv_high, rhr, bb_high, bb_low, bb_last, stress_avg, steps, readiness, "
               "readiness_level")

# mejores esfuerzos de las actividades del usuario
_BE = ("FROM best_efforts b JOIN activities a ON a.id=b.activity_id "
       "WHERE a.user_id=? AND b.distance_m=?")


def _totals(uid: int, d0: date, d1: date):
    r = db.one("SELECT COUNT(*) n, COALESCE(SUM(distance_m),0) dist, COALESCE(SUM(moving_s),0) secs, "
               "COALESCE(SUM(elev_gain),0) elev FROM activities WHERE user_id=? AND is_run=1 AND date>=? AND date<?",
               (uid, d0.isoformat(), d1.isoformat()))
    r["pace"] = r["secs"] / (r["dist"] / 1000) if r["dist"] else None
    return r


def records(uid: int):
    """Mejor marca por distancia + top 5 + progresión histórica del récord."""
    out = []
    year = str(date.today().year)
    for dist, label in RECORD_DISTANCES:
        rows = db.rows(f"SELECT b.time_s, a.id, a.name, a.date {_BE} ORDER BY b.time_s LIMIT 5", (uid, dist))
        prog_rows = db.rows(f"SELECT b.time_s, a.id, a.date {_BE} ORDER BY a.date", (uid, dist))
        progression, best = [], None
        for p in prog_rows:
            if best is None or p["time_s"] < best:
                best = p["time_s"]
                progression.append(p)
        best_year = db.one(f"SELECT b.time_s, a.id, a.date {_BE} AND a.date>=? ORDER BY b.time_s LIMIT 1",
                           (uid, dist, f"{year}-01-01"))
        out.append({"distance": dist, "label": label, "top": rows, "progression": progression,
                    "best_year": best_year})
    return out


def is_personal_record(uid: int, distance_m: float, time_s: float) -> bool:
    best = db.one(f"SELECT MIN(b.time_s) m {_BE}", (uid, distance_m))
    return bool(best and best["m"] is not None and abs(best["m"] - time_s) < 0.05)


def latest_health(uid: int):
    return db.rows(f"SELECT {HEALTH_COLS} FROM daily_health WHERE user_id=? ORDER BY date DESC LIMIT 14", (uid,))


def latest_snapshot(uid: int):
    snap = db.one("SELECT date, vo2max, training_status, status_phrase, acute_load, chronic_load, acwr, race_5k, "
                  "race_10k, race_hm, race_m FROM snapshots WHERE user_id=? ORDER BY date DESC LIMIT 1", (uid,)) or {}
    if not snap.get("vo2max"):
        r = db.one("SELECT vo2max, date FROM activities WHERE user_id=? AND vo2max IS NOT NULL "
                   "ORDER BY date DESC LIMIT 1", (uid,))
        if r:
            snap["vo2max"] = r["vo2max"]
    return snap


def weekly_series(uid: int, weeks=12):
    ws = metrics.week_start(date.today())
    out = []
    for i in range(weeks - 1, -1, -1):
        d0 = ws - timedelta(weeks=i)
        t = _totals(uid, d0, d0 + timedelta(days=7))
        out.append({"week": d0.isoformat(), "km": round(t["dist"] / 1000, 1), "runs": t["n"], "secs": t["secs"]})
    return out


def home(uid: int):
    today = date.today()
    ws = metrics.week_start(today)
    ms = today.replace(day=1)
    ys = today.replace(month=1, day=1)
    # mismo periodo transcurrido de la semana/mes anterior para comparar de forma justa
    elapsed_w = (today - ws).days + 1
    prev_ms = (ms - timedelta(days=1)).replace(day=1)
    prev_ys = ys.replace(year=ys.year - 1)
    last = db.one(f"SELECT {RUN_COLS} FROM activities WHERE user_id=? AND is_run=1 "
                  "ORDER BY start_local DESC LIMIT 1", (uid,))
    last_track = None
    if last:
        st = db.load_stream(last["id"])
        if st and any(st.get("lat") or []):
            pts = [[la, lo] for la, lo in zip(st["lat"], st["lon"]) if la and lo]
            step = max(1, len(pts) // 400)
            last_track = pts[::step]
    setting = lambda k: db.get_setting(uid, k)  # noqa: E731
    return {
        "today": today.isoformat(),
        "week": {
            "current": _totals(uid, ws, today + timedelta(days=1)),
            "previous_same": _totals(uid, ws - timedelta(days=7), ws - timedelta(days=7) + timedelta(days=elapsed_w)),
            "previous": _totals(uid, ws - timedelta(days=7), ws),
            "goal_km": setting("weekly_goal_km"),
        },
        "month": {
            "current": _totals(uid, ms, today + timedelta(days=1)),
            "previous_same": _totals(uid, prev_ms, min(prev_ms + (today - ms) + timedelta(days=1), ms)),
            "goal_km": setting("monthly_goal_km"),
            "year": _totals(uid, ys, today + timedelta(days=1)),
            "prev_year_same": _totals(uid, prev_ys, prev_ys + (today - ys) + timedelta(days=1)),
            "yearly_goal_km": setting("yearly_goal_km"),
        },
        "weeks": weekly_series(uid, 12),
        "fitness": metrics.fitness_series(uid, 90),
        "snapshot": latest_snapshot(uid),
        "health": latest_health(uid),
        "last": last,
        "last_track": last_track,
        "records": [{"label": r["label"], "distance": r["distance"], "best": r["top"][0] if r["top"] else None,
                     "best_year": r["best_year"]} for r in records(uid)],
        "progression": _home_progression(uid),
        "shoes": [x for x in shoes_mod.list_shoes(uid) if not x["retired"]],
        "monotony": metrics.monotony_strain(uid, weeks=8),
        "next_race": races_mod.next_race(uid),
        "today_session": plans_mod.today_session(uid),
        "sleep_perf": sleep_performance(uid),
    }


def _home_progression(uid: int):
    p = progression(uid, "distance")
    this_year = date.today().year
    keep = [y for y in p["years"] if y["year"] in (this_year, this_year - 1)]
    return {"years": keep, "today_doy": p["today_doy"],
            "best": max(p["years"], key=lambda y: y["total"], default=None) and
            {k: v for k, v in max(p["years"], key=lambda y: y["total"]).items() if k != "series"}}


def stats(uid: int, group="month"):
    fmt = {"week": None, "month": "%Y-%m", "year": "%Y"}[group]
    run = "FROM activities WHERE user_id=? AND is_run=1"
    if group == "week":
        rows = db.rows(f"SELECT date, distance_m, moving_s, elev_gain, avg_hr {run} ORDER BY date", (uid,))
        buckets = {}
        for r in rows:
            k = metrics.week_start(date.fromisoformat(r["date"])).isoformat()
            b = buckets.setdefault(k, {"period": k, "n": 0, "dist": 0, "secs": 0, "elev": 0, "longest": 0})
            b["n"] += 1
            b["dist"] += r["distance_m"] or 0
            b["secs"] += r["moving_s"] or 0
            b["elev"] += r["elev_gain"] or 0
            b["longest"] = max(b["longest"], r["distance_m"] or 0)
        out = list(buckets.values())
    else:
        out = db.rows(f"SELECT strftime('{fmt}', date) period, COUNT(*) n, SUM(distance_m) dist, SUM(moving_s) secs, "
                      f"SUM(elev_gain) elev, MAX(distance_m) longest {run} GROUP BY period ORDER BY period", (uid,))
    for b in out:
        b["pace"] = b["secs"] / (b["dist"] / 1000) if b["dist"] else None
    totals = db.one(f"SELECT COUNT(*) n, SUM(distance_m) dist, SUM(moving_s) secs, SUM(elev_gain) elev, "
                    f"MIN(date) first {run}", (uid,))
    by_sport = db.rows(f"SELECT sport, COUNT(*) n, SUM(distance_m) dist {run} GROUP BY sport ORDER BY n DESC", (uid,))
    dist_hist = db.rows(
        "SELECT CASE WHEN distance_m<5000 THEN '<5 km' WHEN distance_m<10000 THEN '5-10 km' "
        "WHEN distance_m<15000 THEN '10-15 km' WHEN distance_m<21000 THEN '15-21 km' ELSE '21+ km' END bucket, "
        f"COUNT(*) n {run} GROUP BY bucket", (uid,))
    weekday = db.rows(f"SELECT CAST(strftime('%w', date) AS INT) wd, COUNT(*) n, SUM(distance_m) dist {run} "
                      "GROUP BY wd", (uid,))
    return {"periods": out, "totals": totals, "by_sport": by_sport, "dist_hist": dist_hist, "weekday": weekday}


def health(uid: int, days=90, end: date | None = None):
    """Los `days` días que acaban en `end` (por defecto, hoy)."""
    end = min(end or date.today(), date.today())
    since = (end - timedelta(days=days - 1)).isoformat()
    return db.rows(f"SELECT {HEALTH_COLS} FROM daily_health WHERE user_id=? AND date BETWEEN ? AND ? ORDER BY date",
                   (uid, since, end.isoformat()))


# ---------- progresión anual acumulada ----------
def progression(uid: int, metric="distance"):
    """Acumulado de cada año por día del año (1..366), para comparar años entre sí."""
    col = {"distance": "distance_m / 1000.0", "time": "moving_s / 3600.0", "elev": "elev_gain"}[metric]
    rows = db.rows(f"SELECT date, SUM({col}) v FROM activities WHERE user_id=? AND is_run=1 AND date IS NOT NULL "
                   "GROUP BY date ORDER BY date", (uid,))
    today = date.today()
    years = {}
    for r in rows:
        d = date.fromisoformat(r["date"])
        years.setdefault(d.year, {})[d.timetuple().tm_yday] = r["v"] or 0
    out = []
    for y in sorted(years):
        last_day = today.timetuple().tm_yday if y == today.year else (366 if date(y, 12, 31).timetuple().tm_yday == 366 else 365)
        acc, series = 0.0, []
        for doy in range(1, last_day + 1):
            acc += years[y].get(doy, 0)
            series.append(round(acc, 2))
        out.append({"year": y, "series": series, "total": round(acc, 1)})
    # comparación a la misma fecha
    doy = today.timetuple().tm_yday
    compare = [{"year": x["year"], "value": x["series"][min(doy, len(x["series"])) - 1] if x["series"] else 0}
               for x in out]
    return {"metric": metric, "years": out, "today_doy": doy, "same_date": compare}


# ---------- curva de ritmo ----------
def pace_curve(uid: int, recent_days=90):
    """Mejor ritmo sostenido para cada duración: histórico, últimos N días y este año."""
    since = (date.today() - timedelta(days=recent_days)).isoformat()
    year0 = f"{date.today().year}-01-01"

    def best(where="", params=()):
        rows = db.rows("SELECT b.duration_s, b.dist_m, a.id, a.name, a.date FROM best_durations b "
                       "JOIN activities a ON a.id=b.activity_id "
                       f"WHERE a.user_id=? {where} ORDER BY b.duration_s, b.dist_m DESC", (uid, *params))
        out = {}
        for r in rows:
            if r["duration_s"] not in out:  # el primero de cada duración es el de más distancia
                out[r["duration_s"]] = {"duration": r["duration_s"], "dist": r["dist_m"],
                                        "pace": round(r["duration_s"] / (r["dist_m"] / 1000), 1),
                                        "id": r["id"], "name": r["name"], "date": r["date"]}
        return [out[k] for k in sorted(out)]

    return {"all": best(), "recent": best("AND a.date>=?", (since,)), "year": best("AND a.date>=?", (year0,)),
            "recent_days": recent_days}


# ---------- calendario del mes ----------
def calendar(uid: int, month: str = ""):
    today = date.today()
    first = date.fromisoformat(month + "-01") if month else today.replace(day=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    s, e = first.isoformat(), (nxt - timedelta(days=1)).isoformat()
    runs = db.rows("SELECT id, date, distance_m, name FROM activities WHERE user_id=? AND is_run=1 AND date BETWEEN ? AND ? "
                   "ORDER BY start_local", (uid, s, e))
    plan = db.rows("SELECT ps.date, ps.type, ps.distance_km, ps.status, tp.race_id FROM plan_sessions ps "
                   "JOIN training_plans tp ON tp.id=ps.plan_id WHERE ps.user_id=? AND ps.date BETWEEN ? AND ?", (uid, s, e))
    race_days = db.rows("SELECT id, name, date FROM races WHERE user_id=? AND date BETWEEN ? AND ?", (uid, s, e))
    days = {}
    for r in runs:
        d = days.setdefault(r["date"], {"km": 0, "runs": []})
        d["km"] += (r["distance_m"] or 0) / 1000
        d["runs"].append({"id": r["id"], "km": round((r["distance_m"] or 0) / 1000, 1), "name": r["name"]})
    for p in plan:
        days.setdefault(p["date"], {"km": 0, "runs": []})["plan"] = {k: p[k] for k in ("type", "distance_km", "status", "race_id")}
    for r in race_days:
        days.setdefault(r["date"], {"km": 0, "runs": []})["race"] = {"id": r["id"], "name": r["name"]}
    for d in days.values():
        d["km"] = round(d["km"], 1)
    total = round(sum(d["km"] for d in days.values()), 1)
    return {"month": first.isoformat()[:7], "today": today.isoformat(), "days": days, "total_km": total,
            "runs": len(runs), "max_km": max((d["km"] for d in days.values()), default=0)}


# ---------- sueño frente a rendimiento ----------
def sleep_performance(uid: int, days=120):
    """Cada carrera de los últimos meses con el sueño de la noche anterior y su eficiencia
    (metros por minuto por pulsación, relativa a tu media: 100 = tu nivel habitual)."""
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = db.rows("SELECT a.date, a.distance_m, a.moving_s, a.avg_hr, h.sleep_score, h.sleep_s, h.hrv_night "
                   "FROM activities a JOIN daily_health h ON h.user_id=a.user_id AND h.date=a.date "
                   "WHERE a.user_id=? AND a.is_run=1 AND a.date>=? AND a.avg_hr>0 AND a.moving_s>600 AND a.distance_m>2000",
                   (uid, since))
    pts = []
    for r in rows:
        if r["sleep_score"] is None:
            continue
        eff = (r["distance_m"] / (r["moving_s"] / 60)) / r["avg_hr"]
        pts.append({"date": r["date"], "sleep": r["sleep_score"], "sleep_h": round((r["sleep_s"] or 0) / 3600, 1),
                    "hrv": r["hrv_night"], "eff": eff})
    if len(pts) < 5:
        return {"points": [], "n": len(pts)}
    mean = sum(p["eff"] for p in pts) / len(pts)
    for p in pts:
        p["eff"] = round(100 * p["eff"] / mean, 1)
    good = [p["eff"] for p in pts if p["sleep"] >= 80]
    bad = [p["eff"] for p in pts if p["sleep"] < 60]
    n = len(pts)
    mx = sum(p["sleep"] for p in pts) / n
    my = sum(p["eff"] for p in pts) / n
    sxx = sum((p["sleep"] - mx) ** 2 for p in pts)
    syy = sum((p["eff"] - my) ** 2 for p in pts)
    sxy = sum((p["sleep"] - mx) * (p["eff"] - my) for p in pts)
    r = sxy / (sxx * syy) ** 0.5 if sxx and syy else 0
    slope = sxy / sxx if sxx else 0
    return {"points": pts, "n": n, "r": round(r, 2), "slope": round(slope, 3), "intercept": round(my - slope * mx, 2),
            "good_avg": round(sum(good) / len(good), 1) if len(good) >= 3 else None,
            "bad_avg": round(sum(bad) / len(bad), 1) if len(bad) >= 3 else None}
