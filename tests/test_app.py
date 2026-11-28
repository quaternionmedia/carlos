import asyncio
import json
import os
from pathlib import Path
import re
import unittest

from src.main import app, healthz, patch_format_info, validate_patch
from src import patch_format


class _arrived_on:
    """The half of a request `healthz` reads: which socket it came in on.

    A stand-in rather than a real request, because the handler's whole job here
    is to describe the connection rather than to parse anything from it.
    """

    def __init__(self, server):
        self.scope = {"server": server}


class AppSmokeTests(unittest.TestCase):
    def test_healthz(self):
        # `healthz` reads the connection it arrived on, so a caller has to
        # supply one. That is the point of it: the port is observed rather
        # than read back off the settings that asked for it.
        answered = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))

        self.assertTrue(answered["ok"])
        self.assertEqual(answered["app"], "Carlos")
        # The declaration, not the number. Typing it here made a third
        # copy of the fact, which is what the class below exists to stop.
        self.assertEqual(
            answered["version"], OneDeclaredVersionTests().declared())

    def test_healthz_names_the_instance_that_answered(self):
        # A package constant is identical across every clone and every
        # process, so two checkouts answered the same and a collector could
        # not tell which one it had reached. These are what tell them apart.
        answered = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))

        for named in ("instance", "pid", "started_at", "port", "host", "database"):
            with self.subTest(named):
                self.assertIsNotNone(answered.get(named))

    def test_it_reports_the_process_that_is_serving(self):
        # The one thing the operating system will not reliably say on Windows:
        # `netstat` blames the parent that bound the socket, which by then has
        # exited, while the reloader's spawned child is the one answering.
        import os

        answered = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))
        self.assertEqual(answered["pid"], os.getpid())

    def test_the_port_is_the_one_that_answered_not_the_one_configured(self):
        # The case worth catching is a process serving somewhere other than
        # where it was configured - a handler reading its own settings would
        # report the configured port and hide exactly that.
        from src.main import settings

        odd = settings.port + 4321
        answered = asyncio.run(healthz(_arrived_on(("127.0.0.1", odd))))

        self.assertEqual(answered["port"], odd)
        self.assertNotEqual(answered["port"], settings.port)

    def test_a_taken_port_is_reported_as_taken(self):
        # The failure this replaces: uvicorn printed the address to open, then
        # "Application startup complete", and only then one ERROR line saying
        # it never bound. Whoever already held the port answered the URL, so
        # the server looked up and was not running.
        import socket

        from src.main import port_is_free

        squatter = socket.socket()
        squatter.bind(("127.0.0.1", 0))
        squatter.listen(1)
        taken = squatter.getsockname()[1]
        try:
            self.assertFalse(port_is_free("127.0.0.1", taken))
        finally:
            squatter.close()

    def test_a_free_port_is_reported_as_free(self):
        import socket

        from src.main import port_is_free

        finder = socket.socket()
        finder.bind(("127.0.0.1", 0))
        free = finder.getsockname()[1]
        finder.close()

        self.assertTrue(port_is_free("127.0.0.1", free))

    @unittest.skipIf(os.name == "nt", "TIME_WAIT and SO_REUSEADDR mean another thing on Windows")
    def test_a_port_a_server_has_just_let_go_is_free(self):
        # A carlos that has just stopped leaves its port's connections in TIME_WAIT
        # for a minute. uvicorn's own bind takes the port then; a probe stricter
        # than that bind refused it, and a carlos started again by its hub exited
        # with ":4186 is already taken" until the minute was out.
        import socket

        from src.main import port_is_free

        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn's listener
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        accepted, _ = server.accept()
        accepted.close()  # the server's side closes first, so the TIME_WAIT is on its port
        client.close()
        server.close()

        self.assertTrue(port_is_free("127.0.0.1", port))

    def test_checking_the_port_does_not_keep_it(self):
        # A probe that held what it tested would make the real bind fail.
        import socket

        from src.main import port_is_free

        finder = socket.socket()
        finder.bind(("127.0.0.1", 0))
        free = finder.getsockname()[1]
        finder.close()

        self.assertTrue(port_is_free("127.0.0.1", free))
        after = socket.socket()
        try:
            after.bind(("127.0.0.1", free))
        finally:
            after.close()

    def test_the_advertised_address_is_never_the_bind_address(self):
        # `0.0.0.0` means "every interface" to a listener and nothing at all
        # to a browser: Chrome answers ERR_ADDRESS_INVALID. uvicorn prints it
        # on startup regardless, so for the life of this project the one URL
        # the server offered was one that could not be opened.
        from src.main import reachable_urls

        for host in ("0.0.0.0", "::", ""):
            urls = reachable_urls(host, 4186)
            self.assertTrue(urls, f"{host!r} advertised nothing")
            for url in urls:
                self.assertNotIn("0.0.0.0", url)
                self.assertNotIn("[::]", url)
            self.assertEqual(urls[0], "http://127.0.0.1:4186/")

    def test_a_specific_bind_is_advertised_as_itself(self):
        from src.main import reachable_urls

        self.assertEqual(
            reachable_urls("127.0.0.1", 9001), ["http://127.0.0.1:9001/"])

    def test_the_port_it_advertises_is_the_port_it_was_given(self):
        from src.main import reachable_urls

        for url in reachable_urls("0.0.0.0", 8123):
            self.assertTrue(url.endswith(":8123/"), url)

    def test_finding_the_network_address_sends_nothing_and_cannot_hang(self):
        # A UDP socket has no handshake, so connecting one only asks the
        # routing table which local address it would use. The destination is
        # TEST-NET-1, reserved and unroutable, and is never contacted — which
        # is what makes this safe to call on every startup, offline included.
        from src.main import lan_address

        found = lan_address()
        if found is not None:
            self.assertRegex(found, r"^\d+\.\d+\.\d+\.\d+$")

    def test_the_bare_port_keeps_the_query_it_was_given(self):
        """A shared link with something in it opens the page it was sent for.

        The redirect dropped the query. Nothing notices that until somebody
        shares an address with a parameter on it and the person opening it gets
        a different page than the one they were sent.
        """
        import asyncio

        from src.main import home

        class _Asked:
            def __init__(self, query):
                self.url = type("U", (), {"query": query})()

        landed = asyncio.run(home(_Asked("patch=demo&mode=irl")))
        self.assertEqual(landed.headers["location"], "/rack?patch=demo&mode=irl")

        bare = asyncio.run(home(_Asked("")))
        self.assertEqual(bare.headers["location"], "/rack")

    def test_the_redirect_is_relative(self):
        # A proxy in front of this should not have to be believed about its own
        # hostname, and an absolute redirect is this build guessing at one.
        import asyncio

        from src.main import home

        class _Asked:
            url = type("U", (), {"query": ""})()

        landed = asyncio.run(home(_Asked()))
        self.assertTrue(landed.headers["location"].startswith("/"))
        self.assertNotIn("://", landed.headers["location"])

    def test_the_pages_and_the_probe_answer_head(self):
        """A GET-only route answers HEAD with 405.

        FastAPI adds neither for you, and the things that send HEAD are exactly
        the things met on the way to a deployment: load balancer probes, uptime
        monitors, link checkers, `curl -I`. A 405 to a health probe is an
        instance marked down.
        """
        from src.main import app

        wanted = {"/": {"GET", "HEAD"}, "/rack": {"GET", "HEAD"},
                  "/healthz": {"GET", "HEAD"}}
        found = {
            route.path: set(route.methods)
            for route in app.routes
            if getattr(route, "path", None) in wanted
        }
        for path, methods in wanted.items():
            with self.subTest(path):
                self.assertTrue(methods <= found.get(path, set()),
                                f"{path} answers {found.get(path)}")

    def test_which_proxies_are_believed_is_settable(self):
        # Loopback by default, which is right for a workstation and a sidecar.
        # A proxy on another host has to be named rather than assumed.
        import os

        from src.main import Settings

        self.assertEqual(Settings().forwarded_allow_ips, "127.0.0.1")
        os.environ["CARLOS_FORWARDED_ALLOW_IPS"] = "10.0.0.0/8"
        try:
            self.assertEqual(Settings().forwarded_allow_ips, "10.0.0.0/8")
        finally:
            del os.environ["CARLOS_FORWARDED_ALLOW_IPS"]

    def test_reload_is_off_by_default(self):
        # It does not reload here, and the reloader process it adds owns the
        # socket and hands it to a child — so killing the server that answers
        # leaves a parent to spawn another, and killing the parent leaves a
        # listening socket with nothing behind it. Measured: reload on leaves
        # two processes and an orphaned port after a stop; reload off leaves
        # neither. A default that costs that much for nothing is not a default.
        from src.main import Settings

        self.assertFalse(Settings().reload)

    def test_reload_can_still_be_asked_for(self):
        import os
        from src.main import Settings

        os.environ["CARLOS_RELOAD"] = "1"
        try:
            self.assertTrue(Settings().reload)
        finally:
            del os.environ["CARLOS_RELOAD"]

    def test_the_database_path_is_resolved(self):
        # `data/db.json` means two different files from two working
        # directories, which is the confusion this reports its way out of.
        from pathlib import Path

        answered = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))
        self.assertTrue(Path(answered["database"]).is_absolute())

    def test_two_answers_from_one_process_name_the_same_instance(self):
        # The id is per process. Two reads of one server are one instance;
        # anything else would make a collector see churn that is not there.
        first = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))
        second = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))

        self.assertEqual(first["instance"], second["instance"])
        self.assertEqual(first["started_at"], second["started_at"])

    def test_app_metadata_and_routes(self):
        routes = {route.path for route in app.routes}

        self.assertEqual(app.title, "Carlos")
        self.assertIn("/", routes)
        self.assertIn("/healthz", routes)
        self.assertIn("/static", routes)
        self.assertIn("/api/patch/format", routes)
        self.assertIn("/api/patch/validate", routes)

    def test_the_workspace_page_renders(self):
        """`/rack` is rendered here, not only declared.

        Every other check in this class asks whether a route exists. The page
        itself was rendered by nothing but the browser job, so a starlette that
        dropped the `TemplateResponse(name, {"request": ...})` form turned it
        into a 500 that the hermetic suite passed straight over, and the
        browser job reported only as thirty-second timeouts.
        """
        from starlette.requests import Request

        from src.main import rack

        asked = Request({
            "type": "http", "method": "GET", "path": "/rack",
            "headers": [], "query_string": b"", "scheme": "http",
            "server": ("127.0.0.1", 4186), "root_path": "",
            "app": app, "router": app.router,
        })
        answered = asyncio.run(rack(asked))

        self.assertEqual(answered.status_code, 200)
        self.assertIn("Carlos - Synth Patch Workspace", answered.body.decode())

    def test_demo_is_local_first(self):
        html = Path("templates/demo.html").read_text()

        self.assertIn("Carlos - Synth Patch Workspace", html)
        # Assets go through asset() for cache-busting, so the assertion is that
        # the motion library is served from this app rather than fetched.
        self.assertIn("asset('anime-shim.js')", html)
        self.assertNotIn("cdnjs.cloudflare.com", html)
        self.assertNotIn("//cdn.", html)


