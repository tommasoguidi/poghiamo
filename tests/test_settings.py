"""Impostazioni: a short index plus one page per topic, admin pages for admins only."""

from conftest import login, make_invite, make_user

ACCOUNT_PAGES = ("/settings/password", "/settings/delete")
ADMIN_PAGES = ("/settings/admin/invites", "/settings/admin/users", "/settings/admin/sources")


def test_index_links_every_page(client, db):
    make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    page = client.get("/settings").text
    for href in ACCOUNT_PAGES + ("/settings?tour=1", "/privacy"):
        assert f'href="{href}"' in page, href
    assert 'action="/logout"' in page
    # No admin group for everyone else.
    for href in ADMIN_PAGES:
        assert href not in page


def test_admin_index_shows_summaries(client, db):
    admin = make_user(db, username="admin", password="testpass123", is_admin=True)
    member = make_user(db, username="bob")
    make_invite(db, creator=admin)
    make_invite(db, creator=admin, used_by=member.id)  # used: not counted as active
    login(client, "admin", "testpass123")
    page = client.get("/settings").text
    for href in ADMIN_PAGES:
        assert f'href="{href}"' in page, href
    assert "1 attivo" in page
    assert "2 registrati" in page
    assert "tutto ok" in page


def test_settings_pages_require_login(client):
    for path in ACCOUNT_PAGES + ADMIN_PAGES:
        resp = client.get(path, follow_redirects=False)
        assert resp.headers["location"] == "/login", path


def test_admin_pages_are_admin_only(client, db):
    make_user(db, username="bob", password="testpass123")
    login(client, "bob", "testpass123")
    for path in ACCOUNT_PAGES:
        assert client.get(path).status_code == 200, path
    for path in ADMIN_PAGES:
        assert client.get(path).status_code == 403, path


def test_subpages_keep_the_settings_tab_active(client, db):
    make_user(db, username="alice", password="testpass123")
    login(client, "alice", "testpass123")
    page = client.get("/settings/password").text
    assert 'aria-label="Indietro"' in page
    # The tab bar marks Impostazioni with the accent colour on every settings page.
    tab = page[page.index('href="/settings" class="flex flex-col'):][:200]
    assert "text-primary" in tab


def test_errors_come_from_codes_only(client, db):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    login(client, "admin", "testpass123")
    assert "Password errata" in client.get("/settings/admin/users?e=password").text
    page = client.get("/settings/admin/users?e=<b>made up</b>").text
    assert "made up" not in page


def test_admin_actions_ask_password_in_the_popup(client, db):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    make_user(db, username="bob")
    login(client, "admin", "testpass123")
    page = client.get("/settings/admin/users").text
    assert 'id="confirm-dialog"' in page
    assert page.count('type="submit" data-confirm-password') == 2  # Link reset and Elimina for bob
    assert 'id="admin-pw"' not in page  # the old shared field is gone


def test_invites_page_lists_and_generates(client, db):
    make_user(db, username="admin", password="testpass123", is_admin=True)
    login(client, "admin", "testpass123")
    assert "Nessun invito" in client.get("/settings/admin/invites").text
    resp = client.post("/admin/tokens/generate", follow_redirects=False)
    assert resp.headers["location"] == "/settings/admin/invites"
    page = client.get("/settings/admin/invites").text
    assert "/signup?invite=" in page and "Revoca" in page
