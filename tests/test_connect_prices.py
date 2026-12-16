"""Milestone 4: connect (key checks, Keychain storage), manage a connection, choose prices."""
import keyring
import pytest
import stripe
from fastapi.testclient import TestClient

from pricemigrate import secrets as keychain
from pricemigrate.core.catalog import check_choice, group_by_product, price_entry
from pricemigrate.core.keys import format_problem
from pricemigrate.jobs import Jobs
from pricemigrate.store import Store
from pricemigrate.web.app import create_app
from pricemigrate.web.security import Security

PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"
KEY = "rk_test_51ConnectTestKeyAbcdef0123456789"
LIVE_KEY = "rk_" + "live_51ConnectLiveKeyAbcdef0123456789"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "pm.db")
    yield s
    s.close()


@pytest.fixture
def app(store, memory_keyring, fake):
    # The real Keychain module (backed by the in-memory keyring) and the real io_for.
    return create_app(store, Jobs(store, keychain.io_for), Security(port=PORT))


@pytest.fixture
def client(app):
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/auth?token={app.state.security.token}", follow_redirects=False).status_code == 303
        yield c


def post(client, app, path, **data):
    data["csrf_token"] = app.state.security.csrf
    return client.post(path, headers={"origin": BASE}, data=data, follow_redirects=False)


def connect(client, app, key=KEY, label=""):
    return post(client, app, "/connect", api_key=key, label=label)


def no_key_anywhere(r, *keys):
    blob = r.text + str(r.headers)
    return not any(k in blob or k[-16:] in blob for k in keys)


# ---------------------------------------------------------------------------- key format

@pytest.mark.parametrize("key,words", [
    ("", "Paste a key"),
    ("sk_test_51abcdefghijklmnop", "full secret key"),
    ("sk_live_51abcdefghijklmnop", "full secret key"),
    ("pk_test_51abcdefghijklmnop", "publishable key"),
    ("whsec_abcdefghijklmnop", "webhook signing secret"),
    ("rk_test_short", "doesn't look like"),
    ("rk_test_51abc\"><script>", "doesn't look like"),
    ("hello", "doesn't look like"),
])
def test_format_problems(key, words):
    assert words in format_problem(key)


def test_format_ok():
    assert format_problem(KEY) is None and format_problem(LIVE_KEY) is None


# ---------------------------------------------------------------------------- connect

def test_connect_saves_key_in_keychain_only(app, client, store, memory_keyring):
    r = connect(client, app, "  " + KEY[:20] + "\n" + KEY[20:] + " ")  # pasted with a line break
    assert r.status_code == 303 and r.headers["location"] == "/connections/1?connected=1"
    conn = store.get_connection(1)
    assert conn["keychain_account"] == "1" and conn["livemode"] is False
    assert conn["stripe_account_id"] == "acct_1" and conn["account_name"] == "Acme" and conn["label"] == "Acme"
    assert memory_keyring.items == {("PriceMigrate", "1"): KEY}
    with store.tx() as db:
        assert not any(KEY in line or KEY[-16:] in line for line in db.iterdump())
    page = client.get("/connections/1?connected=1")
    assert "Key checked and saved" in page.text and "Practice" in page.text and no_key_anywhere(page, KEY)
    assert "/connections/1" in client.get("/").text


def test_connect_with_label_and_no_account_permission(app, client, store, fake):
    fake.denied = {"account"}
    assert connect(client, app, label="  My   shop ").status_code == 303
    conn = store.get_connection(1)
    assert conn["label"] == "My shop" and conn["account_name"] is None and conn["stripe_account_id"] is None


def test_connect_default_label(app, client, store, fake):
    fake.denied = {"account"}
    connect(client, app)
    assert store.get_connection(1)["label"] == "Practice account"


@pytest.mark.parametrize("key", ["sk_test_51abcdefghijklmnop0123", "pk_live_51abcdefghijklmnop", "nonsense"])
def test_connect_refuses_wrong_kinds_of_key(app, client, store, fake, memory_keyring, key):
    r = connect(client, app, key)
    assert r.status_code == 400 and no_key_anywhere(r, key) and 'value="' + key not in r.text
    assert store.list_connections() == [] and memory_keyring.items == {} and fake.opts == []


