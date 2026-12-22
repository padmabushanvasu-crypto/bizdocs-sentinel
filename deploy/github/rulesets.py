"""Prints the two rulesets for bizdocs-V2's main branch. Usage: python3 rulesets.py <deploy app id>

1. "Protect main (Sentinel cannot push)", id 30061735: unchanged rules; the deploy app is added with
   "for pull requests only". That lets it get past "restrict updates" by merging a pull request. It cannot
   push, force-push or delete, and the account that prepares branches is still shut out completely.
2. "Sentinel release gate" (new): a merge needs GitHub's own "Sentinel verdict" and the "sentinel/approval"
   status, both on the exact commit, tested on the newest main. The deploy app has NO bypass here. Each check is
   tied to its source, so nobody else can post it. The owner is exempt, so his own pull requests work as today.
"""
import json
import sys

ADMIN = {"actor_id": 5, "actor_type": "RepositoryRole"}
MAIN = {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}


def rulesets(app_id: int) -> tuple[dict, dict]:
    protect = {"name": "Protect main (Sentinel cannot push)", "target": "branch", "enforcement": "active", "conditions": MAIN,
               "bypass_actors": [{**ADMIN, "bypass_mode": "always"},
                                 {"actor_id": app_id, "actor_type": "Integration", "bypass_mode": "pull_request"}],
               "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "update"}]}
    gate = {"name": "Sentinel release gate", "target": "branch", "enforcement": "active", "conditions": MAIN,
            "bypass_actors": [{**ADMIN, "bypass_mode": "exempt"}],
            "rules": [{"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": True,
                "required_status_checks": [{"context": "Sentinel verdict", "integration_id": 15368},
                                           {"context": "sentinel/approval", "integration_id": app_id}]}}]}
    return protect, gate


if __name__ == "__main__":
    print(json.dumps(rulesets(int(sys.argv[1])), indent=2))
