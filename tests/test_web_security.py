"""Test 4 (SPEC §11): web security with FastAPI's TestClient."""
import pytest
from fastapi.testclient import TestClient

from pricemigrate.core.stripe_io import StripeIO
from pricemigrate.jobs import Jobs
from pricemigrate.store import Store
from pricemigrate.web.app import create_app
from pricemigrate.web.security import Security

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
SECRET_KEY = "rk_test_51SuperSecretKeyValue0123456789"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "pm.db")
    yield s
    s.close()


@pytest.fixture
def app(store):
    jobs = Jobs(store, lambda conn: StripeIO(SECRET_KEY))
    return create_app(store, jobs, Security(port=PORT))


@pytest.fixture
def sec(app):
    return app.state.security


@pytest.fixture
def anon(app):
    with TestClient(app, base_url=BASE) as c:
        yield c


@pytest.fixture
def client(app, sec):
    with TestClient(app, base_url=BASE) as c:
        r = c.get(f"/auth?token={sec.token}", follow_redirects=False)
        assert r.status_code == 303
        yield c


def post(client, path, sec, origin=BASE, csrf=True, **kw):
    headers = {"origin": origin} if origin else {}
    data = {"csrf_token": sec.csrf} if csrf else {}
    return client.post(path, headers=headers, data=data, follow_redirects=False, **kw)


# ---------------------------------------------------------------------------- sign-in

def test_no_cookie_is_refused(anon):
    for path in ("/", "/jobs/current", "/static/app.css", "/static/htmx.min.js", "/nope"):
        r = anon.get(path)
        assert r.status_code == 403, path
        assert "Not signed in" in r.text


def test_wrong_token_sets_no_cookie(anon, sec):
    for q in ("", "?token=", "?token=wrong", f"?token={sec.token[:-1]}", f"?token={sec.session}"):
        r = anon.get(f"/auth{q}", follow_redirects=False)
        assert r.status_code == 403 and "set-cookie" not in r.headers
    assert anon.get("/").status_code == 403


def test_auth_sets_strict_httponly_cookie(anon, sec):
    r = anon.get(f"/auth?token={sec.token}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"pm_session_{PORT}={sec.session};")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
    assert sec.token not in cookie
    assert anon.get("/").status_code == 200


def test_wrong_cookie_value(anon, sec):
    anon.cookies.set(sec.cookie_name, "forged")
    assert anon.get("/").status_code == 403
    anon.cookies.set(sec.cookie_name, sec.token)  # the launch token is not a session
    assert anon.get("/").status_code == 403


# ---------------------------------------------------------------------------- Host

@pytest.mark.parametrize("host", ["evil.example", "evil.example:8765", "127.0.0.1", "127.0.0.1:1",
                                  "localhost", "0.0.0.0:8765", "[::1]:8765", "127.0.0.1.nip.io:8765"])
def test_bad_host_is_refused(client, sec, host):
    assert client.get("/", headers={"host": host}).status_code == 400
    assert client.get(f"/auth?token={sec.token}", headers={"host": host},
                      follow_redirects=False).status_code == 400


def test_localhost_host_is_accepted(client):
    assert client.get("/", headers={"host": f"localhost:{PORT}"}).status_code == 200


# ---------------------------------------------------------------------------- POST, Origin, CSRF

def test_post_with_origin_and_csrf_works(client, sec):
    assert post(client, "/jobs/stop", sec).status_code == 303
    r = client.post("/jobs/stop", headers={"origin": BASE, "x-csrf-token": sec.csrf, "hx-request": "true"})
    assert r.status_code == 200


@pytest.mark.parametrize("origin", [None, "null", "http://evil.example", f"http://localhost:{PORT}",
                                    f"https://127.0.0.1:{PORT}", "http://127.0.0.1:1"])
def test_post_with_bad_origin_is_refused(client, sec, origin):
    r = post(client, "/jobs/stop", sec, origin=origin)
    assert r.status_code == 403 and "origin" in r.text


def test_post_without_csrf_is_refused(client, sec):
    assert post(client, "/jobs/stop", sec, csrf=False).status_code == 403
    r = client.post("/jobs/stop", headers={"origin": BASE, "x-csrf-token": "wrong"})
    assert r.status_code == 403
    r = client.post("/jobs/stop", headers={"origin": BASE}, json={"csrf_token": sec.csrf})
    assert r.status_code == 403  # only form fields or the header count


def test_every_post_route_needs_csrf(app, client, sec):
    posts = [r.path for r in app.routes if "POST" in getattr(r, "methods", ())]
    assert posts
    for path in posts:
        path = path.replace("{migration_id}", "1").replace("{connection_id}", "1")
        assert post(client, path, sec, csrf=False).status_code == 403, path


def test_cross_site_fetch_is_refused(client):
    for site in ("cross-site", "same-site"):
        assert client.get("/", headers={"sec-fetch-site": site}).status_code == 403
    assert client.get("/", headers={"sec-fetch-site": "same-origin"}).status_code == 200
    assert client.get("/", headers={"sec-fetch-site": "none"}).status_code == 200


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "OPTIONS"])
def test_other_methods_refused(client, method):
    r = client.request(method, "/jobs/stop", headers={"origin": BASE, "access-control-request-method": "POST"})
    assert r.status_code == 405
    assert not any(k.lower().startswith("access-control-") for k in r.headers)


