import json
import os
import tomllib
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version as installed_version
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError

try:
    from .db import DatabaseManager
    from .defaults import DEFAULT_PORT
    from . import cadence, catalogue, family, interop, midi, patch_format
except ImportError:
    from db import DatabaseManager
    from defaults import DEFAULT_PORT
    import cadence
    import catalogue
    import family
    import interop
    import midi
    import patch_format


def declared_version() -> str:
    """The version `pyproject.toml` declares, read rather than restated here.

    It was a second literal, and a second copy can only ever disagree with the
    first - the project's own rule about derived state, applied to the one fact
    a release is named after. The copy a reader sees is the one in the bar and
    on `/healthz`; the copy a `v*` tag is cut against is the one in the package
    metadata. Nothing compared them, so a bump in either place would have shown
    the wrong number in the other with nothing going red.

    Two routes to the same declaration, not two declarations, and the order
    between them is the point. `pyproject.toml` is the declaration; installed
    metadata is a copy of it taken at install time, and preferring the copy
    would be the same mistake in a smaller place. Measured: bumping the version
    and running under `uv run` rebuilds the project, so the two agree - but they
    agree because something re-synced, not because the copy is authoritative.

    The tree is read first, then. The app already resolves `templates/`,
    `static/` and `catalogue/` against its working directory and the image
    copies `pyproject.toml` beside them, so the declaration is there wherever
    this can run at all. Metadata answers for an installed wheel with no source
    tree. If neither can answer, that is said out loud: a version this cannot
    establish is one nothing should guess at.
    """
    # Two up from `src/main.py` is the repository root.
    config = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if config.is_file():
        return tomllib.loads(config.read_text(encoding="utf-8"))["project"]["version"]

    try:
        return installed_version("carlos")
    except PackageNotFoundError:
        raise RuntimeError(
            f"Carlos cannot read its own version: {config} is not there and the "
            "package is not installed. Run it from a checkout, or with `uv run`."
        ) from None


class Settings(BaseModel):
    """Application settings.

    The address is deliberately predictable: this is a thing you open in a
    browser, so `localhost:4186` has to mean it every time. The
    monitoring-seam record's answer to instance identity - bind port 0 and
    write a run-file - is declined for that reason in `GOVERNANCE.md`, and
    declining the mechanism is not declining the requirement. `/healthz`
    answers it the other way, by reporting which instance answered.

    Both are overridable per process without editing anything: `CARLOS_HOST`,
    `CARLOS_PORT`, `CARLOS_DB`. An environment variable rather than a committed
    value, because a committed address publishes one workstation as a fact.
    """

    app_name: str = "Carlos"
    version: str = Field(default_factory=lambda: declared_version())
    # Read per instance, not once when this class is defined. A bare
    # `os.environ.get(...)` as a default is evaluated at import, so the
    # environment only ever reached these if it was set before the first
    # import — which made "overridable per process" thinner than it sounded,
    # and was invisible until a test set one and watched nothing happen.
    db_path: str = Field(
        default_factory=lambda: os.environ.get("CARLOS_DB", "data/db.json"))
    template_dir: str = "templates"
    static_dir: str = "static"
    host: str = Field(
        default_factory=lambda: os.environ.get("CARLOS_HOST", "0.0.0.0"))
    port: int = Field(
        default_factory=lambda: int(
            os.environ.get("CARLOS_PORT", str(DEFAULT_PORT))))
    # Off, and opt in with `CARLOS_RELOAD=1`.
    #
    # It does not reload here, and it is not free. Measured: uvicorn logs
    # "StatReload detected changes in 'src\main.py'. Reloading..." and goes on
    # serving the old code — an edit to this very line did not reach `/healthz`.
    # What it does deliver is a second process that owns the socket and hands it
    # to a child, so killing the server that answers leaves the parent to spawn
    # a replacement, and killing the parent leaves a listening socket with no
    # process behind it. That is the whole of this environment's
    # phantom-listener trap: three processes and an orphaned port, bought for a
    # feature that logs a lie.
    reload: bool = Field(
        default_factory=lambda: os.environ.get("CARLOS_RELOAD", "") == "1")
    # Which proxies this build believes about the scheme and host in front of
    # it.
    #
    # Starlette's own trailing-slash redirect is absolute - `/rack/` answers
    # with a full URL - so without this a deployment behind a proxy sends
    # somebody the address of the container it happens to be running in.
    # Loopback only by default, which is right for a workstation and for a
    # sidecar; a proxy on another host has to be named.
    forwarded_allow_ips: str = Field(
        default_factory=lambda: os.environ.get(
            "CARLOS_FORWARDED_ALLOW_IPS", "127.0.0.1"))

    def resolved_db_path(self) -> str:
        """Where the database actually is, not where it was asked for.

        `data/db.json` resolves against the working directory, so two clones -
        or one clone started from `src/` - have two different databases behind
        identical settings. That is the exact confusion the monitoring-seam
        record was written about, so what is reported is the resolved path.
        """
        return str(Path(self.db_path).resolve())


