import io, re
yaml_services = {}
cur = None
in_fields = False
for raw_line in io.open("custom_components/medplum/services.yaml",
                        encoding="utf-8").read().splitlines():
    line = raw_line.rstrip("\r")
    if re.fullmatch(r"\w+", line.strip()) and not line.startswith(" "):
        cur = line.strip()
        yaml_services[cur] = set()
        in_fields = False
    elif cur and re.match(r"^  fields:\s*$", line):
        in_fields = True
    elif cur and in_fields and (m := re.match(r"^    (\w+):\s*$", line)):
        yaml_services[cur].add(m.group(1))
print({k: sorted(v) for k, v in yaml_services.items()})
