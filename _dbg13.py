s = open("custom_components/medplum/services.yaml", "rb").read()
print("first 200 bytes:", s[:200])
print("---")
txt = s.decode("utf-8")
lines = txt.splitlines()
print("line count:", len(lines))
for i, line in enumerate(lines[:6]):
    print(i, repr(line))
