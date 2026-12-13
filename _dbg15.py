import io, re
txt = io.open("custom_components/medplum/services.yaml", encoding="utf-8").read()
lines = txt.splitlines()
# service headers end with ':' -> r"\w+" fails! Pattern must be r"\w+:"
for i in [0, 45, 105]:
    print(repr(lines[i]), "fullmatch \\w+:", bool(re.fullmatch(r"\w+", lines[i].strip())))