def valid_patch(**overrides):
    document = {
        "format": "carlos.patch",
        "version": 1,
        "name": "Test Patch",
        "modules": [
            {"id": "a", "type": "carlos.vco", "parameters": {"frequency": 64.0}},
            {"id": "b", "type": "carlos.vcf", "view": "back", "parameters": {"cutoff": 40.0}},
        ],
        "connections": [
            {
                "source": {"module": "a", "jack": "audio_out"},
                "target": {"module": "b", "jack": "audio_in"},
            }
        ],
    }
    document.update(overrides)
    return document


class PatchFormatTests(unittest.TestCase):
    def test_round_trip_of_a_valid_document(self):
        patch = patch_format.load(valid_patch())

        self.assertEqual(patch.name, "Test Patch")
        self.assertEqual(len(patch.modules), 2)
        self.assertEqual(patch.connections[0].source.jack, "audio_out")

    def test_view_is_per_module_and_defaults_to_front(self):
        patch = patch_format.load(valid_patch())

        self.assertEqual(patch.modules[0].view, "front")  # absent -> front
        self.assertEqual(patch.modules[1].view, "back")

    def test_invented_view_is_refused(self):
        document = valid_patch(
            modules=[{"id": "a", "type": "carlos.vco", "view": "sideways"}],
            connections=[],
        )
        with self.assertRaises(patch_format.PatchFormatError):
            patch_format.load(document)

    def test_a_cable_carries_no_side_of_its_own(self):
        # Side is fixed by the module definition that declares the jack, so a
        # document that tries to state it is refused rather than half-honoured.
        document = valid_patch(
            connections=[
                {
                    "side": "front",
                    "source": {"module": "a", "jack": "audio_out"},
                    "target": {"module": "b", "jack": "audio_in"},
                }
            ]
        )
        with self.assertRaises(patch_format.PatchFormatError) as caught:
            patch_format.load(document)
        self.assertIn("side", str(caught.exception))

    def test_front_to_back_cable_is_accepted(self):
        # Running a lead round the back is legal, and the format says nothing
        # about it either way - which is the point of not storing a side.
        document = valid_patch(
            connections=[
                {
                    "source": {"module": "a", "jack": "sub_out"},
                    "target": {"module": "b", "jack": "audio_in"},
                }
            ]
        )
        self.assertEqual(len(patch_format.load(document).connections), 1)

    def test_empty_rack_is_a_valid_patch(self):
        patch = patch_format.load(valid_patch(modules=[], connections=[]))
        self.assertEqual(patch.modules, [])

    def test_empty_helper_matches_the_format(self):
        patch = patch_format.empty("Nothing Yet")
        self.assertEqual(patch.format, patch_format.FORMAT_NAME)
        self.assertEqual(patch.version, patch_format.FORMAT_VERSION)
        self.assertEqual(patch.name, "Nothing Yet")

    def test_foreign_format_is_refused(self):
        with self.assertRaises(patch_format.PatchFormatError) as caught:
            patch_format.load(valid_patch(format="ableton.set"))
        self.assertIn("ableton.set", str(caught.exception))

    def test_future_version_is_refused_rather_than_half_read(self):
        # One past whatever this build writes, so the test keeps meaning the
        # same thing after a version bump instead of asserting about a version
        # that has since become readable.
        future = patch_format.FORMAT_VERSION + 1
        with self.assertRaises(patch_format.PatchFormatError) as caught:
            patch_format.load(valid_patch(version=future))
        self.assertIn(f"version {future}", str(caught.exception))

    def test_unknown_top_level_field_is_refused(self):
        with self.assertRaises(patch_format.PatchFormatError):
            patch_format.load(valid_patch(tempo=120))

    def test_duplicate_module_ids_are_refused(self):
        document = valid_patch(
            modules=[
                {"id": "a", "type": "carlos.vco", "parameters": {}},
                {"id": "a", "type": "carlos.vcf", "parameters": {}},
            ],
            connections=[],
        )
        with self.assertRaises(patch_format.PatchFormatError) as caught:
            patch_format.load(document)
        self.assertIn("duplicate module id", str(caught.exception))

    def test_connection_to_absent_module_is_refused(self):
        document = valid_patch(
            connections=[
                {
                    "source": {"module": "a", "jack": "audio_out"},
                    "target": {"module": "ghost", "jack": "audio_in"},
                }
            ]
        )
        with self.assertRaises(patch_format.PatchFormatError) as caught:
            patch_format.load(document)
        self.assertIn("ghost", str(caught.exception))

    def test_self_patch_is_refused(self):
        document = valid_patch(
            connections=[
                {
                    "source": {"module": "a", "jack": "audio_out"},
                    "target": {"module": "a", "jack": "audio_out"},
                }
            ]
        )
        with self.assertRaises(patch_format.PatchFormatError):
            patch_format.load(document)

    def test_a_list_is_not_a_patch(self):
        with self.assertRaises(patch_format.PatchFormatError) as caught:
            patch_format.load([])
        self.assertIn("JSON object", str(caught.exception))


