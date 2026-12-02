"""Measure top-result accuracy on 100 indexed addresses with deliberate errors."""

import csv
import os
import unittest
from pathlib import Path

from app import create_app
from services import solr_service

ADDRESS_SAMPLE = Path(__file__).with_name("solr_address_sample.csv")
ADDRESS_FIELDS = ("plz", "ort", "stn", "hnr")
INPUT_ERRORS = ("street typo", "city typo", "missing postcode", "postcode typo")
SPECIAL_CHARACTERS = ("&", "+", "#", "%", "?", "/", ":", '"', "\\", "[", "*", "~")


def transpose_characters(value, *, digits=False):
    """Swap the first pair of distinct adjacent letters or digits."""
    for position, (left, right) in enumerate(zip(value, value[1:])):
        eligible = (
            left.isdigit() and right.isdigit()
            if digits
            else left.islower() and right.islower()
        )
        if eligible and left != right:
            return value[:position] + right + left + value[position + 2 :]
    raise ValueError(f"No adjacent characters to transpose in {value!r}")


def with_input_error(address, input_error):
    address = address.copy()
    if input_error == "street typo":
        address["stn"] = transpose_characters(address["stn"].lower())
    elif input_error == "city typo":
        address["ort"] = transpose_characters(address["ort"].lower())
    elif input_error == "missing postcode":
        del address["plz"]
    elif input_error == "postcode typo":
        address["plz"] = transpose_characters(address["plz"], digits=True)
    else:
        raise ValueError(f"Unknown input error: {input_error}")
    return address


class AddressSampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config_path = os.environ.get(
            "OGC_CONFIG_FILE",
            str(Path(solr_service.__file__).resolve().parents[1] / "conf.json"),
        )
        solr_service.load_geocoder_config(config_path)
        cls.client = create_app().test_client()

    def test_address_sample_with_and_without_input_errors(self):
        with ADDRESS_SAMPLE.open(encoding="utf-8", newline="") as sample:
            rows = list(csv.DictReader(sample))
        self.assertEqual(len(rows), 100)
        self.assertEqual(len({row["daid"] for row in rows}), len(rows))

        counts = {
            label: {"tested": 0, "top_1": 0, "top_10": 0, "http_errors": 0}
            for label in ("clean", *INPUT_ERRORS)
        }
        try:
            for index, row in enumerate(rows):
                address = {key: row[key] for key in ADDRESS_FIELDS}
                input_error = INPUT_ERRORS[index % len(INPUT_ERRORS)]
                cases = (
                    ("clean", address),
                    (input_error, with_input_error(address, input_error)),
                )
                for label, query in cases:
                    with self.subTest(case=label, daid=row["daid"], query=query):
                        tally = counts[label]
                        tally["tested"] += 1
                        response = self.client.get("/geocode", query_string=query)
                        if response.status_code != 200:
                            tally["http_errors"] += 1
                        self.assertEqual(response.status_code, 200)
                        returned = [
                            result["daid"] for result in response.json["results"]
                        ]
                        expected = row["daid"]
                        first = returned[0] if returned else None
                        tally["top_1"] += first == expected
                        tally["top_10"] += expected in returned[:10]
                        self.assertEqual(
                            first,
                            expected,
                            f"Expected DAID in top 10: {expected in returned[:10]}",
                        )
        finally:
            print("\nSolr address sample")
            for label, tally in counts.items():
                print(
                    f"{label:16} {tally['tested']:3} tested  "
                    f"{tally['top_1']:3} top 1  {tally['top_10']:3} top 10  "
                    f"{tally['http_errors']:3} HTTP errors"
                )

    def test_special_characters_in_street_names(self):
        with ADDRESS_SAMPLE.open(encoding="utf-8", newline="") as sample:
            rows = list(csv.DictReader(sample))
        self.assertGreaterEqual(len(rows), len(SPECIAL_CHARACTERS))

        top_1 = top_10 = http_errors = 0
        for row, character in zip(rows, SPECIAL_CHARACTERS):
            query = {key: row[key] for key in ADDRESS_FIELDS}
            street = query["stn"]
            position = len(street) // 2
            query["stn"] = street[:position] + character + street[position:]

            with self.subTest(
                character=character, daid=row["daid"], street=query["stn"]
            ):
                response = self.client.get("/geocode", query_string=query)
                http_errors += response.status_code != 200
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["input"]["stn"], query["stn"])
                returned = [result["daid"] for result in response.json["results"]]
                top_1 += bool(returned) and returned[0] == row["daid"]
                top_10 += row["daid"] in returned[:10]
                print(
                    f"  {character!r:4} {row['daid']}: "
                    f"rank {returned.index(row['daid']) + 1 if row['daid'] in returned else 'missing'}"
                )

        print(
            f"Special characters: {len(SPECIAL_CHARACTERS)} tested, "
            f"{top_1} top 1, {top_10} top 10, {http_errors} HTTP errors"
        )
