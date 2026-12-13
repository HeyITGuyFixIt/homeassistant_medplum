s = open("custom_components/medplum/services.py", encoding="utf-8", newline="").read()
i = s.find("async_handle_log_temperature")
seg = s[i:i+4000]
import re
# show all call.data subscripts and .get( in the temperature handler only
for m in re.finditer(r"call\.data\[|[\"']celsius[\"']|\.get\(ATTR_|\.get\(\"", seg):
    j = m.start()
    print(repr(seg[j-40:j+90]))
    print("---")
    if j > 3800: break
