"""Geocoder unit and live Solr tests.

From the repository root, with backend requirements installed and Solr running:
    PYTHONPATH=backend python -m unittest discover -s test -v

To use the dependencies in the running Docker Compose web service:
    docker compose exec -T web python -B - -v < test/test_geocoder_solr.py
"""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import create_app
from services import solr_service


class ConfigTests(unittest.TestCase):
    def test_invalid_reload_keeps_previous_config(self):
        previous_config = {"params": ["stn"]}
        with (
            TemporaryDirectory() as directory,
            patch.multiple(
                solr_service,
                CONFIG=previous_config,
                LOADED_CONFIG=True,
                _SELECT="http://example.test/solr/addresses/select",
            ),
        ):
            invalid_config = Path(directory) / "invalid.json"
            invalid_config.write_text(
                json.dumps({"params": ["stn"], "strategies": []}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "strategies"):
                solr_service.load_geocoder_config(invalid_config)

            self.assertIs(solr_service.CONFIG, previous_config)
            self.assertTrue(solr_service.LOADED_CONFIG)
            self.assertEqual(
                solr_service._SELECT, "http://example.test/solr/addresses/select"
            )


class GeocoderSolrTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config_path = os.environ.get(
            "OGC_CONFIG_FILE",
            str(Path(solr_service.__file__).resolve().parents[1] / "conf.json"),
        )
        solr_service.load_geocoder_config(config_path)
        app = create_app()
        app.testing = True
        cls.client = app.test_client()

    def test_health(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"status": "ok"})

    def test_known_address_returns_expected_daid(self):
        response = self.client.post(
            "/geocode",
            json={
                "plz": " 15713 ",
                "ort": " Königs Wusterhausen ",
                "stn": 'KGV "Niederlehmer Werder"',
                "hnr": "11",
                "rows": 1,
            },
        )

        self.assertEqual(response.status_code, 200)
        body = response.json
        self.assertEqual(body["input"]["plz"], " 15713 ")
        self.assertEqual(body["normalized_input"]["plz"], "15713")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["results"][0]["daid"], "DAIDBB0000190087")

    def test_exact_street_wins_when_house_number_is_unmatched(self):
        for street in ("aachener str.", "aachener str"):
            with self.subTest(street=street):
                response = self.client.get(
                    "/geocode",
                    query_string={"ort": "köln", "stn": street, "hnr": "99999"},
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json["strategy"], "exact_ort_strasse_experimental"
                )
                self.assertGreater(response.json["count"], 0)
                self.assertEqual(response.json["results"][0]["stn"], "Aachener Str.")

    def test_explicit_suffixed_street_remains_searchable(self):
        response = self.client.get(
            "/geocode",
            query_string={"ort": "köln", "stn": "aachener str. po", "hnr": "39"},
        )

        self.assertEqual(response.status_code, 200)
        hit = response.json["results"][0]
        self.assertEqual(hit["stn"], "Aachener Str. Po")
        self.assertEqual(str(hit["hnr"]), "39")

    def test_punctuation_in_addresses_does_not_break_solr_queries(self):
        cases = [
            ("39110", "Magdeburg", "Große Diesdorfer Str:", "58/59"),
            ("25980", "Sylt / Westerland", "Industrieweg", "1"),
            ("48143", "Münster", "Windthorststr./Ecke Berliner Platz", "1"),
        ]
        for plz, place, street, house in cases:
            with self.subTest(street=street):
                response = self.client.get(
                    "/geocode",
                    query_string={
                        "plz": plz,
                        "ort": place,
                        "ott": place,
                        "gemarkung": place,
                        "stn": street,
                        "hnr": house,
                    },
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["count"], len(response.json["results"]))
                if plz in {"39110", "25980"}:
                    self.assertGreater(response.json["count"], 0)

    def test_missing_coordinates_return_bad_request(self):
        response = self.client.get("/reverse", query_string={"lat": "52.13"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json, {"error": "Missing coordinates (lat, lon)."})

    def test_reverse_returns_candidates_in_distance_order(self):
        response = self.client.post(
            "/reverse", json={"lat": "52.13", "lon": "11.63", "rows": 2}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json), 2)
        distances = [hit["distance_km"] for hit in response.json]
        self.assertEqual(distances, sorted(distances))
        for distance in distances:
            self.assertGreaterEqual(distance, 0)
            self.assertLessEqual(distance, 1)


if __name__ == "__main__":
    unittest.main()
