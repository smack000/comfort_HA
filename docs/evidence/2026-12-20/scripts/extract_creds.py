import json, sys
t = sys.stdin.read()
d = json.loads(t[t.index("{"):])
for e in d["data"]["entries"]:
    if e.get("domain") == "kumo_cloud":
        data = e.get("data", {})
        sys.stdout.write(json.dumps({"username": data["username"], "password": data["password"]}))
        break
else:
    sys.exit("no kumo_cloud entry")
