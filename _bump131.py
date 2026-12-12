p = "custom_components/medplum/manifest.json"
s = open(p, encoding="utf-8", newline="").read()
assert '"version": "1.3.0"' in s, "unexpected manifest version"
s = s.replace('"version": "1.3.0"', '"version": "1.3.1"', 1)
open(p, "w", encoding="utf-8", newline="").write(s)
import json
json.load(open(p, encoding="utf-8"))
print("manifest bumped to 1.3.1")