def test_connect_bad_key(app, client, store, fake, memory_keyring):
    fake.bad_key = True
    r = connect(client, app)
    assert r.status_code == 400 and "did not accept this key" in r.text and no_key_anywhere(r, KEY)
    assert store.list_connections() == [] and memory_keyring.items == {}


def test_connect_lists_every_missing_permission(app, client, store, fake, memory_keyring):
    fake.denied = {"prices", "customers"}
    r = connect(client, app)
    assert r.status_code == 400
    assert "Prices: Read" in r.text and "Customers: Read" in r.text and "Products: Read" not in r.text
    assert store.list_connections() == [] and memory_keyring.items == {}


def test_connect_network_error(app, client, store, fake, monkeypatch):
    def down(**kw):
        raise stripe.APIConnectionError("network down")
    monkeypatch.setattr(stripe.Product, "list", staticmethod(down))
    r = connect(client, app)
    assert r.status_code == 400 and "Could not reach Stripe" in r.text and store.list_connections() == []


def test_connect_refuses_other_mode_data(app, client, store, fake):
    for p in fake.prices.values():
        p["livemode"] = True  # a test key that sees live data
    r = connect(client, app)
    assert r.status_code == 400 and "other mode" in r.text and store.list_connections() == []


def test_connect_refuses_duplicate_account(app, client, store):
    connect(client, app)
    r = connect(client, app)
    assert r.status_code == 400 and "already connected" in r.text and len(store.list_connections()) == 1


def test_connect_keychain_failure_saves_nothing(app, client, store, memory_keyring):
    memory_keyring.fail = True
    r = connect(client, app)
    assert r.status_code == 500 and keychain.STORE_NAME in r.text and store.list_connections() == []


def test_connect_page_and_guide(client):
    html = client.get("/connect").text
    for perm in ("Subscriptions", "Prices", "Products", "Customers"):
        assert perm in html
    assert 'type="password"' in html and 'autocomplete="off"' in html
    assert 'rel="noopener noreferrer"' in html


# ---------------------------------------------------------------------------- manage

def test_replace_key(app, client, store, memory_keyring):
    connect(client, app)
    new_key = "rk_test_51ReplacementKey0123456789abcdef"
    r = post(client, app, "/connections/1/key", api_key=new_key)
    assert r.status_code == 303 and memory_keyring.items[("PriceMigrate", "1")] == new_key


def test_replace_key_refuses_other_account_or_mode(app, client, store, fake, memory_keyring, monkeypatch):
    connect(client, app)
    fake.account["id"] = "acct_other"
    r = post(client, app, "/connections/1/key", api_key="rk_test_51OtherAccountKey0123456789ab")
    assert r.status_code == 400 and "different Stripe account" in r.text
    fake.account["id"] = "acct_1"
    for p in fake.prices.values():
        p["livemode"] = True
    monkeypatch.setattr(stripe.Customer, "list", staticmethod(lambda **kw: stripe.ListObject.construct_from(
        {"object": "list", "data": [], "has_more": False}, KEY)))
    r = post(client, app, "/connections/1/key", api_key=LIVE_KEY)
    assert r.status_code == 400 and "This is a Live key, but this account is Practice" in r.text
    assert memory_keyring.items[("PriceMigrate", "1")] == KEY


def test_remove_connection(app, client, store, memory_keyring):
    connect(client, app)
    assert post(client, app, "/connections/1/remove").status_code == 303
    assert store.list_connections() == [] and memory_keyring.items == {}


def test_remove_refused_when_history_refers_to_it(app, client, store, memory_keyring):
    connect(client, app)
    store.create_migration(1, {"id": "price_new"}, [{"id": "price_old"}], ["active"])
    r = post(client, app, "/connections/1/remove")
    assert r.status_code == 409 and "history" in r.text
    assert len(store.list_connections()) == 1 and memory_keyring.items
    assert "Remove this account" not in client.get("/connections/1").text


def test_missing_keychain_entry_is_explained(app, client, store, memory_keyring):
    connect(client, app)
    memory_keyring.items.clear()
    r = client.get("/connections/1/new")
    assert r.status_code == 409 and f"missing from {keychain.STORE_NAME}" in r.text


