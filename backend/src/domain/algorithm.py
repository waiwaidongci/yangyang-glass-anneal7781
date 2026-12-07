"""Archive insulating-glass annealing profiles by Ward linkage."""
import numpy as np
from scipy.cluster.hierarchy import linkage, cut_tree
from sklearn.metrics import silhouette_samples
from sklearn.preprocessing import StandardScaler

from src.domain.numeric import matrix, number


FIELDS = ("early_c_per_min", "middle_c_per_min", "late_c_per_min", "edge_core_gap_c")


def evaluate(rows, params):
    profiles = matrix(rows, FIELDS)
    if len(np.unique(profiles, axis=0)) < params.families:
        raise ValueError("The batch needs at least one distinct profile per requested family.")
    standardized = StandardScaler().fit_transform(profiles)
    tree = linkage(standardized, method="ward")
    groups = cut_tree(tree, n_clusters=params.families).ravel()
    if len(np.unique(groups)) < params.families:
        raise ValueError("The selected Ward cut could not distinguish the requested profiles.")

    silhouettes = silhouette_samples(standardized, groups)
    catalogue = []
    family_ids = np.empty(len(rows), dtype=int)
    radii = np.empty(len(rows))
    flags = np.zeros(len(rows), dtype=bool)
    group_order = sorted(range(params.families), key=lambda group: profiles[groups == group, 0].mean())
    for family_id, group in enumerate(group_order, 1):
        indexes = np.flatnonzero(groups == group)
        data = standardized[indexes]
        distances = np.linalg.norm(data - data.mean(axis=0), axis=1)
        family_ids[indexes] = family_id
        radii[indexes] = distances
        q1, q3 = np.quantile(distances, (0.25, 0.75))
        cutoff = q3 + 1.5 * (q3 - q1)
        flags[indexes] = (distances > cutoff) | (silhouettes[indexes] < 0.1) | (len(indexes) < 4)
        local_representative = indexes[int(distances.argmin())]
        catalogue.append({
            "family": family_id,
            "size": len(indexes),
            "representative_furnace_run": rows[local_representative]["id"],
            "center_physical_units": dict(zip(FIELDS, map(number, profiles[indexes].mean(axis=0)))),
            "fence_standardized_radius": number(cutoff),
        })

    return {
        "metrics": {
            "profile_silhouette": number(silhouettes.mean()),
            "family_count": len(catalogue),
            "resample_count": int(flags.sum()),
        },
        "diagnostics": {
            "cooling_family_catalogue": catalogue,
            "last_merge_heights": list(map(number, tree[-params.families:, 2])),
            "family_order": "ascending average early cooling rate",
            "representative_policy": "observed furnace run nearest the standardized family centroid",
        },
        "records": [
            {"id": row["id"], "anneal_family": int(family), "ward_profile_distance": number(radius),
             "silhouette": number(silhouette), "review": bool(flag)}
            for row, family, radius, silhouette, flag in zip(rows, family_ids, radii, silhouettes, flags)
        ],
    }