class PatchEndpointTests(unittest.TestCase):
    def test_format_endpoint_matches_the_module(self):
        self.assertEqual(
            asyncio.run(patch_format_info()),
            {"format": patch_format.FORMAT_NAME, "version": patch_format.FORMAT_VERSION},
        )

    def test_validate_accepts_a_good_document(self):
        result = asyncio.run(validate_patch(valid_patch()))

        self.assertEqual(result["ok"], True)
        self.assertEqual(result["modules"], 2)
        self.assertEqual(result["connections"], 1)

    def test_validate_reports_422_with_a_reason(self):
        response = asyncio.run(validate_patch(valid_patch(version=99)))

        self.assertEqual(response.status_code, 422)
        self.assertIn(b"version 99", response.body)


class MalformedInputIsAnsweredTests(unittest.TestCase):
    """Ordinary bad input is the caller's to see, not this process's to raise on.

    `midi.parse` checks that a byte is *present*, never that it is in range, and
    `MidiMessage.value` is widened to 16383 for pitch bend so it no longer
    constrains the 7-bit fields sharing it. Every case below raised past the
    `MidiError` handler and became a 500 — including a single corrupted data
    byte, which is the likeliest malformed input this endpoint will ever meet.

    The sibling route already caught broadly and answered 422. The asymmetry was
    the tell.
    """

    def answer(self, handler, payload):
        result = asyncio.run(handler(dict(payload)))
        code = getattr(result, "status_code", 200)
        body = json.loads(result.body) if code != 200 else result
        return code, body

    def test_a_byte_out_of_range_is_refused_not_raised(self):
        from src.main import midi_parse
        for label, payload in (
            ("note above 127", {"bytes": [144, 200, 100]}),
            ("pitch bend past 16383", {"bytes": [224, 0, 200]}),
        ):
            with self.subTest(label):
                code, body = self.answer(midi_parse, payload)
                self.assertEqual(code, 422)
                self.assertFalse(body["ok"])

    def test_bytes_that_are_not_a_list_of_numbers_are_refused(self):
        from src.main import midi_parse
        for label, payload in (
            ("a string", {"bytes": "hello"}),
            ("null", {"bytes": None}),
            ("floats", {"bytes": [1.5, 2, 3]}),
        ):
            with self.subTest(label):
                code, _ = self.answer(midi_parse, payload)
                self.assertEqual(code, 422)

    def test_bindings_that_are_not_a_list_are_refused(self):
        from src.main import midi_route
        for label, payload in (
            ("an int", {"bindings": 5, "bytes": [144, 36, 1]}),
            ("null", {"bindings": None, "bytes": [144, 36, 1]}),
        ):
            with self.subTest(label):
                code, body = self.answer(midi_route, payload)
                self.assertEqual(code, 422)
                self.assertIn("list", body["error"])

    def test_a_valid_message_still_parses(self):
        # The other half: a handler that refuses everything is not a fix.
        from src.main import midi_parse
        code, body = self.answer(midi_parse, {"bytes": [144, 36, 100]})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])

    def test_no_error_body_names_the_library_that_noticed(self):
        """Pydantic's own string carries the model name, an echo of the input, a
        `type=` code and a versioned docs URL — which tells a reader exactly
        which advisories to look up. `patch_format._explain` exists to strip
        that and the patch routes use it; the MIDI routes were the last ones
        echoing the raw exception.
        """
        from src.main import midi_parse, midi_route
        bodies = []
        for handler, payload in (
            (midi_parse, {"bytes": [144, 200, 100]}),
            (midi_route, {"bindings": [], "message": {"type": "bogus"}}),
        ):
            code, body = self.answer(handler, payload)
            self.assertEqual(code, 422)
            bodies.append(body["error"])

        for text in bodies:
            with self.subTest(text[:40]):
                for leak in ("pydantic", "errors.pydantic.dev", "MidiMessage",
                             "input_value", "type=", "For further information"):
                    self.assertNotIn(leak, text, f"error body names {leak}")


