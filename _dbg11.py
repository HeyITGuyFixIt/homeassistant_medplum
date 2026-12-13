s = open("custom_components/medplum/services.yaml", encoding="utf-8", newline="").read()
i = s.find("log_medication:")
print(repr(s[i:i+1600]))
