"""API web de Modo Guerrero."""
import logging
from datetime import date, datetime
from contextlib import asynccontextmanager
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware
from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import auth, backup, compare, db, garmin_auth, metrics, passkeys, plans, push, races, remote, routes, shoes, stats, strava, sync
from .config import APP_NAME, DEFAULT_SETTINGS, VERSION

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_app):
    db.init()
    sync.start_scheduler()
    backup.start_scheduler()
    push.start_scheduler()
    yield


app = FastAPI(title=APP_NAME, version=VERSION, docs_url=None, redoc_url=None, lifespan=lifespan)


# ---------- autenticación ----------
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "modo-guerrero"
PUBLIC_API = ("/api/auth/", "/api/ping")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


@app.middleware("http")
async def session_auth(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        # Protección CSRF: un formulario de otra web no puede añadir esta cabecera
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
            return JSONResponse({"detail": "Petición no permitida"}, status_code=403)
        # en un hilo aparte: si la base de datos está ocupada (sincronización, copia…) no se bloquea
        # el servidor entero y los archivos de la app se siguen sirviendo
        user = await run_in_threadpool(auth.session_user, request.cookies.get(auth.COOKIE))
        request.state.user = user
        if not user and not path.startswith(PUBLIC_API):
            return JSONResponse({"detail": "Inicia sesión", "auth": True}, status_code=401)
        if user and user["must_change"] and not path.startswith(PUBLIC_API) and path != "/api/account/password":
            return JSONResponse({"detail": "Cambia tu contraseña para continuar", "must_change": True}, status_code=403)
        if path.startswith("/api/admin/") and not (user and user["is_admin"]):
            return JSONResponse({"detail": "Sólo para administradores"}, status_code=403)
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    # los mapas de OpenStreetMap exigen la cabecera Referer
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    elif path.startswith("/static/") and request.url.query.startswith("v="):
        # archivos con versión en la dirección: el móvil los guarda y no los vuelve a pedir hasta la próxima versión
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


# comprimir las respuestas (la app y sus librerías pasan de ~1,4 MB a ~0,4 MB): clave con poca cobertura o por VPN
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


def _is_https(request: Request) -> bool:
    # detrás de Tailscale y del proxy de Umbrel la conexión interna es HTTP: se mira de dónde viene el navegador
    return (request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")
            or request.headers.get("origin", "").startswith("https://"))


def _set_cookie(request: Request, resp: Response, token: str, max_age):
    resp.set_cookie(auth.COOKIE, token, max_age=max_age, httponly=True, samesite="lax",
                    secure=_is_https(request), path="/")


def _start_session(request: Request, user_id: int, remember: bool) -> JSONResponse:
    token, max_age = auth.new_session(user_id, remember, request.headers.get("user-agent", ""), _client_ip(request))
    u = db.one("SELECT id, username, is_admin, must_change FROM users WHERE id=?", (user_id,))
    resp = JSONResponse({"ok": True, "user": {"username": u["username"], "is_admin": bool(u["is_admin"]),
                                              "must_change": bool(u["must_change"])}})
    _set_cookie(request, resp, token, max_age)
    return resp


@app.get("/api/auth/me")
def auth_me(request: Request):
    u = request.state.user
    return {"setup_required": auth.user_count() == 0,
            "user": {"username": u["username"], "is_admin": u["is_admin"], "must_change": u["must_change"]} if u else None,
            "version": VERSION, "https_origins": passkeys.allowed_origins()}


@app.post("/api/auth/setup")
def auth_setup(request: Request, payload: dict = Body(...)):
    try:
        uid = auth.setup_first_user(payload.get("username", ""), payload.get("password", ""))
    except auth.AuthFailed as e:
        raise HTTPException(400, str(e))
    return _start_session(request, uid, bool(payload.get("remember", True)))


@app.post("/api/auth/login")
def auth_login(request: Request, payload: dict = Body(...)):
    try:
        u = auth.login(payload.get("username", ""), payload.get("password", ""), _client_ip(request))
    except auth.AuthFailed as e:
        raise HTTPException(401, str(e))
    return _start_session(request, u["id"], bool(payload.get("remember", False)))


# ---------- Face ID / llaves de acceso ----------
def _origin(request: Request) -> str:
    # la cabecera Origin la pone el navegador (una página no puede falsearla)
    o = request.headers.get("origin")
    if not o:
        raise HTTPException(400, "El navegador no indicó el origen de la petición")
    return o


def _pk(fn, *a):
    try:
        return fn(*a)
    except passkeys.PasskeyError as e:
        raise HTTPException(400, str(e))


@app.post("/api/auth/passkey/options")
def passkey_login_options(request: Request):
    return _pk(passkeys.login_options, _origin(request))


@app.post("/api/auth/passkey/login")
def passkey_login(request: Request, payload: dict = Body(...)):
    ip = _client_ip(request)
    if auth._locked(f"ip:{ip}"):
        raise HTTPException(401, "Demasiados intentos fallidos. Espera unos minutos.")
    try:
        uid = passkeys.login(payload.get("flow"), payload.get("credential") or {}, _origin(request))
    except passkeys.PasskeyError as e:
        auth._fail(f"ip:{ip}")
        raise HTTPException(401, str(e))
    return _start_session(request, uid, bool(payload.get("remember", True)))


@app.get("/api/account/passkeys")
def account_passkeys(request: Request):
    return passkeys.list_for(request.state.user["id"])


@app.post("/api/account/passkeys/options")
def account_passkey_options(request: Request):
    return _pk(passkeys.registration_options, request.state.user, _origin(request))


@app.post("/api/account/passkeys")
def account_passkey_add(request: Request, payload: dict = Body(...)):
    return _pk(passkeys.register, request.state.user, payload.get("flow"), payload.get("credential") or {},
               payload.get("name", ""), _origin(request))


@app.put("/api/account/passkeys/{cid}")
def account_passkey_rename(request: Request, cid: str, payload: dict = Body(...)):
    _pk(passkeys.rename, request.state.user["id"], cid, payload.get("name", ""))
    return {"ok": True}


@app.delete("/api/account/passkeys/{cid}")
def account_passkey_delete(request: Request, cid: str):
    passkeys.delete(request.state.user["id"], cid)
    return {"ok": True}


@app.get("/api/admin/https")
def admin_https():
    return {"origins": passkeys.allowed_origins()}


@app.post("/api/admin/https")
def admin_https_add(payload: dict = Body(...)):
    return {"origins": _pk(passkeys.add_origin, payload.get("origin", ""))}


@app.delete("/api/admin/https")
def admin_https_remove(origin: str):
    return {"origins": passkeys.remove_origin(origin)}


# ---------- notificaciones ----------
def _ps(fn, *a):
    try:
        return fn(*a)
    except push.PushError as e:
        raise HTTPException(400, str(e))


@app.get("/api/push")
def push_info(request: Request):
    uid = request.state.user["id"]
    return {"public_key": push.public_key(), "prefs": push.prefs(uid), "devices": push.devices(uid)}


@app.put("/api/push/prefs")
def push_prefs(request: Request, payload: dict = Body(...)):
    return _ps(push.save_prefs, request.state.user["id"], payload)


@app.post("/api/push/subscribe")
def push_subscribe(request: Request, payload: dict = Body(...)):
    uid = request.state.user["id"]
    _ps(push.subscribe, uid, payload.get("subscription") or {}, request.headers.get("user-agent", ""))
    if payload.get("tz"):
        try:
            push.save_prefs(uid, {"tz": payload["tz"]})
        except push.PushError:
            pass
    return {"ok": True}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(request: Request, payload: dict = Body(...)):
    push.unsubscribe(request.state.user["id"], payload.get("endpoint", ""))
    return {"ok": True}


@app.post("/api/push/test")
def push_test(request: Request):
    n = push.send(request.state.user["id"], "Modo Guerrero", "¡Las notificaciones funcionan! 💪", "/#/ajustes", "test")
    if not n:
        raise HTTPException(400, "No se pudo entregar a ningún dispositivo (activa las notificaciones en este primero)")
    return {"ok": True, "devices": n}


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    auth.end_session(request.cookies.get(auth.COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.post("/api/account/password")
def account_password(request: Request, payload: dict = Body(...)):
    u = request.state.user
    try:
        auth.change_password(u["id"], payload.get("current", ""), payload.get("new", ""), u["token_hash"])
    except auth.AuthFailed as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/account/sessions")
def account_sessions(request: Request):
    u = request.state.user
    return auth.list_sessions(u["id"], u["token_hash"])


@app.delete("/api/account/sessions/{sid}")
def account_revoke(request: Request, sid: str):
    auth.revoke_session(request.state.user["id"], sid)
    return {"ok": True}


@app.post("/api/account/sessions/revoke-others")
def account_revoke_others(request: Request):
    u = request.state.user
    auth.revoke_others(u["id"], u["token_hash"])
    return {"ok": True}


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------- administración de usuarios ----------
@app.get("/api/admin/users")
def admin_users():
    return auth.list_users()


@app.post("/api/admin/users")
def admin_create_user(payload: dict = Body(...)):
    try:
        uid = auth.create_user(payload.get("username", ""), payload.get("password", ""),
                               is_admin=bool(payload.get("is_admin")), must_change=True)
    except auth.AuthFailed as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "id": uid}


@app.post("/api/admin/users/{user_id}/password")
def admin_reset(user_id: int, payload: dict = Body(...)):
    try:
        auth.admin_reset_password(user_id, payload.get("password", ""))
    except auth.AuthFailed as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/admin")
def admin_toggle(request: Request, user_id: int, payload: dict = Body(...)):
    try:
        auth.set_admin(user_id, bool(payload.get("is_admin")), request.state.user["id"])
    except auth.AuthFailed as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
def admin_delete(request: Request, user_id: int):
    try:
        auth.delete_user(user_id, request.state.user["id"])
    except auth.AuthFailed as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


# ---------- copias de seguridad (sólo administradores: contienen los datos de todos) ----------
def _bk(fn, *a):
    try:
        return fn(*a)
    except backup.BackupError as e:
        raise HTTPException(400, str(e))


@app.get("/api/admin/backups")
def backups_list():
    return backup.summary()


@app.post("/api/admin/backups")
def backups_create():
    return _bk(backup.create, "manual")


@app.put("/api/admin/backups/settings")
def backups_settings(payload: dict = Body(...)):
    return _bk(backup.save_settings, payload)


@app.get("/api/admin/backups/{name}")
def backups_download(name: str):
    p = _bk(backup.path_for, name)
    return FileResponse(p, media_type="application/gzip", filename=name)


@app.delete("/api/admin/backups/{name}")
def backups_delete(name: str):
    _bk(backup.delete, name)
    return {"ok": True}


@app.post("/api/admin/backups/{name}/restore")
def backups_restore(name: str):
    return _bk(backup.restore_file, _bk(backup.path_for, name))


# ---------- copia fuera del servidor ----------
def _rm(fn, *a):
    try:
        return fn(*a)
    except remote.RemoteError as e:
        raise HTTPException(400, str(e))


@app.get("/api/admin/remote")
def remote_get():
    return remote.public_settings()


@app.put("/api/admin/remote")
def remote_put(payload: dict = Body(...)):
    return _rm(remote.save_settings, payload)


@app.post("/api/admin/remote/test")
def remote_test():
    return _rm(remote.test)


@app.post("/api/admin/remote/upload")
def remote_upload():
    return _rm(remote.upload)


@app.post("/api/admin/remote/gdrive/start")
def remote_gdrive_start():
    return _rm(remote.gdrive_start)


@app.post("/api/admin/remote/gdrive/poll")
def remote_gdrive_poll():
    return _rm(remote.gdrive_poll)


@app.delete("/api/admin/remote/gdrive")
def remote_gdrive_disconnect():
    remote.gdrive_disconnect()
    return {"ok": True}


@app.post("/api/admin/backups-restore-upload")
async def backups_restore_upload(file: UploadFile = File(...)):
    import tempfile
    with tempfile.NamedTemporaryFile(dir=backup.BACKUP_DIR, suffix=".upload", delete=True) as tmp:
        while chunk := await file.read(1024 * 1024):
            tmp.write(chunk)
        tmp.flush()
        return _bk(backup.restore_file, Path(tmp.name))


# ---------- estado y sincronización (siempre del usuario de la sesión) ----------
def _uid(request: Request) -> int:
    return request.state.user["id"]


@app.get("/api/status")
def status(request: Request):
    uid = _uid(request)
    counts = db.one("SELECT COUNT(*) total, COALESCE(SUM(is_run),0) runs, "
                    "COALESCE(SUM(CASE WHEN is_run=1 AND fit_status='pending' THEN 1 ELSE 0 END),0) pending_fit, "
                    "COALESCE(SUM(CASE WHEN is_run=1 AND fit_status='ok' THEN 1 ELSE 0 END),0) fit_ok, "
                    "COALESCE(SUM(CASE WHEN is_run=1 AND fit_status='error' THEN 1 ELSE 0 END),0) fit_error "
                    "FROM activities WHERE user_id=?", (uid,))
    last_log = db.one("SELECT * FROM sync_log WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,))
    return {
        "app": APP_NAME, "version": VERSION,
        "connected": garmin_auth.is_connected(uid),
        "email": db.get_setting(uid, "garmin_email"),
        "sync": sync.get_state(uid), "last_log": last_log, "counts": counts,
        "health_days": db.one("SELECT COUNT(*) n FROM daily_health WHERE user_id=?", (uid,))["n"],
        "health_gaps": sync.health_gaps(uid),
        "health_history": sync.history_state(uid),
    }


@app.post("/api/sync/health-history")
def health_history_start(request: Request, payload: dict = Body(...)):
    uid = _uid(request)
    if not garmin_auth.is_connected(uid):
        raise HTTPException(400, "Conecta primero tu cuenta de Garmin")
    try:
        sync.start_history(uid, payload.get("since"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return sync.history_state(uid)


@app.delete("/api/sync/health-history")
def health_history_cancel(request: Request):
    sync.cancel_history(_uid(request))
    return sync.history_state(_uid(request))


@app.post("/api/sync/repair-health")
def repair_health(request: Request, payload: dict = Body(default={})):
    uid = _uid(request)
    if not garmin_auth.is_connected(uid):
        raise HTTPException(400, "Conecta primero tu cuenta de Garmin")
    sync.repair_health(uid, payload.get("days") or 90)
    return {"ok": True}


@app.post("/api/sync/retry-details")
def retry_details(request: Request):
    """Vuelve a intentar descargar el detalle de las carreras en las que falló."""
    uid = _uid(request)
    n = db.one("SELECT COUNT(*) n FROM activities WHERE user_id=? AND is_run=1 AND fit_status='error' AND source='garmin'", (uid,))["n"]
    db.execute("UPDATE activities SET fit_status='pending' WHERE user_id=? AND is_run=1 AND fit_status='error' AND source='garmin'", (uid,))
    if n and garmin_auth.is_connected(uid):
        sync.trigger(uid)
    return {"ok": True, "retried": n}


@app.post("/api/sync")
def sync_now(request: Request):
    uid = _uid(request)
    if not garmin_auth.is_connected(uid) and not strava.is_connected(uid):
        raise HTTPException(400, "Conecta primero tu cuenta de Garmin o de Strava")
    sync.trigger(uid)
    return {"ok": True}


# ---------- Strava ----------
def _sv(fn, *a):
    try:
        return fn(*a)
    except strava.StravaError as e:
        raise HTTPException(400, str(e))


@app.get("/api/strava")
def strava_get(request: Request):
    return strava.public(_uid(request))


@app.put("/api/strava")
def strava_put(request: Request, payload: dict = Body(...)):
    return _sv(strava.save_settings, _uid(request), payload)


@app.post("/api/strava/connect")
def strava_connect(request: Request, payload: dict = Body(...)):
    from urllib.parse import urlparse
    origin = str(payload.get("origin") or "")
    u = urlparse(origin)
    if u.scheme not in ("http", "https") or not u.netloc or u.path not in ("", "/"):
        raise HTTPException(400, "Dirección de la app no válida")
    return {"url": _sv(strava.authorize_url, _uid(request), origin.rstrip("/") + "/api/strava/callback")}


@app.get("/api/strava/callback")
def strava_callback(request: Request, code: str = "", state: str = "", scope: str = "", error: str = ""):
    from fastapi.responses import RedirectResponse
    from urllib.parse import quote
    uid = _uid(request)
    if error:
        msg = "Has cancelado la conexión con Strava" if error == "access_denied" else f"Strava: {error}"
        return RedirectResponse(f"/#/ajustes?strava={quote(msg)}", status_code=303)
    try:
        strava.callback(uid, code, state, scope)
    except (strava.StravaError, Exception) as e:  # noqa: BLE001
        return RedirectResponse(f"/#/ajustes?strava={quote(str(e))}", status_code=303)
    strava.run_async(uid)
    return RedirectResponse("/#/ajustes?strava=ok", status_code=303)


@app.post("/api/strava/sync")
def strava_sync(request: Request):
    uid = _uid(request)
    if not strava.is_connected(uid):
        raise HTTPException(400, "Strava no está conectado")
    strava.run_async(uid)
    return {"ok": True}


@app.delete("/api/strava")
def strava_disconnect(request: Request):
    strava.disconnect(_uid(request))
    return {"ok": True}


@app.get("/api/segments")
def segments_list(request: Request):
    return strava.top_segments(_uid(request))


@app.get("/api/segments/{segment_id}")
def segment_detail(request: Request, segment_id: int):
    return _sv(strava.segment, _uid(request), segment_id)


# ---------- rutas repetidas ----------
@app.get("/api/routes")
def routes_list(request: Request):
    return routes.list_routes(_uid(request))


@app.get("/api/routes/{route_id}")
def route_detail(request: Request, route_id: int):
    try:
        return routes.detail(_uid(request), route_id)
    except routes.RouteError as e:
        raise HTTPException(404, str(e))


@app.put("/api/routes/{route_id}")
def route_rename(request: Request, route_id: int, payload: dict = Body(...)):
    try:
        routes.rename(_uid(request), route_id, payload.get("name"))
    except routes.RouteError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/sync/log")
def sync_log(request: Request):
    return db.rows("SELECT * FROM sync_log WHERE user_id=? ORDER BY id DESC LIMIT 30", (_uid(request),))


# ---------- cuenta de Garmin ----------
def _auth_call(fn, *a):
    try:
        return fn(*a)
    except garmin_auth.AuthError as e:
        raise HTTPException(400, str(e))


@app.post("/api/garmin/login")
def garmin_login(request: Request, payload: dict = Body(...)):
    uid = _uid(request)
    email, pwd = (payload.get("email") or "").strip(), payload.get("password") or ""
    if not email or not pwd:
        raise HTTPException(400, "Introduce correo y contraseña")
    r = _auth_call(garmin_auth.start_login, uid, email, pwd)
    if r.get("ok"):
        sync.trigger(uid)
    return r


@app.post("/api/garmin/mfa")
def garmin_mfa(request: Request, payload: dict = Body(...)):
    uid = _uid(request)
    r = _auth_call(garmin_auth.finish_mfa, uid, payload.get("code") or "")
    sync.trigger(uid)
    return r


@app.post("/api/garmin/logout")
def garmin_logout(request: Request):
    garmin_auth.logout(_uid(request))
    return {"ok": True}


# ---------- ajustes ----------
@app.get("/api/settings")
def get_settings(request: Request):
    return db.all_settings(_uid(request))


@app.put("/api/settings")
def put_settings(request: Request, payload: dict = Body(...)):
    uid = _uid(request)
    if "widgets" in payload:
        ws = payload["widgets"]
        if not isinstance(ws, list) or len(ws) > 60:
            raise HTTPException(400, "Widgets no válidos")
        clean = []
        for w in ws:
            if not isinstance(w, dict) or not isinstance(w.get("id"), str) or len(w["id"]) > 40:
                raise HTTPException(400, "Widgets no válidos")
            cols = w.get("cols") if w.get("cols") in (3, 4, 6, 8, 12) else (8 if w.get("wide") else 4)
            clean.append({"id": w["id"], "visible": bool(w.get("visible", True)), "wide": cols >= 8, "cols": cols})
        payload["widgets"] = clean
    for k, v in payload.items():
        if k in DEFAULT_SETTINGS:
            db.set_setting(uid, k, v)
    return db.all_settings(uid)


@app.get("/api/calendar")
def calendar(request: Request, month: str = ""):
    try:
        return stats.calendar(_uid(request), month)
    except ValueError:
        raise HTTPException(400, "Mes no válido")


# ---------- datos ----------
@app.get("/api/home")
def home(request: Request):
    return stats.home(_uid(request))


@app.get("/api/activities")
def activities(request: Request, q: str = "", year: str = "", sport: str = "", min_km: float = 0,
               max_km: float = 0, sort: str = "date", order: str = "desc", page: int = 1, size: int = 50):
    uid = _uid(request)
    where, params = ["user_id=?", "is_run=1"], [uid]
    if q:
        where.append("name LIKE ?")
        params.append(f"%{q}%")
    if year:
        where.append("substr(date,1,4)=?")
        params.append(year)
    if sport:
        where.append("sport=?")
        params.append(sport)
    if min_km:
        where.append("distance_m>=?")
        params.append(min_km * 1000)
    if max_km:
        where.append("distance_m<=?")
        params.append(max_km * 1000)
    cols = {"date": "start_local", "distance": "distance_m", "time": "moving_s", "pace": "moving_s/distance_m",
            "hr": "avg_hr", "elev": "elev_gain", "load": "training_load", "gap": "gap_pace"}
    sort_col = cols.get(sort, "start_local")
    order = "ASC" if order.lower() == "asc" else "DESC"
    w = " AND ".join(where)
    total = db.one(f"SELECT COUNT(*) n FROM activities WHERE {w}", params)["n"]
    size = min(max(size, 1), 200)
    items = db.rows(f"SELECT {stats.RUN_COLS} FROM activities WHERE {w} ORDER BY {sort_col} {order} NULLS LAST "
                    f"LIMIT ? OFFSET ?", params + [size, (max(page, 1) - 1) * size])
    years = [r["y"] for r in db.rows("SELECT DISTINCT substr(date,1,4) y FROM activities WHERE user_id=? AND is_run=1 "
                                     "ORDER BY y DESC", (uid,))]
    sports = [r["sport"] for r in db.rows("SELECT DISTINCT sport FROM activities WHERE user_id=? AND is_run=1", (uid,))]
    return {"total": total, "items": items, "years": years, "sports": sports}


@app.get("/api/activities/{aid}")
def activity(request: Request, aid: int):
    uid = _uid(request)
    a = db.one(f"SELECT {stats.RUN_COLS}, max_speed, elev_loss, start_lat, start_lon FROM activities "
               "WHERE id=? AND user_id=?", (aid, uid))
    if not a:
        raise HTTPException(404, "Actividad no encontrada")
    st = db.load_stream(aid)
    efforts = db.rows("SELECT distance_m, time_s FROM best_efforts WHERE activity_id=? ORDER BY distance_m", (aid,))
    for e in efforts:
        e["is_pr"] = stats.is_personal_record(uid, e["distance_m"], e["time_s"])
    hr_rest, hr_max = metrics.hr_bounds(uid)
    if st:
        # serie de ritmo ajustado a la pendiente para la gráfica (velocidad equivalente en llano)
        factors = metrics.grade_factors(st)
        if factors:
            st["gap_spd"] = [round(v * f, 3) if v else None for v, f in zip(st.get("spd") or [], factors)]
    zones = None
    if st and any(st.get("hr") or []):
        # tiempo en 5 zonas por % de FC máxima
        bounds = [0.6, 0.7, 0.8, 0.9]
        zt = [0.0] * 5
        ta = metrics.active_time(st["t"], st["d"])
        for k in range(1, len(st["t"])):
            h = st["hr"][k]
            if not h:
                continue
            z = sum(1 for b in bounds if h / hr_max >= b)
            zt[z] += ta[k] - ta[k - 1]
        zones = {"seconds": [round(x) for x in zt], "hr_max": hr_max,
                 "limits": [round(b * hr_max) for b in bounds]}
    return {
        "activity": a,
        "shoes": [{"id": x["id"], "name": x["name"], "retired": x["retired"]} for x in shoes.list_shoes(uid)],
        "stream": metrics.downsample(st) if st else None,
        "splits": metrics.km_splits(st) if st else [],
        "efforts": efforts,
        "zones": zones,
        "route": routes.for_activity(uid, aid),
        "strava": strava.for_activity(uid, aid),
    }


@app.get("/api/records")
def records(request: Request):
    return stats.records(_uid(request))


@app.get("/api/stats")
def get_stats(request: Request, group: str = "month"):
    if group not in ("week", "month", "year"):
        group = "month"
    return stats.stats(_uid(request), group)


@app.get("/api/compare")
def get_compare(request: Request, a_from: str, a_to: str, b_from: str, b_to: str):
    try:
        return compare.compare(_uid(request), a_from, a_to, b_from, b_to)
    except compare.CompareError as e:
        raise HTTPException(400, str(e))


@app.get("/api/compare/presets")
def get_compare_presets(request: Request):
    return compare.presets(_uid(request))


def _end_date(end: str):
    if not end:
        return None
    try:
        return date.fromisoformat(end)
    except ValueError:
        raise HTTPException(400, "Fecha no válida")


@app.get("/api/health")
def get_health(request: Request, days: int = 90, end: str = ""):
    return stats.health(_uid(request), min(max(days, 7), 3650), _end_date(end))


@app.get("/api/fitness")
def get_fitness(request: Request, days: int = 180, end: str = ""):
    uid = _uid(request)
    e = _end_date(end)
    snaps = db.rows("SELECT date, vo2max FROM snapshots WHERE user_id=? AND vo2max IS NOT NULL ORDER BY date", (uid,))
    vo2 = db.rows("SELECT date, MAX(vo2max) vo2max FROM activities WHERE user_id=? AND vo2max IS NOT NULL "
                  "GROUP BY date ORDER BY date", (uid,))
    return {"series": metrics.fitness_series(uid, min(max(days, 7), 3650), e), "vo2": vo2 or snaps,
            "snapshot": stats.latest_snapshot(uid),
            "monotony": metrics.monotony_strain(uid, weeks=max(8, min(days // 7, 104)), end=e)}


@app.get("/api/progression")
def get_progression(request: Request, metric: str = "distance"):
    if metric not in ("distance", "time", "elev"):
        metric = "distance"
    return stats.progression(_uid(request), metric)


@app.get("/api/pace-curve")
def get_pace_curve(request: Request, days: int = 90):
    return stats.pace_curve(_uid(request), min(max(days, 7), 3650))


# ---------- objetivos de carrera ----------
def _race_call(fn, *a):
    try:
        return fn(*a)
    except races.RaceError as e:
        raise HTTPException(400, str(e))


@app.get("/api/races")
def list_races(request: Request):
    return races.list_races(_uid(request))


@app.post("/api/races")
def create_race(request: Request, payload: dict = Body(...)):
    return {"ok": True, "id": _race_call(races.create, _uid(request), payload)}


@app.get("/api/races/{race_id}")
def race_detail(request: Request, race_id: int):
    return _race_call(races.detail, _uid(request), race_id)


@app.put("/api/races/{race_id}")
def update_race(request: Request, race_id: int, payload: dict = Body(...)):
    _race_call(races.update, _uid(request), race_id, payload)
    return {"ok": True}


@app.put("/api/races/{race_id}/result")
def set_race_result(request: Request, race_id: int, payload: dict = Body(...)):
    _race_call(races.set_result, _uid(request), race_id, payload.get("activity_id"))
    return {"ok": True}


@app.get("/api/races/{race_id}/plan")
def get_plan(request: Request, race_id: int):
    try:
        return plans.get_plan(_uid(request), race_id)
    except (races.RaceError, plans.PlanError) as e:
        raise HTTPException(400, str(e))


@app.post("/api/races/{race_id}/plan")
def create_plan(request: Request, race_id: int, payload: dict = Body(...)):
    try:
        plans.create(_uid(request), race_id, payload)
    except (races.RaceError, plans.PlanError) as e:
        raise HTTPException(400, str(e))
    return plans.get_plan(_uid(request), race_id)


@app.delete("/api/races/{race_id}/plan")
def delete_plan(request: Request, race_id: int):
    try:
        plans.delete(_uid(request), race_id)
    except races.RaceError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.put("/api/plan-sessions/{session_id}")
def update_plan_session(request: Request, session_id: int, payload: dict = Body(...)):
    try:
        plans.update_session(_uid(request), session_id, payload)
    except plans.PlanError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.delete("/api/races/{race_id}")
def delete_race(request: Request, race_id: int):
    _race_call(races.delete, _uid(request), race_id)
    return {"ok": True}


# ---------- zapatillas ----------
def _shoe_call(fn, *a):
    try:
        return fn(*a)
    except shoes.ShoeError as e:
        raise HTTPException(400, str(e))


@app.get("/api/shoes")
def list_shoes(request: Request):
    return shoes.list_shoes(_uid(request))


@app.post("/api/shoes")
def create_shoe(request: Request, payload: dict = Body(...)):
    return {"ok": True, "id": _shoe_call(shoes.create, _uid(request), payload)}


@app.put("/api/shoes/{shoe_id}")
def update_shoe(request: Request, shoe_id: int, payload: dict = Body(...)):
    _shoe_call(shoes.update, _uid(request), shoe_id, payload)
    return {"ok": True}


@app.post("/api/shoes/{shoe_id}/assign")
def assign_shoe(request: Request, shoe_id: int, payload: dict = Body(...)):
    n = _shoe_call(shoes.assign_since, _uid(request), shoe_id, payload.get("since") or "0000-00-00")
    return {"ok": True, "assigned": n}


@app.delete("/api/shoes/{shoe_id}")
def delete_shoe(request: Request, shoe_id: int):
    _shoe_call(shoes.delete, _uid(request), shoe_id)
    return {"ok": True}


@app.put("/api/activities/{aid}/shoe")
def set_activity_shoe(request: Request, aid: int, payload: dict = Body(...)):
    _shoe_call(shoes.assign_activity, _uid(request), aid, payload.get("shoe_id"))
    return {"ok": True}


@app.post("/api/upload")
async def upload(request: Request, files: list[UploadFile] = File(...)):
    uid = _uid(request)
    results = []
    for f in files:
        blob = await f.read()
        try:
            r = sync.import_fit(uid, blob)
        except Exception:  # noqa: BLE001
            r = [{"ok": False, "error": "No es un archivo .FIT válido o está dañado"}]
        results.append({"file": f.filename, "results": r})
    return results


# ---------- frontend ----------
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/api/ping")
def ping():
    return {"ok": True, "version": VERSION, "time": datetime.now().isoformat(timespec="seconds")}


@app.get("/diag")
def diag_page():
    return FileResponse(STATIC / "diag.html", headers={"Cache-Control": "no-store"})


@app.get("/sw.js")
def service_worker():
    # en la raíz para que su alcance sea toda la app; sin caché para que se actualice al publicar
    js = (STATIC / "sw.js").read_text(encoding="utf-8").replace("__VERSION__", VERSION)
    return Response(js, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/{path:path}")
def spa(path: str):
    if path.startswith("api/"):
        return JSONResponse({"detail": "No encontrado"}, status_code=404)
    html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__VERSION__", VERSION)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