class ReadableMeansSerialisableTests(unittest.TestCase):
    """`validate` answers "is this readable before I act on it".

    `"NaN"` and `"Infinity"` are valid JSON strings that pydantic coerces to
    floats, so a document carrying one validated clean and then could not be
    serialised: FastAPI's JSONResponse uses `allow_nan=False`, and the transform
    raised at serialisation with the validator having passed it. A seam that
    says yes to a document it then chokes on is answering the wrong question.
    """

    def doc(self, value):
        return {
            "format": "carlos.patch", "version": 3,
            "modules": [{"id": "a", "type": "carlos.vco",
                         "parameters": {"frequency": value}}],
            "connections": [], "groups": [], "midi": [],
        }

    def test_a_patch_that_cannot_be_serialised_is_not_called_readable(self):
        from src.main import validate_patch, apply_transform
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(value):
                answer = asyncio.run(validate_patch(self.doc(value)))
                self.assertEqual(getattr(answer, "status_code", 200), 422)

                moved = asyncio.run(apply_transform("identity", self.doc(value)))
                self.assertEqual(getattr(moved, "status_code", 200), 422)

    def test_an_ordinary_value_is_untouched(self):
        from src.main import validate_patch, apply_transform
        answer = asyncio.run(validate_patch(self.doc(64)))
        self.assertEqual(getattr(answer, "status_code", 200), 200)
        moved = asyncio.run(apply_transform("identity", self.doc(64)))
        self.assertEqual(getattr(moved, "status_code", 200), 200)


