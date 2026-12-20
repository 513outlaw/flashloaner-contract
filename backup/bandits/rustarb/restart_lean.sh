#!/usr/bin/env bash
# Restart the learner (Etherscan only) and the dry run with learned routes on. Seeds learned routes from /tmp/lt/r.json.
cd /root/rustarb
for p in $(pgrep -f "python /root/rustarb/learner.py"); do kill "$p"; done
/home/ubuntu/basearb/venv/bin/python - <<'PY'
import json, os
a = json.load(open("/tmp/lt/r.json")) if os.path.exists("/tmp/lt/r.json") else []
b = json.load(open("learned_routes.json")) if os.path.exists("learned_routes.json") else []
m = {r["key"]: r for r in a}
m.update({r["key"]: r for r in b})
json.dump(sorted(m.values(), key=lambda r: -r["best_usd"]), open("learned_routes.json", "w"), indent=1)
print(len(m), "routes seeded")
PY
grep -q "^ROUTES_FILE" arb.env || echo "ROUTES_FILE=learned_routes.json" >> arb.env
grep -q learned_routes .gitignore || printf "learned_routes.json\nlearner_cache.json\nlearner.log\n" >> .gitignore
env -u RPC_URL -u WS_URL BACKFILL=300 STAT_EVERY=600 setsid nohup /home/ubuntu/basearb/venv/bin/python /root/rustarb/learner.py > /root/rustarb/learner.log 2>&1 < /dev/null &
for p in $(pgrep -x arbrun); do kill "$p"; done
sleep 2
setsid nohup ./run_arb.sh > /root/rustarb/run.out 2>&1 < /dev/null &
