"""
Statische Regression-Tests für S-11/S-12/S-13 (docker-compose.yml und
.github/workflows/ci.yml). Bewusst textbasiert (wie tests/test_dashboard_xss.py),
 damit keine zusätzliche YAML-Abhängigkeit nötig ist.

S-11: Secrets nicht pauschal an jeden Service; Redis mit requirepass +
      Persistenz; interne Clients konsistent mit Auth-URL.
S-12: Kein direkter Docker-Socket-Mount außer am read-only Socket-Proxy;
      Autoheal (rw-Socket) entfernt.
S-13: CI baut die Tiklive-Bridge (Node 22, npm ci + build, Image-Build).
"""
try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
CI = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def _service_block(name: str) -> str:
    """Liefert den Textblock eines Compose-Service (bis zum nächsten Service)."""
    match = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)", COMPOSE, re.S | re.M)
    if not match:
        raise AssertionError(f"Service {name} nicht in docker-compose.yml gefunden")
    return match.group(1)


class TestComposeS11Secrets(unittest.TestCase):
    def test_kein_pauschales_env_file_ausser_app(self):
        # Nur die App behält env_file (sie braucht den breiten Secret-Satz);
        # ingest/bot/scheduler haben explizite, minimierte Environment-Listen.
        self.assertEqual(COMPOSE.count("env_file:"), 1, COMPOSE.count("env_file:"))
        self.assertIn("env_file:", _service_block("app"))
        for service in ("ingest", "bot", "scheduler"):
            self.assertNotIn("env_file:", _service_block(service), service)

    def test_bot_teilt_session_secret_fuer_stream_links_mit_app(self):
        # telegram_service signiert im Bot, routers/alerts verifiziert in der App.
        self.assertIn("env_file:", _service_block("app"))
        bot = _service_block("bot")
        self.assertIn("- SESSION_SECRET=${SESSION_SECRET:?", bot)
        self.assertIn("STREAM_LINK_TTL_SECONDS", bot)

    def test_redis_requirepass_und_persistenz(self):
        block = _service_block("redis")
        self.assertIn("--requirepass", block)
        self.assertIn("${REDIS_PASSWORD:?", block)
        self.assertIn("--appendonly", block)
        self.assertIn("redis_data:/data", block)

    def test_redis_healthcheck_mit_auth(self):
        block = _service_block("redis")
        self.assertIn("REDISCLI_AUTH", block)

    def test_redis_password_format_wird_fail_fast_geprueft(self):
        block = _service_block("redis")
        self.assertIn('case "$$REDIS_PASSWORD"', block)
        self.assertIn("*[!A-Za-z0-9_-]*", block)
        self.assertIn("exec redis-server --requirepass", block)

    def test_alle_internen_clients_nutzen_redis_url_mit_passwort(self):
        for service in ("app", "ingest", "bot", "scheduler"):
            block = _service_block(service)
            self.assertIn("REDIS_URL=redis://:${REDIS_PASSWORD", block, service)

    def test_kein_mysql_root_password_in_arbeitscontainern(self):
        # Root-Credentials nur in db + db-backup; in der App wird der Wert
        # bewusst leer überschrieben (wird von keinem Python-Code gelesen).
        # Geprüft werden echte Env-Einträge ("- MYSQL_ROOT_PASSWORD..."),
        # keine Erwähnungen in Kommentaren.
        for service in ("ingest", "bot", "scheduler"):
            self.assertNotIn("- MYSQL_ROOT_PASSWORD", _service_block(service), service)
        self.assertIn("- MYSQL_ROOT_PASSWORD=", _service_block("app"))

    def test_tiklive_shared_secret_in_bridge_und_ingest(self):
        self.assertIn("TIKLIVE_SHARED_SECRET=${TIKLIVE_SHARED_SECRET:?", _service_block("tiklive"))
        self.assertIn("TIKLIVE_SHARED_SECRET=${TIKLIVE_SHARED_SECRET:?", _service_block("ingest"))