settings = Settings()
db_manager: DatabaseManager | None = None

# When this process started, and which process it is.
#
# Two clones answer `/healthz` identically without these, and a collector then
# attributes a measurement to whichever it happened to dial. The id is per
# process rather than per machine: two runs of the same clone, one after the
# other, are two instances and a stale answer from the first should not read as
# the second.
STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")
INSTANCE = uuid.uuid4().hex[:12]

# Seconds a stop waits for open responses before it cuts them. See `main()`.
STOP_WAITS = 2


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan."""
    global db_manager
    db_manager = DatabaseManager(settings.db_path)
    print(f"Database initialized at {settings.db_path}")
    yield
    if db_manager:
        db_manager.close()
    print("Application shutdown complete")


app = FastAPI(
    title=settings.app_name,
    version=settings.version,
    lifespan=lifespan,
)

static_path = Path(settings.static_dir)
static_path.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=settings.static_dir), name="static")

templates_path = Path(settings.template_dir)
templates_path.mkdir(exist_ok=True)
templates = Jinja2Templates(directory=settings.template_dir)


def asset(path: str) -> str:
    """A static URL that changes when the file does.

    Without this a browser is free to keep serving the copy it already has, and
    the result is the worst kind of bug report: the server log is clean, the
    status line reports success, and nothing on screen moves - because the page
    is running last week's JavaScript against this week's markup. The mtime is
    enough; the point is only that the URL differs once the bytes do.
    """
    candidate = Path(settings.static_dir) / path.lstrip("/")
    try:
        stamp = int(candidate.stat().st_mtime)
    except OSError:
        stamp = 0
    return f"/static/{path.lstrip('/')}?v={stamp}"


templates.env.globals["asset"] = asset


@app.middleware("http")
async def no_store_static(request: Request, call_next):
    """Static assets revalidate every time.

    This is a development tool served from disk, and a stale asset costs far
    more than the request it saves. A deployment that wants caching should set
    it deliberately rather than inherit it from a default nobody chose.
    """
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


# GET and HEAD together, here and on every page and probe below.
#
# FastAPI adds neither for you: a route declared `GET` answers `HEAD` with 405,
# and the things that send HEAD are exactly the things you meet on the way to a
# deployment - load balancer health probes, uptime monitors, link checkers, and
# `curl -I`. A 405 to a health probe is an instance marked down.
PAGE = ["GET", "HEAD"]


@app.api_route("/", methods=PAGE)
async def home(request: Request):
    """The bare port is the workspace.

    It used to land on a splash saying what this is, on the reasoning that
    opening a rack is a thing you choose. The rack answers that better than a
    page about it did: it opens on a rig, and the bar across the top says what
    the rack is and what this build is. A page you click through to get to the
    thing is a page between somebody and the thing.

    Still a redirect rather than serving the workspace at two addresses, so
    `/rack` stays the one address a reader can link to.

    The query string comes along. It was dropped, which is the kind of thing
    nothing notices until somebody shares a link with something in it and the
    person opening it gets a different page than the one they were sent.

    Relative, so a proxy in front of this does not have to be believed about its
    own hostname.
    """
    query = request.url.query
    return RedirectResponse(
        url=f"/rack?{query}" if query else "/rack", status_code=307)


@app.api_route("/rack", methods=PAGE, response_class=HTMLResponse)
async def rack(request: Request):
    """The patch workspace itself.

    The build is handed to the page rather than written into it. The splash
    measured its own figures for the same reason: a version typed into a
    template is wrong at the next release and nothing notices.
    """
    return templates.TemplateResponse(
        request,
        "demo.html",
        {
            "title": settings.app_name,
            "version": settings.version,
        },
    )


@app.api_route("/healthz", methods=PAGE)
async def healthz(request: Request):
    """Liveness, and which instance is alive.

    The version alone was a package constant - byte identical across every
    clone and every process on the machine - so two checkouts answered
    identically and nothing obtainable over HTTP told them apart. A collector
    then attributes a measurement to whichever it happened to dial, and the one
    case that matters is a stale process from an earlier session still holding
    the port and answering for the one you meant.

    `governance/qm/records/DRAFT-monitoring-seam-and-instance-identity.md` §5:
    identity is asserted before a measurement is attributed. What a caller
    needs to do that is the three things below, and it can match them against
    the port it dialed.

    **The port is observed, not declared.** It comes off the connection this
    request arrived on rather than off `settings`, because the whole point is
    to describe the socket that answered. A process serving on a port other
    than the one it was configured with is exactly the case worth catching, and
    a handler reading its own settings would report the configured one and hide
    it.
    """
    bound = request.scope.get("server") or (None, None)

    return {
        "ok": True,
        "app": settings.app_name,
        "version": settings.version,
        # Which instance answered.
        "instance": INSTANCE,
        # The process actually serving, which on Windows is the one thing the
        # operating system will not tell you reliably. `netstat` attributes a
        # uvicorn reload socket to the parent that bound it, and that parent is
        # gone - so the port shows a LISTENING owner that `taskkill` reports
        # does not exist, while the reloader's spawned child answers happily.
        # Asking the server which process it is beats inferring it, and it is
        # what `carlos stop` uses.
        "pid": os.getpid(),
        "started_at": STARTED_AT,
        "port": bound[1],
        "host": bound[0],
        "database": settings.resolved_db_path(),
        # A live read that cannot be aged cannot be quoted. See src/cadence.py.
        "generated_at": cadence.stamp(),
    }


@app.get("/api/cadence")
async def cadence_policy():
    """How often another application may ask, and what asking costs it.

    Two questions a peer has before it writes a loop - does calling this change
    anything, and how long is the answer good for - and neither is answerable
    from an OpenAPI description. Declared rather than guessed, because the
    guess is how a peer ends up polling a write endpoint every second.

    See `src/cadence.py`, and the monitoring-seam record behind it.
    """
    return cadence.declaration()


@app.get("/api/catalogue")
async def catalogue_index():
    """Everything another application needs to know what this build can build.

    One call, because the common case is a client wanting the whole palette. The
    per-device routes exist for a client that already knows the id it wants.
    """
    devices = catalogue.load_all()
    return {
        "categories": catalogue.categories(),
        "devices": [
            {
                "id": device.id,
                "maker": device.maker,
                "model": device.model,
                "category": device.category,
                "summary": device.summary,
                "fidelity": device.fidelity,
                "jacks": [j.model_dump(exclude_none=True) for j in device.jacks],
                "parameters": [p.model_dump(exclude_none=True) for p in device.parameters],
                # Optional: `irl` display falls back to the minimal arrangement
                # for a device nobody has laid out yet.
                "layout": (
                    device.layout.model_dump(exclude_none=True)
                    if device.layout else None
                ),
            }
            for device in devices.values()
        ],
    }


@app.get("/api/catalogue/categories")
async def catalogue_categories():
    """The device categories, with how many devices sit in each."""
    return {"categories": catalogue.categories()}


@app.get("/api/catalogue/devices/{device_id}")
async def catalogue_device(device_id: str):
    """One device, addressed by its stable id."""
    device = catalogue.load_all().get(device_id)
    if device is None:
        return JSONResponse(
            status_code=404,
            content={
                "ok": False,
                "error": f"no device {device_id!r} in this catalogue",
                "known": sorted(catalogue.load_all()),
            },
        )
    return device.model_dump(exclude_none=True)


@app.get("/api/catalogue/devices/{device_id}/examples")
async def catalogue_device_examples(device_id: str):
    """The worked examples shipped for one device.

    `simple` is the smallest thing worth doing with it; `complex` is one that
    earns it. Both are ordinary patch documents, importable as they stand.
    """
    if device_id not in catalogue.load_all():
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": f"no device {device_id!r} in this catalogue"},
        )
    return {"device": device_id, "examples": catalogue.examples_for(device_id)}


@app.get("/api/opening")
async def opening_rack():
    """The rig the workspace opens on.

    An ordinary `carlos.patch` document, served rather than built in the
    browser, so the first thing anyone sees is a file they can export, edit and
    import again. 204 when a build ships none: an empty rack is a workspace, not
    a failure.
    """
    document = catalogue.opening_rack()
    if document is None:
        return Response(status_code=204)
    return document


@app.get("/api/midi")
async def midi_info():
    """What this build understands of MIDI, and what it will not touch."""
    return {
        "accepts": ["raw bytes", "parsed messages"],
        "sources": ["channel", "note", "cc", "program", "pitchbend", "transport"],
        "reserved_cc": {
            "controllers": list(midi.RAD_RESERVED_CC),
            "why": (
                "rad drives its speed axes from these. A binding may watch them; "
                "giving them a second meaning would repurpose a shared vocabulary."
            ),
        },
    }


def _midi_explain(error: Exception) -> str:
    """What went wrong, without naming the library that noticed.

    Pydantic's own string carries the model name, an echo of the caller's input,
    a `type=` code and a versioned docs URL - `errors.pydantic.dev/2.11/...`,
    which tells a reader exactly which advisories to look up. `patch_format`
    already strips all of that for the patch endpoints; this is the same
    treatment for the MIDI ones, which were the last routes echoing the raw
    exception.
    """
    if isinstance(error, ValidationError):
        problems = []
        for item in error.errors():
            where = ".".join(str(part) for part in item.get("loc", ())) or "message"
            problems.append(f"{where}: {item.get('msg', 'is not valid')}")
        return "; ".join(problems) or "not a valid MIDI message"
    if isinstance(error, TypeError):
        return "bytes must be a list of integers"
    if isinstance(error, ValueError):
        return "every byte must be a whole number from 0 to 255"
    return "not a valid MIDI message"


@app.post("/api/midi/encode")
async def midi_encode(payload: dict):
    """Turn a message into the bytes a device will receive, or refuse it.

    The inverse of `/api/midi/parse`, and the check a caller can run before it
    sends anything. A device that receives a malformed message reports that it
    was malformed and can never say which byte, so the useful place to find out
    is here, while it is still a message.
    """
    try:
        return {"ok": True, "bytes": midi.encode(payload.get("message", payload))}
    except midi.MidiError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})
    except (ValidationError, TypeError, ValueError) as exc:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error": _midi_explain(exc)},
        )


@app.post("/api/midi/parse")
async def midi_parse(payload: dict):
    """Turn raw MIDI bytes into a message.

    Takes `{"bytes": [153, 36, 100]}`. Exposed because the parse is the fiddly
    half — running status, note-on-with-velocity-zero, 14-bit pitch bend — and a
    peer should not have to reimplement it to talk to this rack.
    """
    try:
        message = midi.parse(payload.get("bytes", []))
    except midi.MidiError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})
    except (ValidationError, TypeError, ValueError) as exc:
        # A malformed message is the caller's problem to see, not a traceback in
        # this process's log. `MidiError` covers what `midi.parse` raises
        # deliberately; these are what it raises by arithmetic, and a data byte
        # out of range is the commonest of them.
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error": _midi_explain(exc)},
        )
    return {"ok": True, "message": message.model_dump(exclude_none=True)}


@app.post("/api/midi/route")
async def midi_route(payload: dict):
    """Given bindings and a message, say which devices light up.

    Stateless: the caller supplies the bindings, so this is the same function
    the browser runs, answering for whatever rack the caller has rather than
    for one this process is holding.
    """
    try:
        bindings = [midi.load_binding(b) for b in payload.get("bindings", [])]
    except midi.MidiError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})
    except TypeError:
        # `{"bindings": 5}` and `{"bindings": null}` are not iterable, and the
        # comprehension raised before any binding was read. A string and a dict
        # both iterate, which is why this looked covered.
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error": "bindings must be a list"},
        )

    raw = payload.get("bytes")
    try:
        message = (
            midi.parse(raw) if raw is not None
            else midi.MidiMessage.model_validate(payload.get("message", {}))
        )
    except Exception as exc:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error": f"not a message: {_midi_explain(exc)}"},
        )

    activity = midi.route(bindings, message)
    return {
        "ok": True,
        "message": message.model_dump(exclude_none=True),
        "activity": [a.model_dump(exclude_none=True) for a in activity],
    }


@app.get("/api/transforms")
async def list_transforms():
    """The named transforms this build can apply to a patch on the way out."""
    return {"transforms": interop.transforms()}


@app.post("/api/transforms/{name}")
async def apply_transform(name: str, document: dict):
    """Apply one transform to a posted patch and return the result.

    Pure: nothing is stored and nothing is sent. This is the half of the seam
    another application can rely on today.
    """
    try:
        patch = patch_format.load(document)
    except patch_format.PatchFormatError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})

    try:
        result = interop.apply_transform(name, patch)
    except interop.InteropError as exc:
        return JSONResponse(status_code=404, content={"ok": False, "error": str(exc)})

    return {"ok": True, "transform": name, "result": result}


@app.get("/api/peers")
async def list_peers():
    """Applications Carlos is willing to call, and whether each is configured.

    A declared peer with no address resolves to `resolved: false` rather than
    being hidden, because "none declared" and "none configured" are different
    answers and only one of them is a problem.
    """
    return {"peers": interop.peer_status()}


@app.post("/api/peers/{peer_id}/{endpoint_name}/plan")
async def plan_outbound(peer_id: str, endpoint_name: str, document: dict):
    """What a call to a peer would be, without making it.

    This build plans outbound calls and does not send them; the response says so
    in its own body. Everything a caller needs to review the request first —
    method, URL, side effect, transformed body — is here.
    """
    try:
        patch = patch_format.load(document)
    except patch_format.PatchFormatError as exc:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})

    try:
        return interop.plan(peer_id, endpoint_name, patch)
    except interop.InteropError as exc:
        return JSONResponse(status_code=404, content={"ok": False, "error": str(exc)})


@app.get("/api/patch/format")
async def patch_format_info():
    """What interchange format this build reads and writes."""
    return {
        "format": patch_format.FORMAT_NAME,
        "version": patch_format.FORMAT_VERSION,
    }


@app.post("/api/patch/validate")
async def validate_patch(document: dict):
    """Check a patch document against the format, without storing it.

    Stateless on purpose: importing a patch is a browser operation, and this
    endpoint exists so a caller on any side of the seam can ask whether a
    document is readable before acting on it.
    """
    try:
        patch = patch_format.load(document)
    except patch_format.PatchFormatError as exc:
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error": str(exc)},
        )
    return {
        "ok": True,
        "name": patch.name,
        "modules": len(patch.modules),
        "connections": len(patch.connections),
    }


# The rack as the hub has left it. In this process and nowhere else: a restart
# begins again at revision 0, facing the way the opening rig faces. It names
# the instance `/healthz` does, so a hub and a collector read one id.
rack_from_the_hub = family.Rack(catalogue.opening_rack(), version=settings.version,
                                instance=INSTANCE)


@app.post("/family/cue")
async def family_cue(request: Request):
    """Take one cue's action for this member from the performing family's hub.

    The body is read here rather than declared, so that a body which is not
    JSON, or not an object, is answered in this route's own words with a 422
    rather than in FastAPI's. See `src/family.py`.
    """
    try:
        body = json.loads(await request.body())
    except ValueError:  # not JSON, or not UTF-8
        return JSONResponse(status_code=422,
                            content={"ok": False, "error": "the body is not JSON"})
    status, answer = rack_from_the_hub.receive(body)
    return JSONResponse(status_code=status, content=answer)


@app.api_route("/family/state", methods=PAGE)
async def family_state():
    """The patch and facing the hub has left the rack in, and the cue that did it.

    Every open rack tab reads this once a second, which is how a cue reaches it.
    """
    return JSONResponse(rack_from_the_hub.snapshot(), headers=family.OPEN)


@app.api_route("/family/identity", methods=PAGE)
async def family_identity():
    """What answers on this port: the member, its family and contract, and this instance."""
    return JSONResponse(rack_from_the_hub.identity(), headers=family.OPEN)


# GET alone: a stream has no end for a HEAD to stand in for.
@app.get("/family/events")
async def family_events(request: Request):
    """The state as a stream: at once, then at every cue taken, until the follower goes."""
    return StreamingResponse(
        family.frames(rack_from_the_hub, request.is_disconnected),
        media_type="text/event-stream",
        # A proxy that buffers would hold each event until the next one.
        headers={**family.OPEN, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def lan_address() -> str | None:
    """This machine's address on the network, or `None` if it has none.

    No packet is sent: a UDP socket has no handshake, so connecting one only
    asks the routing table which local address would be used to reach that
    destination. The destination is never contacted and need not exist, which
    is why this answers instantly offline instead of timing out.
    """
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1: reserved, unroutable.
        return probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()


def reachable_urls(host: str, port: int) -> list[str]:
    """The addresses a browser can actually open, given what we bound.

    `0.0.0.0` is not one of them. It is a bind address meaning "every
    interface", and it is the address uvicorn prints on startup — so the one
    URL the server offers you is the one Chrome refuses with
    `ERR_ADDRESS_INVALID`. Firefox and curl are more forgiving on some
    platforms, which makes it worse rather than better: it works until the
    person it does not work for is the one you handed the link to.

    Binding every interface stays right, because it is what lets a phone or a
    tablet on the same network reach this. Only the advertisement was wrong.
    """
    if host in ("0.0.0.0", "::", ""):
        urls = [f"http://127.0.0.1:{port}/"]
        lan = lan_address()
        if lan and lan != "127.0.0.1":
            urls.append(f"http://{lan}:{port}/")
        return urls
    return [f"http://{host}:{port}/"]


def port_is_free(host: str, port: int) -> bool:
    """Whether we can take the port, asked by trying to take it.

    Not a guarantee — something can claim it between this and uvicorn's own
    bind — and it is not meant to be one. It exists so the failure has a
    sentence a person can act on instead of one ERROR line among the INFO,
    printed *after* "Application startup complete" and after this program has
    already told you the address to open. That combination is how you end up
    reading an hour-old server and believing it is yours.

    No HTTP client here, deliberately: `src/` is forbidden one, so this cannot
    ask `/healthz` who the occupant is. It says which command will.

    It refuses what uvicorn's own bind refuses, and no more: a listener. A
    server that has just stopped leaves the port's connections in TIME_WAIT for
    a minute, which a plain bind refuses and uvicorn's, with SO_REUSEADDR,
    takes; so the probe binds as uvicorn does. Not on Windows, where
    SO_REUSEADDR lets a second socket share a port that is in use.
    """
    import os
    import socket

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name != "nt":
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind(("" if host in ("0.0.0.0", "::") else host, port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def main() -> None:
    import uvicorn

    # `flush=True` on every line, because this is the first thing anybody
    # reads and it is written to a pipe as often as to a terminal. Python
    # block-buffers a pipe, so without the flush the banner sits in the buffer
    # while the server runs — it appeared in a terminal and vanished under
    # `carlos dev`, which is exactly the audience that needs it.
    if not port_is_free(settings.host, settings.port):
        print(flush=True)
        print(f"  :{settings.port} is already taken, so this did not start.",
              flush=True)
        print("  `carlos status` names who has it, `carlos stop` frees it.",
              flush=True)
        print(flush=True)
        raise SystemExit(1)

    urls = reachable_urls(settings.host, settings.port)
    print(flush=True)
    print(f"  {settings.app_name} is at {urls[0]}", flush=True)
    for other in urls[1:]:
        print(f"  and on this network at {other}", flush=True)
    print("  (uvicorn will say 0.0.0.0 below; that is the bind, not a URL)",
          flush=True)
    print(flush=True)

    uvicorn.run(
        "main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
        # A deployment sits behind something. Told which proxies to believe,
        # this build reports the address a person typed rather than the one the
        # container answers on.
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        # A follower's event stream has no end of its own, and uvicorn waits
        # for every open response before it stops: measured, one follower
        # still attached held a stop open for as long as it stayed. Past this
        # many seconds the stream is cut and the stop goes on.
        timeout_graceful_shutdown=STOP_WAITS,
    )


if __name__ == "__main__":
    main()