def test_unknown_connection_is_404(client):
    for path in ("/connections/9", "/connections/9/new", "/connections/9/check"):
        assert client.get(path).status_code == 404


# ---------------------------------------------------------------------------- price list

def test_grouping_and_order(fake):
    entries = [price_entry(fake._expand_product(p)) for p in fake.prices.values() if p["type"] == "recurring"]
    groups = group_by_product(entries)
    assert [g.name for g in groups] == ["Add-on", "Other plan", "Pro plan", "Old plan"]  # archived product last
    pro = next(g for g in groups if g.name == "Pro plan")
    ids = [p["id"] for p in pro.prices]
    assert ids[-1] == "price_old_archived"  # archived last
    assert ids.index("price_eur") < ids.index("price_free")  # eur before usd
    assert ids.index("price_old") < ids.index("price_old_year")  # month before year
    assert next(g for g in groups if g.name == "Old plan").active is False


def test_picker_page(app, client):
    connect(client, app)
    r = client.get("/connections/1/new")
    assert r.status_code == 200 and "Practice mode" in r.text
    current, new = r.text.split("2. What should they move to?")
    assert 'name="current" value="price_old_archived"' in current and "Archived" in current
    assert 'name="current" value="price_gone_product"' in current
    assert 'name="new" value="price_old_archived"' not in new  # archived price
    assert 'name="new" value="price_gone_product"' not in new  # archived product
    assert 'name="new" value="price_new"' in new and "$15.00 / month" in new and "Pro plan" in new
    assert "price_onetime" not in r.text
    assert '<script src="/static/picker.js"' in r.text and client.get("/static/picker.js").status_code == 200
    assert no_key_anywhere(r, KEY)


def test_picker_lists_every_page_of_prices(app, client, fake):
    from conftest import price
    for n in range(230):
        fake.prices[f"price_bulk{n:03}"] = price(f"price_bulk{n:03}", 100 + n)
    connect(client, app)
    html = client.get("/connections/1/new").text
    assert 'value="price_bulk000"' in html and 'value="price_bulk229"' in html


def test_picker_stripe_error_is_plain(app, client, fake):
    connect(client, app)
    fake.denied = {"prices"}
    r = client.get("/connections/1/new")
    assert r.status_code == 502 and "missing a permission" in r.text


# ---------------------------------------------------------------------------- blocking checks

def snaps(fake, *ids):
    return [price_entry(fake._expand_product(fake.prices[i])) for i in ids]


@pytest.mark.parametrize("old,new,words", [
    ("price_eur", "price_new", "Stripe can't change the currency"),
    ("price_old_year", "price_new", "bill every customer immediately"),
    ("price_free", "price_new", "is free"),
    ("price_metered", "price_new", "charged differently"),
    ("price_new", "price_new", "also ticked as a current price"),
    ("price_old", "price_old_archived", "is archived"),
    ("price_old", "price_onetime", "one-time price"),
    ("price_old", "price_gone_product", "product of"),
])
def test_blocked_choices(fake, old, new, words):
    (o,), (n,) = snaps(fake, old), snaps(fake, new)
    chk = check_choice([o], n, live=False)
    assert not chk.ok and any(words in b for b in chk.blockers), chk.blockers


def test_ok_choice_and_tax_warning(fake):
    chk = check_choice(snaps(fake, "price_old", "price_old_archived"), snaps(fake, "price_new")[0], live=False)
    assert chk.ok and chk.warnings == []
    chk = check_choice(snaps(fake, "price_old"), snaps(fake, "price_new_notax")[0], live=False)
    assert chk.ok and len(chk.warnings) == 1 and "tax setting differs" in chk.warnings[0]


def test_other_mode_and_missing_choices(fake):
    (o,), (n,) = snaps(fake, "price_old"), snaps(fake, "price_new")
    assert any("other mode" in b for b in check_choice([o], n, live=True).blockers)
    assert not check_choice([], n, live=False).ok
    assert not check_choice([o], None, live=False).ok


def test_tiered_new_price_warns(fake):
    fake.prices["price_tiered"] = dict(fake.prices["price_new"], id="price_tiered", unit_amount=None)
    chk = check_choice(snaps(fake, "price_old"), snaps(fake, "price_tiered")[0], live=False)
    assert chk.ok and "tiered pricing" in chk.warnings[0]


