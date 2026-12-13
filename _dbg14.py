import io, re
txt = io.open("custom_components/medplum/services.yaml", encoding="utf-8").read()
print("has CR:", "\r" in txt)
lines = txt.splitlines()
print("lines:", len(lines))
for i, line in enumerate(lines):
    if "fields:" in line or re.fullmatch(r"\w+:", line):
        print(i, repr(line))
