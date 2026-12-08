"""Sincronización con Garmin Connect e importación manual de .FIT."""
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

from garminconnect import GarminConnectTooManyRequestsError

from . import db, fitparse, garmin_auth, metrics
from .config import GARMIN_PAUSE

log = logging.getLogger("guerrero.sync")

# estado de la sincronización de cada usuario de la app
_states: dict[int, dict] = {}
_due: set[int] = set()          # usuarios con "sincronizar ahora" pendiente
_wake = threading.Event()
_run_lock = threading.Lock()    # sólo una sincronización a la vez (por turnos)


def get_state(uid: int) -> dict:
    return _states.setdefault(uid, {"running": False, "phase": "", "last_start": None, "last_end": None,
                                    "last_ok": None, "last_error": None, "next_run": None, "queued": False})


# ---------- utilidades ----------
def find_key(obj, key):
    """Busca la primera aparición de `key` en un JSON anidado."""
    if isinstance(obj, dict):
        if key in obj and obj[key] is not None:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def is_run_type(type_key: str) -> bool:
    t = (type_key or "").lower()
    return "run" in t and "rowing" not in t


def _pause():
    time.sleep(GARMIN_PAUSE)


def _call(fn, *args, **kwargs):
    """Llama a Garmin; un error puntual en un dato no debe tumbar toda la sync."""
    try:
        r = fn(*args, **kwargs)
    except GarminConnectTooManyRequestsError:
        raise
    except Exception as e:  # noqa: BLE001
        log.info("%s falló: %s", getattr(fn, "__name__", fn), e)
        r = None
    _pause()
    return r


# ---------- mapeo de actividades ----------
def map_activity(a: dict) -> dict:
    tkey = (a.get("activityType") or {}).get("typeKey", "")
    start_local = a.get("startTimeLocal")
    cad = a.get("averageRunningCadenceInStepsPerMinute")
    return {
        "id": int(a["activityId"]),
        "name": a.get("activityName") or tkey,
        "sport": tkey,
        "is_run": 1 if is_run_type(tkey) else 0,
        "start_local": start_local,
        "start_utc": a.get("startTimeGMT"),
        "date": start_local[:10] if start_local else None,
        "distance_m": a.get("distance"),
        "duration_s": a.get("elapsedDuration") or a.get("duration"),
        "moving_s": a.get("movingDuration") or a.get("duration"),
        "avg_speed": a.get("averageSpeed"),
        "max_speed": a.get("maxSpeed"),
        "avg_hr": a.get("averageHR"),
        "max_hr": a.get("maxHR"),
        "calories": a.get("calories"),
        "elev_gain": a.get("elevationGain"),
        "elev_loss": a.get("elevationLoss"),
        "cadence": cad,
        "aerobic_te": a.get("aerobicTrainingEffect"),
        "anaerobic_te": a.get("anaerobicTrainingEffect"),
        "training_load": a.get("activityTrainingLoad"),
        "vo2max": a.get("vO2MaxValue"),
        "start_lat": a.get("startLatitude"),
        "start_lon": a.get("startLongitude"),
        "source": "garmin",
        "raw": json.dumps(a),
    }


def save_activity(uid: int, row: dict):
    existing = db.one("SELECT fit_status, user_id FROM activities WHERE id=?", (row["id"],))
    if existing and existing["user_id"] not in (uid, 0):
        return  # la misma cuenta de Garmin conectada en otro usuario: no se mezclan datos
    row = dict(row, user_id=uid)
    if existing:
        row = dict(row)
        row.pop("fit_status", None)  # no reiniciar el estado del FIT
    db.upsert("activities", row, "id")
    if not existing:
        _merge_manual_duplicate(uid, row)
        if row.get("is_run"):
            assign_default_shoe(uid, row["id"])