class ImportedTextIsEscapedTests(unittest.TestCase):
    """A row label comes from a file somebody opened.

    Import validates ids, membership and versions and never a label's content.
    Every other interpolation in `models.js` goes through `attr` and the status
    line is `textContent`; the row header was the one spot building `innerHTML`
    from an imported string.
    """

    def test_the_group_header_escapes_its_label(self):
        source = Path("static/models.js").read_text(encoding="utf-8")
        self.assertIn(
            'rack-group-label">${attr(group.label)}', source,
            "the row header interpolates an imported label without escaping it",
        )


class DocumentedHealthTests(unittest.TestCase):
    """A probe's contract is the payload, so the docs get held to it.

    Two documents show a `/healthz` sample and both were wrong, differently:
    `DEPLOYING.md` had eight of the ten keys, missing `ok` and `app` -- and `ok`
    is the one a health probe is most likely to read -- while `docs/interop.md`
    had nine, missing `pid`. Neither was stale in the ordinary way; they were
    hand-written from a payload that had since grown, and nothing compared them
    with it.

    Found by starting the app and reading what it answers rather than by reading
    the documents, which is the only way this class of error surfaces: every
    sample was well-formed, plausible, and describing an endpoint that answers
    something else.
    """

    SAMPLE = re.compile(r"```json\n(\{.*?\})\n```", re.DOTALL)

    def answered(self) -> set[str]:
        return set(asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123)))))

    def documented(self):
        """Every fenced JSON block that is a health payload, by filename."""
        for name in ("DEPLOYING.md", "docs/interop.md"):
            body = Path(name).read_text(encoding="utf-8")
            for block in self.SAMPLE.findall(body):
                # A health sample is the one carrying the identity pair. Keyed
                # on content rather than on position, so moving the section does
                # not quietly drop it from the check.
                if '"instance"' in block and '"generated_at"' in block:
                    yield name, block

    def test_the_documents_show_a_health_payload_at_all(self):
        # Guarding an empty set is how a check that stopped finding its subject
        # keeps reporting green.
        self.assertEqual(
            sorted(name for name, _ in self.documented()),
            ["DEPLOYING.md", "docs/interop.md"],
        )

    def test_every_documented_payload_has_the_keys_it_answers(self):
        answered = self.answered()
        for name, block in self.documented():
            with self.subTest(name):
                shown = set(json.loads(block))
                self.assertEqual(
                    shown, answered,
                    f"{name} documents {sorted(shown)} and /healthz answers "
                    f"{sorted(answered)}. Missing: {sorted(answered - shown)}; "
                    f"invented: {sorted(shown - answered)}",
                )


