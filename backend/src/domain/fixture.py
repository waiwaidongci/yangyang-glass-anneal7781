"""Deterministic simulated observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    family = i % 3
    centers = ((4.1, 7.7, 11.9, 5.8), (10.4, 11.3, 7.3, 17.0), (19.7, 6.1, 4.1, 27.6))
    early, middle, late, gap = np.array(centers[family]) + rng.normal(0, [0.4, 0.6, 0.45, 1.2])
    if i in (22, 66, 107, 145):
        early += 2.5
        middle += 2.0
        gap += 4.0
    return {"early_c_per_min": early, "middle_c_per_min": middle, "late_c_per_min": late, "edge_core_gap_c": gap}


def sample_rows():
    rng = np.random.default_rng(565)
    rows = []
    for i in range(180):
        observation_data = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value
                  for key, value in observation_data.items()}
        rows.append({"id": f"glass-anne-{i + 1:03d}", **values})
    return rows
