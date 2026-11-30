import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import main

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "una-contrasena-larga-de-prueba"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(main, "COOKIE_SECURE", False)
    monkeypatch.setattr(main, "login_limiter", main.LoginLimiter(main.MAX_FAILED_LOGINS, main.FAILED_LOGIN_WINDOW))
    monkeypatch.setenv("ATLAS_BOOTSTRAP_EMAIL", ADMIN_EMAIL)
    monkeypatch.setenv("ATLAS_BOOTSTRAP_PASSWORD", ADMIN_PASSWORD)
    with TestClient(main.app) as c:
        yield c


def login(client, email=ADMIN_EMAIL, password=ADMIN_PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def test_login_ok_y_me(client):
    assert login(client).status_code == 200
    assert client.get("/auth/me").json()["email"] == ADMIN_EMAIL


def test_password_incorrecta_y_email_inexistente_dan_la_misma_respuesta(client):
    wrong = login(client, password="incorrecta")
    unknown = login(client, email="nadie@example.com")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_email_inexistente_tambien_verifica_un_hash(client, monkeypatch):
    calls = []
    real = main.ph

    class SpyHasher:
        def verify(self, h, p):
            calls.append(h)
            return real.verify(h, p)

    monkeypatch.setattr(main, "ph", SpyHasher())
    login(client, email="nadie@example.com")
    assert calls == [main.DUMMY_HASH]


def test_bloqueo_tras_intentos_fallidos(client):
    for _ in range(main.MAX_FAILED_LOGINS):
        assert login(client, password="incorrecta").status_code == 401
    # Bloqueado incluso con la contraseña correcta
    assert login(client).status_code == 429


def test_logout_revoca_sesion(client):
    login(client)
    assert client.post("/auth/logout").status_code == 200
    assert client.get("/auth/me").status_code == 401


def test_companies_solo_muestra_las_asignadas(client):
    con = sqlite3.connect(main.DB_PATH)
    con.execute("INSERT INTO users (email,password_hash) VALUES (?,?)", ("otro@example.com", main.ph.hash("otra-contrasena-larga-123")))
    con.executemany("INSERT INTO companies (id,name) VALUES (?,?)", [(1, "Empresa A"), (2, "Empresa B")])
    con.execute("INSERT INTO memberships VALUES (1,1,'admin')")
    con.execute("INSERT INTO memberships VALUES (2,2,'viewer')")
    con.commit()
    con.close()

    login(client)
    assert [c["name"] for c in client.get("/companies").json()] == ["Empresa A"]

    client.cookies.clear()
    login(client, "otro@example.com", "otra-contrasena-larga-123")
    assert [c["name"] for c in client.get("/companies").json()] == ["Empresa B"]


def test_companies_sin_sesion(client):
    client.cookies.clear()
    assert client.get("/companies").status_code == 401


@pytest.mark.parametrize("email,password", [(ADMIN_EMAIL, "corta"), ("", ADMIN_PASSWORD)])
def test_bootstrap_incompleto_falla_al_arrancar(tmp_path, monkeypatch, email, password):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "boot.db"))
    monkeypatch.setenv("ATLAS_BOOTSTRAP_EMAIL", email)
    monkeypatch.setenv("ATLAS_BOOTSTRAP_PASSWORD", password)
    with pytest.raises(RuntimeError):
        main.init_db()


def test_login_borra_sesiones_caducadas(client):
    con = sqlite3.connect(main.DB_PATH)
    con.execute("INSERT INTO sessions VALUES ('caducada', 1, 0)")
    con.commit()
    login(client)
    assert con.execute("SELECT count(*) FROM sessions WHERE token_hash='caducada'").fetchone()[0] == 0
    con.close()


def test_login_actualiza_hash_antiguo(client):
    from argon2 import PasswordHasher

    weak = PasswordHasher(time_cost=1, memory_cost=8192)
    con = sqlite3.connect(main.DB_PATH)
    con.execute("UPDATE users SET password_hash=? WHERE email=?", (weak.hash(ADMIN_PASSWORD), ADMIN_EMAIL))
    con.commit()
    assert login(client).status_code == 200
    new_hash = con.execute("SELECT password_hash FROM users WHERE email=?", (ADMIN_EMAIL,)).fetchone()[0]
    con.close()
    assert not main.ph.check_needs_rehash(new_hash)


@pytest.mark.parametrize("value,expected", [
    ("true", True), ("TRUE", True), ("1", True), ("", True),
    ("false", False), ("0", False), ("no", False), (" Off ", False),
])
def test_cookie_secure_admite_varios_valores(monkeypatch, value, expected):
    import importlib

    monkeypatch.setenv("ATLAS_COOKIE_SECURE", value)
    try:
        assert importlib.reload(main).COOKIE_SECURE is expected
    finally:
        monkeypatch.delenv("ATLAS_COOKIE_SECURE")
        importlib.reload(main)