class OneDeclaredVersionTests(unittest.TestCase):
    """The version is declared once, and the number a reader sees is that one.

    It was two literals - `pyproject.toml` and a default on `Settings` - with
    nothing comparing them. That is the project's own rule about derived state
    applied to the one fact a release is named after: the copy in the bar and on
    `/healthz` is what a person reads, the copy in the package metadata is what
    a `v*` tag is cut against, and a bump in either place would have shown the
    wrong number in the other with nothing going red.
    """

    def declared(self) -> str:
        import tomllib
        config = tomllib.loads(
            Path("pyproject.toml").read_text(encoding="utf-8"))
        return config["project"]["version"]

    def test_the_app_reports_the_version_pyproject_declares(self):
        from src.main import Settings
        self.assertEqual(Settings().version, self.declared())

    def test_the_source_carries_no_version_literal(self):
        # The structural half. The test above passes the moment two literals
        # happen to agree, which is exactly the state this came from - so the
        # thing that made drift possible is refused rather than only measured.
        source = Path("src/main.py").read_text(encoding="utf-8")
        self.assertNotRegex(
            source, r"""version\s*:\s*str\s*=\s*['\"]\d""",
            "src/main.py declares a version literal again; read it from "
            "pyproject.toml instead",
        )

    def test_what_the_endpoints_say_is_the_declared_version(self):
        # End to end, because the two above are about the source and a reader
        # meets the number through an endpoint.
        health = asyncio.run(healthz(_arrived_on(("127.0.0.1", 8123))))
        self.assertEqual(health["version"], self.declared())