# ---------------------------------------------------------------------------- GET is read-only

def test_get_routes_change_nothing(app, client, store, fake):
    """Every GET route, called with and without job activity, leaves the database unchanged."""
    fake.sub("sub_1", "price_old")
    cid = store.add_connection("Practice", livemode=False, keychain_account="1")
    mid = store.create_migration(cid, {"id": "price_new"}, [{"id": "price_old"}], ["active"])
    app.state.jobs.start_preview(mid)
    app.state.jobs.wait(5)

    def dump():
        with store.tx() as db:
            return list(db.iterdump())

    before = dump()
    gets = [r.path for r in app.routes if "GET" in getattr(r, "methods", ())]
    for path in gets:
        path = path.replace("{migration_id}", str(mid)).replace("{connection_id}", str(cid))
        client.get(path)
    assert dump() == before
    assert client.get("/jobs/stop").status_code == 405  # a state-changing route has no GET


# ---------------------------------------------------------------------------- headers and secrets

def test_security_headers_and_no_cors(client, anon):
    for c, path in ((client, "/"), (client, "/static/app.css"), (anon, "/"), (client, "/missing")):
        r = c.get(path, headers={"origin": "http://evil.example"})
        assert r.headers["content-security-policy"].startswith("default-src 'self'")
        assert r.headers["x-frame-options"] == "DENY"
        assert not any(k.lower().startswith("access-control-") for k in r.headers)


def test_pages_load_no_third_party_resources(client):
    html = client.get("/").text
    assert 'src="/static/htmx.min.js"' in html and 'href="/static/app.css"' in html
    assert "http://" not in html and "https://" not in html and "<script>" not in html
    assert client.get("/static/htmx.min.js").status_code == 200


def test_key_never_in_any_response(app, client, store, sec, fake):
    fake.sub("sub_1", "price_old")
    fake.sub("sub_2", "price_old", schedule="sched")
    cid = store.add_connection("Practice", livemode=False, keychain_account="1")
    mid = store.create_migration(cid, {"id": "price_new"}, [{"id": "price_old"}], ["active"])
    jobs = app.state.jobs
    jobs.start_preview(mid)
    jobs.wait(5)
    jobs.start_run(mid)
    jobs.wait(5)
    assert store.get_migration(mid)["state"] == "verified"

    responses = [client.get(p) for p in ("/", "/jobs/current", "/missing", "/static/app.css")]
    responses.append(post(client, "/jobs/stop", sec))
    for r in responses:
        blob = r.text + str(r.headers)
        assert SECRET_KEY not in blob and SECRET_KEY[-12:] not in blob
    with store.tx() as db:
        assert not any(SECRET_KEY in line for line in db.iterdump())


def test_token_and_secrets_differ(sec):
    assert len({sec.token, sec.session, sec.csrf}) == 3
    assert Security(port=PORT).token != sec.token  # new per launch


def test_referrer_policy_lets_browsers_send_origin(client):
    """Found in the sandbox acceptance run: `Referrer-Policy: no-referrer` makes real browsers send
    `Origin: null` on form POSTs, so every POST was refused. same-origin keeps the real Origin for
    this app and still sends no referrer to other sites (e.g. the Stripe Dashboard links)."""
    assert client.get("/").headers["referrer-policy"] == "same-origin"