class TestComposeS12DockerSocket(unittest.TestCase):
    def test_nur_socket_proxy_mountet_docker_socket(self):
        # Genau ein echtes Volume-Mount (Kommentar-Erwähnungen zählen nicht):
        # das read-only Mount im docker-socket-proxy.
        mounts = re.findall(r"^\s*-\s*/var/run/docker\.sock\S*\s*$", COMPOSE, re.M)
        self.assertEqual(len(mounts), 1, f"docker.sock Mounts: {mounts}")
        self.assertIn(":ro", mounts[0])
        self.assertIn("/var/run/docker.sock", _service_block("docker-socket-proxy"))

    def test_socket_proxy_bleibt_read_only(self):
        block = _service_block("docker-socket-proxy")
        self.assertIn("POST=0", block)
        self.assertIn("EXEC=0", block)
        self.assertIn("EVENTS=1", block)
        # docker-gen benoetigt zusaetzlich lesende Network-Discovery.
        self.assertIn("NETWORKS=1", block)
        self.assertIn(":ro", block)

    def test_kein_post_oder_exec_irgendwo_freigeschaltet(self):
        # S-12: Niemals globales POST=1/EXEC=1 (auch nicht "nur fuer ACME").
        self.assertNotIn("POST=1", COMPOSE)
        self.assertNotIn("EXEC=1", COMPOSE)
        self.assertNotIn("ALLOW_RESTARTS=1", COMPOSE)

    def test_autoheal_entfernt(self):
        self.assertNotIn("willfarrell/autoheal", COMPOSE)
        self.assertNotIn("autoheal=true", COMPOSE)

    def test_nginx_und_acme_nutzen_socket_proxy(self):
        for service in ("nginx-proxy", "acme-companion"):
            block = _service_block(service)
            self.assertIn("DOCKER_HOST=tcp://docker-socket-proxy:2375", block, service)
            self.assertNotIn("docker.sock", block, service)

    def test_acme_eigener_layer_mit_noop_reload(self):
        # ACME baut auf eigenem Layer statt direkt auf dem Basis-Image.
        block = _service_block("acme-companion")
        self.assertIn("./docker/acme-companion", block)
        self.assertNotIn("image: nginxproxy/acme-companion", block)
        dockerfile = REPO_ROOT / "docker" / "acme-companion" / "Dockerfile"
        self.assertTrue(dockerfile.is_file(), "docker/acme-companion/Dockerfile fehlt")
        content = dockerfile.read_text(encoding="utf-8")
        self.assertIn("FROM nginxproxy/acme-companion:2.8.0", content)
        self.assertIn("reload_nginx()", content)
        self.assertIn("/app/functions.sh", content)

    def test_kein_manueller_reload_hinweis_mehr(self):
        # Der alte Hinweis "manueller Reload noetig" ist durch den Sidecar
        # ersetzt worden und darf nicht zurueckkehren.
        block = _service_block("acme-companion")
        self.assertNotIn("manuellen Reload", block)
        self.assertNotIn("manueller Reload", block)


class TestComposeS12CertReloader(unittest.TestCase):
    """Sidecar nginx-cert-reloader: eng begrenzter Reload-Pfad ohne Docker-API."""

    def test_sidecar_hardening(self):
        block = _service_block("nginx-cert-reloader")
        # Geteilter PID-Namespace mit nginx-proxy, aber kein Netzwerk.
        self.assertIn("pid: service:nginx-proxy", block)
        self.assertIn("network_mode: none", block)
        self.assertIn("read_only: true", block)
        self.assertIn("no-new-privileges", block)
        # Capabilities: alles droppen, nur KILL zulassen.
        self.assertRegex(block, r"cap_drop:\s*\n\s*- ALL")
        self.assertRegex(block, r"cap_add:\s*\n\s*- KILL")
        self.assertNotIn("SYS_ADMIN", block)
        # Certs read-only, Skript read-only, kein Docker-Socket.
        self.assertIn("certs:/etc/nginx/certs:ro", block)
        self.assertNotIn("docker.sock", block)

    def test_reloader_script_zielt_auf_nginx_master_nicht_pid1(self):
        script = REPO_ROOT / "docker" / "nginx-cert-reloader" / "reload-certs.sh"
        self.assertTrue(script.is_file(), "reload-certs.sh fehlt")
        content = script.read_text(encoding="utf-8")
        # Nginx-Master wird ueber /proc/cmdline gefunden ...
        self.assertIn("nginx: master process", content)
        self.assertIn("/proc/", content)
        self.assertIn("kill -HUP", content)
        # ... und NIEMALS pauschal PID 1 signalisiert (forego-Teardown!).
        # Geprueft werden nur Code-Zeilen, keine erklaerenden Kommentare.
        code_lines = [
            line for line in content.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        for line in code_lines:
            self.assertIsNone(
                re.match(r"\s*kill\s+-HUP\s+1(\s|$)", line),
                f"Gefahr: pauschaler SIGHUP auf PID 1 in Code-Zeile: {line!r}",
            )
        # Hash ueber Cert-Inhalte + Namen, Intervall-Default 15s.
        self.assertIn("sha256sum", content)
        self.assertIn("*.crt", content)
        self.assertIn("CERT_RELOAD_INTERVAL_SECONDS:-15", content)


class TestCiS13TikliveBuild(unittest.TestCase):
    def test_node_version_22(self):
        self.assertIn('node-version: "22"', CI)

    def test_tiklive_npm_build_in_ci(self):
        self.assertIn("working-directory: services/tiklive", CI)
        self.assertIn("npm ci", CI)
        self.assertIn("npm run build", CI)

    def test_tiklive_image_build_in_ci(self):
        self.assertRegex(CI, r"docker build -t toktracker-tiklive:ci \./services/tiklive")

    def test_statische_js_pruefung_erhalten(self):
        self.assertIn("node --check", CI)

    def test_compose_validierung_mit_dummy_secrets(self):
        self.assertIn("REDIS_PASSWORD: ci-dummy", CI)
        self.assertIn("TIKLIVE_SHARED_SECRET: ci-dummy", CI)
        self.assertIn("docker compose config -q", CI)

    def test_ci_baut_acme_layer_und_prueft_reloader_skript(self):
        self.assertIn("docker build -t toktracker-acme-companion:ci ./docker/acme-companion", CI)
        self.assertIn("sh -n docker/nginx-cert-reloader/reload-certs.sh", CI)


if __name__ == "__main__":
    unittest.main()