class FrontendContractTests(unittest.TestCase):
    """The browser is the other implementation of the format, so the two
    declarations are checked against each other rather than trusted."""

    def setUp(self):
        self.models = Path("static/models.js").read_text()

    def test_frontend_declares_the_same_format_and_version(self):
        self.assertIn(f"const PATCH_FORMAT = '{patch_format.FORMAT_NAME}'", self.models)
        self.assertIn(f"const PATCH_VERSION = {patch_format.FORMAT_VERSION}", self.models)

    def test_devices_with_jacks_on_both_sides_exist_in_the_catalogue(self):
        # This used to grep models.js for the strings 'front' and 'back'. Once
        # the definitions moved into the catalogue those strings survived only
        # in comments and defaults, so the check passed while asserting nothing.
        # Ask the catalogue, which is now where the answer lives.
        from src import catalogue

        both = [
            d for d in catalogue.load_all().values()
            if any(j.side == "front" for j in d.jacks)
            and any(j.side == "back" for j in d.jacks)
        ]
        self.assertTrue(both, "no device has jacks on both sides")

    def test_a_letter_turns_the_rack_and_tab_is_left_alone(self):
        # Turning was on `Tab`, guarded by "unless something focusable already
        # has it". At load nothing is focused, so the first Tab turned the rack
        # and so did every one after it: seventeen focusable controls, none of
        # them reachable. Measured in a real browser, which is the only place
        # it was visible — the stub pre-focused a knob and so only ever tested
        # the half of the rule that worked.
        #
        # A string assertion cannot see that, which is why
        # `tests/browser/test_without_a_pointer.py` is where the property now
        # lives. This one holds the line the source can state: Tab is not a key
        # this file has an opinion about.
        main = Path("static/main.js").read_text()
        source = re.sub(r"//.*$", "", main, flags=re.M)

        self.assertIn("flipView", source)
        self.assertNotIn("'Tab'", source)
        self.assertNotIn('"Tab"', source)

    def test_escape_deselects(self):
        main = Path("static/main.js").read_text()

        self.assertIn("'Escape'", main)
        self.assertIn("deselect", main)

    def test_turning_is_available_per_device_and_for_all(self):
        self.assertIn("turnModule(id, step = 1)", self.models)
        self.assertIn("flipAll(step = 1)", self.models)
        # Tab routes to one or the other depending on the selection.
        self.assertIn("this.selected", self.models)

    def test_cables_carry_no_stored_side(self):
        # The exporter must not reintroduce the field the format dropped.
        exporter = self.models.split("exportState()")[1].split("importState")[0]
        self.assertNotIn("side,", exporter)


if __name__ == "__main__":
    unittest.main()
