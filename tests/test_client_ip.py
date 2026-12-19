"""Tests für den gemeinsamen Client-IP-Helper (Audit F-08).

``shared/client_ip.get_client_ip`` liest ``X-Forwarded-For`` von rechts nach
links und überspringt ``TRUSTED_PROXY_HOPS`` vertrauenswürdige Proxy-Einträge
(Default 1). Dadurch ändert das Rotieren der *linken* (client-kontrollierten)
XFF-Werte das Rate-Limit-Bucket nicht mehr.

Deckt ab:
- Unit-Tests des Helpers (Hops, Fallbacks, direkter Zugang, Env-Parsing).
- Ein API-Test, der zeigt, dass rotierende erste XFF-Werte das IP-Rate-Limit
  der Kontoantrags-Endpunkte nicht unterlaufen.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app import app
from shared.client_ip import get_client_ip, trusted_proxy_hops
from shared.config import config


def _request(
    xff: str | None = None,
    x_real_ip: str | None = None,
    client_host: str | None = "192.0.2.1",
) -> SimpleNamespace:
    """Baut ein minimales Request-Double (headers.get + client.host)."""
    headers = {}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    if x_real_ip is not None:
        headers["x-real-ip"] = x_real_ip
    client = SimpleNamespace(host=client_host) if client_host else None
    return SimpleNamespace(headers=headers, client=client)


class TestGetClientIpUnit(unittest.TestCase):
    def test_untrusted_proxy_headers_are_ignored(self):
        # Direkter Zugang: TRUST_PROXY_HEADERS=0 → nur die Peer-Adresse zählt,
        # selbst wenn der Client XFF mitschickt.
        with patch.object(config, "trust_proxy_headers", False):
            req = _request(xff="203.0.113.99", client_host="192.0.2.10")
            self.assertEqual(get_client_ip(req), "192.0.2.10")

    def test_no_proxy_headers_falls_back_to_client(self):
        with patch.object(config, "trust_proxy_headers", True):
            self.assertEqual(get_client_ip(_request(client_host="192.0.2.10")), "192.0.2.10")

    def test_x_real_ip_fallback(self):
        with patch.object(config, "trust_proxy_headers", True):
            req = _request(x_real_ip="203.0.113.7", client_host="192.0.2.10")
            self.assertEqual(get_client_ip(req), "203.0.113.7")

    def test_unknown_without_any_source(self):
        with patch.object(config, "trust_proxy_headers", True):
            self.assertEqual(get_client_ip(_request(client_host=None)), "unknown")
        with patch.object(config, "trust_proxy_headers", False):
            self.assertEqual(get_client_ip(_request(client_host=None)), "unknown")

    def test_single_hop_uses_rightmost_entry(self):
        with patch.object(config, "trust_proxy_headers", True):
            req = _request(xff="198.51.100.10, 203.0.113.20")
            self.assertEqual(get_client_ip(req), "203.0.113.20")

    def test_rotating_first_xff_value_does_not_change_result(self):
        # F-08-Regression: Der Client rotiert den von ihm gesetzten linken
        # Wert; die von Vertrauen Proxy angehängte rechteste IP bleibt gleich.
        with patch.object(config, "trust_proxy_headers", True):
            results = {
                get_client_ip(_request(xff=f"203.0.113.{i}, 198.51.100.77"))
                for i in range(1, 20)
            }
            self.assertEqual(results, {"198.51.100.77"})

    def test_multiple_hops_walk_from_right_to_left(self):
        with patch.object(config, "trust_proxy_headers", True):
            two_entries = _request(xff="198.51.100.10, 203.0.113.20")
            self.assertEqual(get_client_ip(two_entries, hops=2), "198.51.100.10")
            three_entries = _request(xff="10.0.0.1, 198.51.100.10, 203.0.113.20")
            self.assertEqual(get_client_ip(three_entries, hops=2), "198.51.100.10")
            self.assertEqual(get_client_ip(three_entries, hops=3), "10.0.0.1")

    def test_shorter_chain_than_hops_uses_leftmost_entry(self):
        with patch.object(config, "trust_proxy_headers", True):
            req = _request(xff="203.0.113.20")
            self.assertEqual(get_client_ip(req, hops=3), "203.0.113.20")

    def test_empty_entries_are_skipped(self):
        with patch.object(config, "trust_proxy_headers", True):
            req = _request(xff="  , 203.0.113.20 , ")
            self.assertEqual(get_client_ip(req), "203.0.113.20")

    def test_trusted_proxy_hops_env_parsing(self):
        with patch.dict(os.environ, {"TRUSTED_PROXY_HOPS": "3"}):
            self.assertEqual(trusted_proxy_hops(), 3)
        with patch.dict(os.environ, {"TRUSTED_PROXY_HOPS": "unsinn"}):
            self.assertEqual(trusted_proxy_hops(), 1)
        with patch.dict(os.environ, {"TRUSTED_PROXY_HOPS": "0"}):
            self.assertEqual(trusted_proxy_hops(), 1)
        with patch.dict(os.environ, {"TRUSTED_PROXY_HOPS": "9999"}):
            self.assertEqual(trusted_proxy_hops(), 10)
        with patch.dict(os.environ):
            os.environ.pop("TRUSTED_PROXY_HOPS", None)
            self.assertEqual(trusted_proxy_hops(), 1)

    def test_hops_override_parameter_wins_over_env(self):
        with patch.object(config, "trust_proxy_headers", True), patch.dict(
            os.environ, {"TRUSTED_PROXY_HOPS": "1"}
        ):
            req = _request(xff="198.51.100.10, 203.0.113.20")
            self.assertEqual(get_client_ip(req, hops=2), "198.51.100.10")

    def test_hops_override_uses_same_upper_bound_as_config(self):
        entries = ", ".join(f"203.0.113.{i}" for i in range(12))
        with patch.object(config, "trust_proxy_headers", True):
            req = _request(xff=entries)
            self.assertEqual(get_client_ip(req, hops=10), "203.0.113.2")
            self.assertEqual(get_client_ip(req, hops=9999), "203.0.113.2")


class TestAccountRequestRateLimitIpStability(unittest.IsolatedAsyncioTestCase):
    """API-Ebene: rotierende erste XFF-Werte unterlaufen das IP-Limit nicht."""

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=("192.0.2.60", 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_rotating_xff_prefix_does_not_bypass_ip_rate_limit(self):
        # Einmalige echte Client-IP pro Lauf (TEST-NET-2), damit sich die
        # Buckets nicht mit anderen Tests/Läufen überlagern.
        real_ip = f"198.51.100.{uuid.uuid4().int % 200 + 1}"

        def _payload() -> dict:
            return {
                "username": f"ipstable-{uuid.uuid4().hex[:10]}",
                "telegram_username": f"user{uuid.uuid4().hex[:10]}",
                "message": "Rate-Limit-Test",
            }

        with patch.object(config, "trust_proxy_headers", True), patch.dict(
            os.environ, {"TRUSTED_PROXY_HOPS": "1"}
        ):
            for i in range(1, 6):
                res = await self.client.post(
                    "/api/account-requests",
                    json=_payload(),
                    headers={"X-Forwarded-For": f"203.0.113.{i}, {real_ip}"},
                )
                self.assertNotEqual(
                    res.status_code,
                    429,
                    f"Anfrage {i} wurde trotz frischer linker XFF-Werte gedrosselt",
                )
            sixth = await self.client.post(
                "/api/account-requests",
                json=_payload(),
                headers={"X-Forwarded-For": f"203.0.113.250, {real_ip}"},
            )
            self.assertEqual(sixth.status_code, 429)

            # Dieselbe linke Rotation mit ANDERER rechter IP bleibt erlaubt
            # (eigenes Bucket) – der Helper differenziert also weiterhin.
            other_ip = f"198.51.100.{(uuid.uuid4().int % 200) + 1}"
            while other_ip == real_ip:
                other_ip = f"198.51.100.{(uuid.uuid4().int % 200) + 1}"
            other = await self.client.post(
                "/api/account-requests",
                json=_payload(),
                headers={"X-Forwarded-For": f"203.0.113.7, {other_ip}"},
            )
            self.assertNotEqual(other.status_code, 429)


if __name__ == "__main__":
    unittest.main()