def test_check_fragment(app, client):
    connect(client, app)
    r = client.get("/connections/1/check")
    assert "Choose the price customers are on now and the price to move them to" in r.text
    r = client.get("/connections/1/check?current=price_old&current=price_old_archived&new=price_new")
    assert "will move to" in r.text and "$15.00 / month" in r.text and "disabled" not in r.text
    r = client.get("/connections/1/check?current=price_old_year&new=price_new")
    assert "bill every customer immediately" in r.text and "disabled" in r.text
    r = client.get("/connections/1/check?current=price_nope&new=price_new")
    assert r.status_code == 502 and "No such price" in r.text


def test_check_ignores_junk_ids(app, client, fake):
    connect(client, app)
    calls = len(fake.opts)
    r = client.get("/connections/1/check", params={"current": "../../v1/account", "new": "price_new"})
    assert "Choose the price customers are on now" in r.text and len(fake.opts) == calls


# ---------------------------------------------------------------------------- create the migration

def test_choose_creates_migration_and_starts_preview(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    fake.sub("sub_2", "price_old_archived")
    fake.sub("sub_3", "price_old", schedule="sched_1")
    connect(client, app)
    r = post(client, app, "/connections/1/migrations", current=["price_old", "price_old_archived"], new="price_new")
    assert r.status_code == 303 and r.headers["location"] == "/migrations/1"
    app.state.jobs.wait(5)
    m = store.get_migration(1)
    assert m["state"] == "previewed" and m["statuses"] == ["active"]
    assert m["new_price"]["id"] == "price_new" and m["new_price"]["product_name"] == "Pro plan"
    assert "search" not in m["new_price"] and "label" not in m["new_price"]
    assert [p["id"] for p in m["current_prices"]] == ["price_old", "price_old_archived"]
    assert m["preview_counts"]["to_update"] == 2 and m["preview_counts"]["needs_review"] == 1
    page = client.get("/migrations/1")
    assert page.status_code == 200 and "<b>2</b><span>customers will move" in page.text
    assert "Nobody is charged today" in page.text and "Preview again" in page.text


def test_blocked_choice_creates_nothing(app, client, store, fake):
    connect(client, app)
    r = post(client, app, "/connections/1/migrations", current=["price_old_year"], new="price_new")
    assert r.status_code == 400 and "bill every customer immediately" in r.text
    assert 'value="price_old_year" checked' in r.text  # the choice is kept
    r = post(client, app, "/connections/1/migrations", current=["price_old"])
    assert r.status_code == 400
    assert store.list_migrations() == [] and fake.calls["modify"] == []


def test_choice_is_rechecked_in_stripe_on_submit(app, client, store, fake):
    """The page said OK, but the new price was archived meanwhile: submit re-reads Stripe."""
    connect(client, app)
    assert "disabled" not in client.get("/connections/1/check?current=price_old&new=price_new").text
    fake.prices["price_new"]["active"] = False
    r = post(client, app, "/connections/1/migrations", current=["price_old"], new="price_new")
    assert r.status_code == 400 and "is archived" in r.text and store.list_migrations() == []


def test_busy_job_leaves_a_draft_with_a_preview_button(app, client, store, fake, monkeypatch):
    from pricemigrate.jobs import JobBusy
    connect(client, app)

    def busy(mid):
        raise JobBusy("busy")
    monkeypatch.setattr(app.state.jobs, "start_preview", busy)
    r = post(client, app, "/connections/1/migrations", current=["price_old"], new="price_new")
    assert r.status_code == 303 and store.get_migration(1)["state"] == "draft"
    assert ">Preview</button>" in client.get("/migrations/1").text


def test_preview_button_and_live_banner(app, client, store, fake, memory_keyring, monkeypatch):
    for p in fake.prices.values():
        p["livemode"] = True
    no_customers = stripe.ListObject.construct_from({"object": "list", "data": [], "has_more": False}, KEY)
    monkeypatch.setattr(stripe.Customer, "list", staticmethod(lambda **kw: no_customers))
    connect(client, app, LIVE_KEY)
    r = post(client, app, "/connections/1/migrations", current=["price_old"], new="price_new")
    assert r.status_code == 303
    app.state.jobs.wait(5)
    page = client.get("/migrations/1")
    assert "banner-live" in page.text and no_key_anywhere(page, LIVE_KEY)
    assert post(client, app, "/migrations/1/preview").status_code == 303
    app.state.jobs.wait(5)
    assert store.get_migration(1)["state"] == "previewed"


def test_job_poll_refreshes_page_when_done(app, client, store, fake):
    connect(client, app)
    post(client, app, "/connections/1/migrations", current=["price_old"], new="price_new")
    app.state.jobs.wait(5)
    r = client.get("/jobs/current", headers={"hx-request": "true"})
    assert r.headers.get("hx-refresh") == "true"
    assert "hx-refresh" not in client.get("/jobs/current").headers


def test_key_never_in_any_page(app, client, store, fake):
    fake.sub("sub_1", "price_old")
    connect(client, app)
    post(client, app, "/connections/1/migrations", current=["price_old"], new="price_new")
    app.state.jobs.wait(5)
    gets = [r.path for r in app.routes if "GET" in getattr(r, "methods", ())]
    for path in gets:
        r = client.get(path.replace("{connection_id}", "1").replace("{migration_id}", "1"))
        assert no_key_anywhere(r, KEY), path
    assert keyring.get_password("PriceMigrate", "1") == KEY


def test_tax_wording_and_archived_products_last(fake):
    from pricemigrate.core.rules import tax_behavior_warning
    o, n = snaps(fake, "price_old", "price_new_notax")
    assert tax_behavior_warning(o, n) == ("The tax setting differs (tax added on top of the price → no tax setting), "
                                          "so what customers pay may change by more than the price difference.")
    assert tax_behavior_warning(dict(o, tax_behavior=None), dict(o, tax_behavior="unspecified")) is None
    fake.products["prod_A2"] = dict(fake.products["prod_X"], id="prod_A2", name="Add-on")  # archived, same name
    fake.prices["price_a2"] = dict(fake.prices["price_addon"], id="price_a2", product="prod_A2")
    entries = [price_entry(fake._expand_product(p)) for p in fake.prices.values() if p["type"] == "recurring"]
    names = [(g.name, g.active) for g in group_by_product(entries)]
    assert names[-2:] == [("Add-on", False), ("Old plan", False)] and names[0] == ("Add-on", True)


def test_blocked_choice_has_no_move_sentence(app, client):
    connect(client, app)
    r = client.get("/connections/1/check?current=price_old_year&new=price_new")
    assert "can't be used together" in r.text and "will move to" not in r.text
    r = client.get("/connections/1/check?current=price_old&current=price_old_archived&new=price_new")
    assert "</strong> (Pro plan) or <strong>" in r.text


def test_sandbox_secret_requires_consent_on_connect_and_replace(app, client, store, memory_keyring, fake):
    secret = "sk_" + "test_SandboxExample0123456789"
    assert connect(client, app, secret).status_code == 400 and not fake.opts
    r = post(client, app, "/connect", api_key=secret, sandbox_consent="yes")
    assert r.status_code == 303 and no_key_anywhere(r, secret)
    assert not store.get_connection(1)["livemode"]
    assert keychain.get_key("1") == secret
    replacement = secret + "xyz"
    assert post(client, app, "/connections/1/key", api_key=replacement).status_code == 400
    assert keychain.get_key("1") == secret
    assert post(client, app, "/connections/1/key", api_key=replacement, sandbox_consent="yes").status_code == 303
    assert keychain.get_key("1") == replacement
    with store.tx() as db:
        assert secret not in "".join(db.iterdump())


def test_consent_never_enables_live_secrets_or_malformed_keys(app, client, store, memory_keyring, fake):
    store.add_connection("Shop", True)
    for key in ("sk_" + "live_FullExample0123456789", "sk_test_short", "sk_test_abc123456789!"):
        for path in ("/connect", "/connections/1/key"):
            r = post(client, app, path, api_key=key, sandbox_consent="yes")
            assert r.status_code == 400 and no_key_anywhere(r, key)
    assert not fake.opts and not memory_keyring.items
