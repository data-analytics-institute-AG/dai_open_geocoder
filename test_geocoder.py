
import argparse
import csv
import sys

import requests

BASE_URL = "http://10.10.0.4/geocode"
TIMEOUT = 10

INPUT_COLUMNS = ("plz", "ort", "stn", "hnr")


def geocode(session, row):
    """Call the geocoder and return the JSON response."""
    params = {
        key: row[key].strip()
        for key in INPUT_COLUMNS
        if row.get(key) and row[key].strip()
    }

    response = session.get(
        BASE_URL,
        params=params,
        timeout=TIMEOUT
    )
    response.raise_for_status()

    return response.json()


def run_tests(input_file, output_file):
    results = []
    passed = 0
    failed = 0
    errors = 0

    with requests.Session() as session:
        with open(
            input_file,
            "r",
            encoding="utf-8-sig",
            newline=""
        ) as f:

            reader = csv.DictReader(f, delimiter=";")

            for row in reader:
                test_id = row["lfd_nr"].strip()
                expected = row["daid"].strip()

                actual = ""
                status = ""
                error = ""
                strategy = ""
                quality = ""
                candidate_count = 0

                try:
                    data = geocode(session, row)

                    candidates = data.get("results", [])
                    candidate_count = len(candidates)
                    strategy = data.get("strategy", "")

                    if candidates:
                        # Use the highest-ranked (first) result
                        best_match = candidates[0]

                        actual = best_match.get("daid", "")
                        quality = best_match.get(
                            "quality", {}
                        ).get("solr_score", "")

                    if actual == expected:
                        status = "PASS"
                        passed += 1
                    else:
                        status = "FAIL"
                        failed += 1

                except Exception as exc:
                    status = "ERROR"
                    error = str(exc)
                    errors += 1

                print(
                    f"[{status:5}] "
                    f"#{test_id:>3} | "
                    f"{row.get('plz', ''):5} | "
                    f"{row.get('ort', ''):22} | "
                    f"{row.get('stn', ''):30} | "
                    f"{row.get('hnr', ''):8} | "
                    f"Expected: {expected} | "
                    f"Actual: {actual or '-'}"
                )

                results.append({
                    **row,
                    "actual_daid": actual,
                    "status": status,
                    "candidate_count": candidate_count,
                    "strategy": strategy,
                    "solr_score": quality,
                    "error": error
                })

    # Write detailed CSV report
    if results:
        with open(
            output_file,
            "w",
            encoding="utf-8-sig",
            newline=""
        ) as f:
            writer = csv.DictWriter(
                f,
                fieldnames=list(results[0].keys()),
                delimiter=";"
            )
            writer.writeheader()
            writer.writerows(results)

    total = passed + failed + errors

    print("\n" + "=" * 60)
    print("GEOCODER TEST SUMMARY")
    print("=" * 60)
    print(f"Total tests:  {total}")
    print(f"Passed:       {passed}")
    print(f"Failed:       {failed}")
    print(f"Errors:       {errors}")
    print(
        f"Success rate: {passed / total * 100:.1f}%"
        if total else "No tests executed"
    )
    print(f"Results file: {output_file}")
    print("=" * 60)

    return 0 if failed == 0 and errors == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Validate geocoder results against expected DAIDs"
    )

    parser.add_argument(
        "input",
        help="Path to input CSV file"
    )

    parser.add_argument(
        "-o", "--output",
        default="geocoder_results.csv",
        help="Path to output CSV file"
    )

    args = parser.parse_args()

    sys.exit(run_tests(args.input, args.output))
