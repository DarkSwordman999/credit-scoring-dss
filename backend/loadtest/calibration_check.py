"""Report PD calibration on an anonymised CSV with columns pd and default_90d_12m."""
import argparse
import csv
import json
from pathlib import Path


def summarize(rows):
    if not rows:
        raise ValueError("No matured observations")
    bins = [[] for _ in range(10)]
    for pd, outcome in rows:
        if not 0 <= pd <= 1 or outcome not in (0, 1):
            raise ValueError("Each row requires a probability in [0, 1] and a binary outcome")
        bins[min(int(pd * 10), 9)].append((pd, outcome))
    n = len(rows)
    observed = sum(y for _, y in rows) / n
    predicted = sum(p for p, _ in rows) / n
    output = {"observations": n, "mean_pd": predicted, "default_rate": observed,
              "brier": sum((p - y) ** 2 for p, y in rows) / n,
              "observed_to_expected": observed / predicted if predicted else None, "bins": []}
    for lo, group in enumerate(bins):
        if group:
            size = len(group)
            output["bins"].append({
                "from": lo / 10, "to": (lo + 1) / 10, "count": size,
                "mean_pd": sum(p for p, _ in group) / size,
                "default_rate": sum(y for _, y in group) / size,
            })
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    args = parser.parse_args()
    with args.input.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {"pd", "default_90d_12m"} <= set(reader.fieldnames or ()):
            parser.error("CSV requires pd and default_90d_12m columns")
        rows = [(float(row["pd"]), int(row["default_90d_12m"])) for row in reader]
    print(json.dumps(summarize(rows), indent=2))


if __name__ == "__main__":
    main()
