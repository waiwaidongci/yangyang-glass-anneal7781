"""Handoff criterion for 中空玻璃退火曲线归档."""


RULE = {"metric": 'profile_silhouette', "operator": '>=', "threshold": 0.48,
        "success_action": 'release_anneal_families', "fallback_action": 'repeat_cooling_sample'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value >= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