def _merge_manual_duplicate(uid, row):
    """Si esta carrera se importó antes a mano desde un .FIT, pasa su detalle a la de Garmin."""
    if not row.get("start_utc"):
        return
    try:
        start = datetime.strptime(row["start_utc"][:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return
    lo = (start - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    hi = (start + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    dup = db.one("SELECT id FROM activities WHERE user_id=? AND source='fit' AND start_utc BETWEEN ? AND ?",
                 (uid, lo, hi))
    if not dup:
        return
    with db.tx() as con:
        con.execute("UPDATE streams SET activity_id=? WHERE activity_id=?", (row["id"], dup["id"]))
        con.execute("UPDATE best_efforts SET activity_id=? WHERE activity_id=?", (row["id"], dup["id"]))
        con.execute("UPDATE best_durations SET activity_id=? WHERE activity_id=?", (row["id"], dup["id"]))
        con.execute("UPDATE route_sigs SET activity_id=? WHERE activity_id=?", (row["id"], dup["id"]))
        con.execute("UPDATE routes SET rep_activity_id=? WHERE rep_activity_id=?", (row["id"], dup["id"]))
        con.execute("UPDATE activities SET route_id=(SELECT route_id FROM activities WHERE id=?) WHERE id=?", (dup["id"], row["id"]))
        con.execute("UPDATE activities SET fit_status='ok', "
                    "gap_pace=(SELECT gap_pace FROM activities WHERE id=?), "
                    "derived_v=(SELECT derived_v FROM activities WHERE id=?), "
                    "shoe_id=COALESCE(shoe_id, (SELECT shoe_id FROM activities WHERE id=?)) WHERE id=?",
                    (dup["id"], dup["id"], dup["id"], row["id"]))
        con.execute("DELETE FROM activities WHERE id=?", (dup["id"],))


# ---------- fases de la sincronización ----------
def sync_activities(uid, g, state):
    state["phase"] = "Actividades"
    known = {r["id"] for r in db.rows("SELECT id FROM activities WHERE user_id=? AND source='garmin'", (uid,))}
    first_run = not known
    start, page = 0, 100
    new = 0
    while True:
        batch = g.get_activities(start, page)
        _pause()
        if not batch:
            break
        page_new = 0
        for a in batch:
            row = map_activity(a)
            if row["id"] not in known:
                page_new += 1
                new += 1
            save_activity(uid, row)
        state["phase"] = f"Actividades ({new} nuevas)"
        # en sincronizaciones normales paramos al llegar a actividades ya conocidas
        if not first_run and page_new == 0:
            break
        if len(batch) < page:
            break
        start += page
    return new


def health_row(uid: int, day: str, summary, sleep, hrv, readiness) -> dict:
    dto = (sleep or {}).get("dailySleepDTO") or {}
    scores = dto.get("sleepScores") or {}
    hs = (hrv or {}).get("hrvSummary") or {}
    base = hs.get("baseline") or {}
    rd = readiness[0] if isinstance(readiness, list) and readiness else (readiness or {})
    s = summary or {}
    return {
        "user_id": uid,
        "date": day,
        "sleep_s": dto.get("sleepTimeSeconds"),
        "sleep_score": (scores.get("overall") or {}).get("value"),
        "deep_s": dto.get("deepSleepSeconds"),
        "rem_s": dto.get("remSleepSeconds"),
        "light_s": dto.get("lightSleepSeconds"),
        "awake_s": dto.get("awakeSleepSeconds"),
        "hrv_night": hs.get("lastNightAvg"),
        "hrv_weekly": hs.get("weeklyAvg"),
        "hrv_status": hs.get("status"),
        "hrv_low": base.get("balancedLow"),
        "hrv_high": base.get("balancedUpper"),
        "rhr": s.get("restingHeartRate"),
        "bb_high": s.get("bodyBatteryHighestValue"),
        "bb_low": s.get("bodyBatteryLowestValue"),
        "bb_last": s.get("bodyBatteryMostRecentValue"),
        "stress_avg": s.get("averageStressLevel") if (s.get("averageStressLevel") or -1) >= 0 else None,
        "steps": s.get("totalSteps"),
        "readiness": rd.get("score") if isinstance(rd, dict) else None,
        "readiness_level": rd.get("level") if isinstance(rd, dict) else None,
        "raw": json.dumps({"summary": summary, "sleep": sleep, "hrv": hrv, "readiness": readiness}),
    }


_health_tried: dict[int, dict[str, float]] = {}
HEALTH_FIELDS = ("sleep_s", "rhr", "steps")  # si falta alguno, el día se considera incompleto
REPAIR_WINDOW = 14     # días hacia atrás en los que se reintentan los días incompletos en cada sync
REPAIR_PER_SYNC = 7    # como mucho, para no saturar a Garmin


def _save_health(uid, day, summary, sleep, hrv, readiness):
    """Guarda el día sin borrar lo que ya hubiera: si Garmin falla en una parte (o aún no la tiene),
    se conservan los valores anteriores en lugar de sustituirlos por vacíos."""
    row = health_row(uid, day, summary, sleep, hrv, readiness)
    old = db.one("SELECT * FROM daily_health WHERE user_id=? AND date=?", (uid, day))
    if old:
        for k, v in row.items():
            if v is None and old[k] is not None:
                row[k] = old[k]
        if not (summary or sleep or hrv or readiness):
            row["raw"] = old["raw"]
    has_data = any(v is not None for k, v in row.items() if k not in ("user_id", "date", "raw"))
    if old or has_data:
        db.upsert("daily_health", row, ("user_id", "date"))
    return all(row.get(k) is not None for k in HEALTH_FIELDS)


def _incomplete_days(uid, since: date, until: date):
    """Días sin fila o con datos clave vacíos (el reloj aún no había sincronizado, o Garmin falló)."""
    have = {r["date"]: r for r in db.rows(
        "SELECT date, sleep_s, rhr, steps FROM daily_health WHERE user_id=? AND date BETWEEN ? AND ?",
        (uid, since.isoformat(), until.isoformat()))}
    out, d = [], since
    while d <= until:
        r = have.get(d.isoformat())
        if not r or any(r[k] is None for k in HEALTH_FIELDS):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def sync_health(uid, g, state, repair_days: int | None = None):
    last = db.one("SELECT MAX(date) d FROM daily_health WHERE user_id=?", (uid,))
    today = date.today()
    if last and last["d"]:
        # repetimos los 2 últimos días: el sueño y el Body Battery se completan después
        start = date.fromisoformat(last["d"]) - timedelta(days=1)
    else:
        start = today - timedelta(days=int(db.get_setting(uid, "health_backfill_days")) - 1)
    todo = [(start + timedelta(days=i)).isoformat() for i in range((today - start).days + 1)]
    # huecos: días anteriores que se guardaron vacíos porque el reloj sincronizó tarde con Garmin
    tried = _health_tried.setdefault(uid, {})  # día -> último intento (no repetir cada pocos minutos)
    now = time.time()
    if repair_days:
        holes = _incomplete_days(uid, today - timedelta(days=repair_days), start - timedelta(days=1))
    else:
        holes = [d for d in _incomplete_days(uid, today - timedelta(days=REPAIR_WINDOW), start - timedelta(days=1))
                 if now - tried.get(d, 0) > 6 * 3600][-REPAIR_PER_SYNC:]
    for d in holes:
        tried[d] = now
    days = sorted(set(holes) | set(todo))
    filled = 0
    for i, day in enumerate(days):
        state["phase"] = f"Salud {i + 1}/{len(days)} ({day})"
        summary = _call(g.get_user_summary, day)
        sleep = _call(g.get_sleep_data, day)
        hrv = _call(g.get_hrv_data, day)
        readiness = _call(g.get_training_readiness, day)
        complete = _save_health(uid, day, summary, sleep, hrv, readiness)
        if day in holes and complete:
            filled += 1
    if filled:
        log.info("Rellenados %s días de salud que estaban incompletos", filled)
    return len(days)


def sync_snapshot(uid, g, state):
    state["phase"] = "Estado de forma"
    day = date.today().isoformat()
    ts = _call(g.get_training_status, day) or {}
    mm = _call(g.get_max_metrics_latest, day) or {}
    rp = _call(g.get_race_predictions) or {}
    if isinstance(rp, list):
        rp = rp[0] if rp else {}
    vo2 = find_key(mm, "vo2MaxPreciseValue") or find_key(mm, "vo2MaxValue") \
        or find_key(ts, "vo2MaxPreciseValue") or find_key(ts, "vo2MaxValue")
    acute = find_key(ts, "acuteTrainingLoadDTO") or {}
    row = {
        "user_id": uid,
        "date": day,
        "vo2max": vo2,
        "training_status": find_key(ts, "trainingStatus"),
        "status_phrase": find_key(ts, "trainingStatusFeedbackPhrase"),
        "acute_load": acute.get("dailyTrainingLoadAcute") if isinstance(acute, dict) else None,
        "chronic_load": acute.get("dailyTrainingLoadChronic") if isinstance(acute, dict) else None,
        "acwr": acute.get("dailyAcuteChronicWorkloadRatio") if isinstance(acute, dict) else None,
        "race_5k": rp.get("time5K"),
        "race_10k": rp.get("time10K"),
        "race_hm": rp.get("timeHalfMarathon"),
        "race_m": rp.get("timeMarathon"),
        "raw": json.dumps({"training_status": ts, "max_metrics": mm, "race_predictions": rp}),
    }
    if any(row[k] is not None for k in ("vo2max", "training_status", "race_5k")):
        db.upsert("snapshots", row, ("user_id", "date"))


def store_stream(activity_id, stream):
    db.save_stream(activity_id, stream)
    metrics.store_derived(activity_id, stream)


def assign_default_shoe(uid: int, activity_id: int):
    """Las carreras nuevas se asignan a la zapatilla por defecto del usuario, si tiene."""
    shoe = db.one("SELECT id FROM shoes WHERE user_id=? AND is_default=1 AND retired=0", (uid,))
    if shoe:
        db.execute("UPDATE activities SET shoe_id=? WHERE id=? AND user_id=? AND is_run=1 AND shoe_id IS NULL",
                   (shoe["id"], activity_id, uid))


def sync_fit_files(uid, g, state):
    limit = int(db.get_setting(uid, "fit_per_run"))
    pending = db.rows("SELECT id FROM activities WHERE user_id=? AND is_run=1 AND fit_status='pending' "
                      "AND source='garmin' ORDER BY date DESC LIMIT ?", (uid, limit))
    done = 0
    for i, r in enumerate(pending):
        state["phase"] = f"Detalle de carreras {i + 1}/{len(pending)}"
        try:
            blob = g.download_activity(r["id"], dl_fmt=g.ActivityDownloadFormat.ORIGINAL)
            fits = fitparse.extract_fit_bytes(blob)
            if not fits:
                raise ValueError("sin .fit")
            parsed = fitparse.parse_fit(fits[0])
            store_stream(r["id"], parsed["stream"])
            db.execute("UPDATE activities SET fit_status='ok' WHERE id=?", (r["id"],))
            done += 1
        except GarminConnectTooManyRequestsError:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("FIT %s falló: %s", r["id"], e)
            db.execute("UPDATE activities SET fit_status='error' WHERE id=?", (r["id"],))
        _pause()
    return done


# ---------- orquestación ----------
def run_sync(uid: int):
    state = get_state(uid)
    with _run_lock:
        state.update(running=True, queued=False, last_start=_now(), last_error=None, phase="Conectando")
        with db.tx() as con:
            cur = con.execute("INSERT INTO sync_log (user_id, started, status) VALUES (?, ?, 'running')",
                              (uid, state["last_start"]))
            log_id = cur.lastrowid
        msg, status = "", "ok"
        from . import strava
        try:
            if garmin_auth.is_connected(uid):
                g = garmin_auth.get_client(uid)
                new = sync_activities(uid, g, state)
                repair = state.pop("repair_health_days", None)
                days = sync_health(uid, g, state, repair)
                days += sync_health_history(uid, g, state)
                sync_snapshot(uid, g, state)
                fits = sync_fit_files(uid, g, state)
                garmin_auth.persist_refreshed(uid, g)
                msg = f"{new} actividades nuevas, {days} días de salud, {fits} detalles descargados"
            if strava.is_connected(uid):
                # Strava después de Garmin: así sus carreras se enlazan con las de Garmin ya guardadas
                state["phase"] = "Strava"
                smsg = strava.run(uid)
                msg = f"{msg} · {smsg}" if msg and smsg else (msg or smsg)
            state["last_ok"] = _now()
        except garmin_auth.AuthError as e:
            status, msg = "auth", str(e)
        except GarminConnectTooManyRequestsError:
            status, msg = "rate", "Garmin limita las peticiones; se reintentará en la próxima sincronización."
        except Exception as e:  # noqa: BLE001
            log.exception("Sync del usuario %s falló", uid)
            status, msg = "error", f"Error: {e}"
        finally:
            state.update(running=False, phase="", last_end=_now())
            if status != "ok":
                state["last_error"] = msg
            db.execute("UPDATE sync_log SET finished=?, status=?, message=? WHERE id=?",
                       (state["last_end"], status, msg, log_id))
        try:
            from . import push
            push.after_sync(uid, status, msg)
        except Exception:  # noqa: BLE001
            log.exception("Avisos tras sincronizar")
        # si queda historial antiguo por traer, otra tanda dentro de 10 minutos (sin esperar al intervalo normal)
        if history_pending(uid) and status in ("ok", "rate"):
            t = threading.Timer(600 if status == "ok" else 1800, trigger, args=(uid,))
            t.daemon = True
            t.start()
        # pausa entre usuarios para no encadenar peticiones a Garmin
        time.sleep(GARMIN_PAUSE * 5)


def trigger(uid: int):
    get_state(uid)["queued"] = True
    _due.add(uid)
    _wake.set()


def _connected_users():
    from . import strava
    return [r["id"] for r in db.rows("SELECT id FROM users ORDER BY id")
            if garmin_auth.is_connected(r["id"]) or strava.is_connected(r["id"])]


def scheduler_loop():
    """Hilo en segundo plano: atiende a los usuarios por turnos, cada uno con su intervalo."""
    time.sleep(5)
    while True:
        now = datetime.now()
        for uid in _connected_users():
            st = get_state(uid)
            due = uid in _due or not st["next_run"] or st["next_run"] <= now.isoformat(timespec="minutes")
            if not due:
                continue
            _due.discard(uid)
            run_sync(uid)
            interval = max(15, int(db.get_setting(uid, "sync_interval_min") or 60))
            st["next_run"] = (datetime.now() + timedelta(minutes=interval)).isoformat(timespec="minutes")
            now = datetime.now()
        _wake.wait(timeout=30)
        _wake.clear()


def _backfill():
    try:
        n = metrics.backfill_derived()
        if n:
            log.info("Recalculados GAP y curva de ritmo de %s carreras", n)
        from . import routes
        n = routes.backfill()
        if n:
            log.info("Rutas repetidas analizadas en %s carreras", n)
    except Exception:  # noqa: BLE001
        log.exception("Recalculando datos derivados")


def start_scheduler():
    threading.Thread(target=_backfill, daemon=True, name="backfill").start()
    threading.Thread(target=scheduler_loop, daemon=True, name="sync").start()


def _now():
    return datetime.now().isoformat(timespec="seconds")


# ---------- importación manual de .FIT ----------
def import_fit(uid: int, blob: bytes) -> list[dict]:
    results = []
    for data in fitparse.extract_fit_bytes(blob):
        parsed = fitparse.parse_fit(data)
        s = parsed["session"]
        if not s.get("start_utc"):
            results.append({"ok": False, "error": "El archivo no contiene una sesión válida"})
            continue
        # ¿Ya existe en Garmin? (mismo inicio ±60 s) → sólo añadimos el detalle
        start = datetime.strptime(s["start_utc"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        lo = (start - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
        hi = (start + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
        match = db.one("SELECT id FROM activities WHERE user_id=? AND start_utc BETWEEN ? AND ?", (uid, lo, hi))
        if match:
            aid = match["id"]
        else:
            aid = -int(start.timestamp())
            while db.one("SELECT 1 FROM activities WHERE id=?", (aid,)):
                aid -= 1  # otro usuario importó una actividad a la misma hora
            local = start.astimezone()
            sport = s["sport"].lower()
            sub = s["sub_sport"].lower()
            tkey = "running" if sport == "running" else sport
            if sport == "running" and sub in ("treadmill", "trail", "track"):
                tkey = f"{sub}_running"
            db.upsert("activities", {
                "id": aid, "user_id": uid, "name": f"Carrera importada {local:%d/%m/%Y}" if sport == "running" else f"{sport} importado",
                "sport": tkey, "is_run": 1 if sport == "running" else 0,
                "start_local": local.strftime("%Y-%m-%d %H:%M:%S"), "start_utc": s["start_utc"],
                "date": local.strftime("%Y-%m-%d"),
                "avg_speed": s.get("avg_speed") or ((s["distance_m"] / s["moving_s"]) if s.get("distance_m") and s.get("moving_s") else None),
                **{k: s.get(k) for k in ("distance_m", "duration_s", "moving_s", "max_speed",
                                         "avg_hr", "max_hr", "calories", "elev_gain", "elev_loss",
                                         "cadence", "aerobic_te", "anaerobic_te")},
                "start_lat": next((x for x in parsed["stream"]["lat"] if x), None),
                "start_lon": next((x for x in parsed["stream"]["lon"] if x), None),
                "source": "fit", "fit_status": "ok", "raw": None,
            }, "id")
        store_stream(aid, parsed["stream"])
        db.execute("UPDATE activities SET fit_status='ok' WHERE id=?", (aid,))
        if not match:
            assign_default_shoe(uid, aid)
        results.append({"ok": True, "id": aid, "merged": bool(match)})
    return results


HISTORY_CHUNK = 60        # días antiguos por sincronización (4 peticiones por día)
HISTORY_EMPTY_STOP = 45   # tantos días seguidos sin datos = antes de tener el reloj: se para


def history_state(uid: int) -> dict:
    h = db.get_setting(uid, "health_history") or {}
    first = db.one("SELECT MIN(date) d FROM daily_health WHERE user_id=?", (uid,))["d"]
    return {"target": h.get("target"), "cursor": h.get("cursor"), "done": h.get("done"),
            "stopped_reason": h.get("stopped_reason"), "first": first,
            "fetched": h.get("fetched", 0), "skipped": h.get("skipped", 0)}


def start_history(uid: int, since: str):
    try:
        target = date.fromisoformat(since)
    except (TypeError, ValueError):
        raise ValueError("Fecha no válida")
    if target < date(2010, 1, 1) or target >= date.today():
        raise ValueError("Elige una fecha entre 2010 y ayer")
    # se recorre desde ayer hacia atrás: los días que ya tienes se saltan sin pedirlos a Garmin,
    # y los que faltan por medio (huecos) se aprovechan para rellenarlos
    cursor = (date.today() - timedelta(days=1)).isoformat()
    db.set_setting(uid, "health_history", {"target": target.isoformat(), "cursor": cursor, "done": False,
                                          "empty_run": 0, "stopped_reason": None, "fetched": 0, "skipped": 0})
    trigger(uid)


def cancel_history(uid: int):
    h = db.get_setting(uid, "health_history") or {}
    if h:
        h.update(done=True, stopped_reason="cancelled")
        db.set_setting(uid, "health_history", h)


def history_pending(uid: int) -> bool:
    h = db.get_setting(uid, "health_history") or {}
    return bool(h.get("target")) and not h.get("done")


def sync_health_history(uid, g, state) -> int:
    """Descarga hacia atrás una tanda de días antiguos de salud, hasta la fecha pedida."""
    h = db.get_setting(uid, "health_history") or {}
    if not h.get("target") or h.get("done"):
        return 0
    target, cur = date.fromisoformat(h["target"]), date.fromisoformat(h["cursor"])
    # días que ya están guardados con datos: no se vuelven a descargar
    have = {r["date"] for r in db.rows(
        "SELECT date FROM daily_health WHERE user_id=? AND date BETWEEN ? AND ? AND "
        "(sleep_s IS NOT NULL OR rhr IS NOT NULL OR steps IS NOT NULL)", (uid, target.isoformat(), cur.isoformat()))}
    first = db.one("SELECT MIN(date) d FROM daily_health WHERE user_id=?", (uid,))["d"]
    n = 0
    while cur >= target and n < HISTORY_CHUNK:
        day = cur.isoformat()
        if day in have:
            h["skipped"] = h.get("skipped", 0) + 1
            cur -= timedelta(days=1)
            h["cursor"] = cur.isoformat()
            continue
        state["phase"] = f"Historial de salud: {day}"
        summary = _call(g.get_user_summary, day)
        sleep = _call(g.get_sleep_data, day)
        hrv = _call(g.get_hrv_data, day)
        readiness = _call(g.get_training_readiness, day)
        row = health_row(uid, day, summary, sleep, hrv, readiness)
        has = any(row.get(k) is not None for k in ("sleep_s", "rhr", "steps", "stress_avg", "bb_high"))
        _save_health(uid, day, summary, sleep, hrv, readiness)
        # sólo cuentan para «parar» los días vacíos anteriores a tus primeros datos (no los huecos de en medio)
        before_first = not first or day < first
        h["empty_run"] = 0 if has or not before_first else h.get("empty_run", 0) + 1
        h["fetched"] = h.get("fetched", 0) + 1
        cur -= timedelta(days=1)
        n += 1
        h["cursor"] = cur.isoformat()
        if n % 10 == 0:
            db.set_setting(uid, "health_history", h)  # guardar el avance por si se corta
        if h["empty_run"] >= HISTORY_EMPTY_STOP:
            h.update(done=True, stopped_reason="no_data")
            break
    if cur < target:
        h.update(done=True, stopped_reason=h.get("stopped_reason") or "reached")
    db.set_setting(uid, "health_history", h)
    return n


def health_gaps(uid: int, days: int = 90) -> int:
    today = date.today()
    first = db.one("SELECT MIN(date) d FROM daily_health WHERE user_id=?", (uid,))["d"]
    if not first:
        return 0
    since = max(today - timedelta(days=days), date.fromisoformat(first))
    return len(_incomplete_days(uid, since, today - timedelta(days=2)))


def repair_health(uid: int, days: int = 90):
    get_state(uid)["repair_health_days"] = max(7, min(int(days), 730))
    trigger(uid)
