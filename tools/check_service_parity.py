"""Parity check v4 — schema keys <-> services.yaml fields <-> handler reads.

Final form. Resolves DOMAIN/SERVICE_* Names against const.py so the
register calls map correctly. Would have caught the update_resource
'device' bug (yaml+handler had the field, the registered schema rejected
it) at commit time.
"""
import ast, io, re, sys

OK = True

def fail(msg):
    global OK
    OK = False
    print("FAIL:", msg)

# --- resolve constants from const.py (DOMAIN, SERVICE_*)
const_tree = ast.parse(io.open("custom_components/medplum/const.py",
                               encoding="utf-8").read())
CONSTS = {}
for node in const_tree.body:
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                CONSTS[t.id] = node.value.value if isinstance(
                    node.value, ast.Constant) else None

def const_value(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return CONSTS.get(node.id)
    return None

src = io.open("custom_components/medplum/__init__.py", encoding="utf-8").read()
tree = ast.parse(src)

# schema var name -> field keys (from vol.Required/Optional/Any constants)
schemas = {}
for node in ast.walk(tree):
    if (isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "attr", "") == "Schema"):
        var = node.targets[0].id if isinstance(node.targets[0], ast.Name) else None
        if not var or not var.endswith("_schema"):
            continue
        keys = set()
        for arg in node.value.args + node.value.keywords:
            v = arg.value if hasattr(arg, "value") else arg
            if isinstance(v, ast.Dict):
                for k in v.keys:
                    if isinstance(k, ast.Call) and k.args:
                        val = const_value(k.args[0])
                        if val is not None:
                            keys.add(val)
        if keys:
            schemas[var] = keys

# service name -> schema var (or None when registered without schema)
service_schema = {}
for node in ast.walk(tree):
    if (isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "async_register"):
        vals = [const_value(a) for a in node.args]
        vals = [v for v in vals if v]
        if len(vals) >= 2:
            service_schema[vals[1]] = None
            for kw in node.keywords:
                if kw.arg == "schema" and isinstance(kw.value, ast.Name):
                    service_schema[vals[1]] = kw.value.id

# services.yaml fields
yaml_services = {}
cur = None
in_fields = False
for raw_line in io.open("custom_components/medplum/services.yaml",
                        encoding="utf-8").read().splitlines():
    line = raw_line.rstrip("\r")
    if re.fullmatch(r"\w+:", line.strip()) and not line.startswith(" "):
        cur = line.strip()[:-1]
        yaml_services[cur] = set()
        in_fields = False
    elif cur and re.match(r"^  fields:\s*$", line):
        in_fields = True
    elif cur and in_fields and (m := re.match(r"^    (\w+):\s*$", line)):
        yaml_services[cur].add(m.group(1))

# handler reads: STRICT match on call.data[...] / call.data.get(KEY[, default])
svc_tree = ast.parse(io.open("custom_components/medplum/services.py",
                             encoding="utf-8").read())
handler_reads = {}
for node in svc_tree.body:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        continue
    if not node.name.startswith("async_handle"):
        continue
    reads = set()
    for sub in ast.walk(node):
        if (isinstance(sub, ast.Subscript)
                and isinstance(sub.value, ast.Attribute)
                and sub.value.attr == "data"
                and isinstance(getattr(sub.value, "value", None), ast.Name)
                and sub.value.value.id == "call"
                and isinstance(sub.slice, ast.Constant)):
            reads.add(sub.slice.value)
        if (isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "get"):
            recv = sub.func.value
            if (isinstance(recv, ast.Attribute) and recv.attr == "data"
                    and isinstance(getattr(recv, "value", None), ast.Name)
                    and recv.value.id == "call"):
                if sub.args and isinstance(sub.args[0], ast.Constant):
                    reads.add(sub.args[0].value)
    handler_reads[node.name] = reads

HANDLER_OF = {
    "async_handle_log_temperature": "log_temperature",
    "async_handle_log_medication": "log_medication",
    "async_handle_update_resource": "update_resource",
}

for handler, service in HANDLER_OF.items():
    schema_var = service_schema.get(service)
    schema_keys = schemas.get(schema_var, set()) if schema_var else set()
    yaml_keys = yaml_services.get(service, set())
    reads = handler_reads.get(handler, set())

    if schema_var is None:
        # registered without a schema: HA won't reject extra keys, so the
        # requirement is just yaml covers what the handler reads
        if reads - yaml_keys:
            fail(f"{service}: no schema; handler reads {sorted(reads - yaml_keys)} "
                 "absent from services.yaml")
        continue

    if yaml_keys - schema_keys:
        fail(f"{service}: services.yaml fields {sorted(yaml_keys - schema_keys)} "
             "missing from schema (call UI would be rejected)")
    if reads - schema_keys:
        fail(f"{service}: handler reads {sorted(reads - schema_keys)} "
             "missing from schema (KeyError/validation risk)")
    if schema_keys - yaml_keys:
        fail(f"{service}: schema fields {sorted(schema_keys - yaml_keys)} "
             "absent from services.yaml (undocumented)")

if not service_schema:
    fail("no service registrations resolved — checker misconfiguration")
print("service->schema:", service_schema)
if OK:
    print("OK: schema/yaml/handler parity holds for all registered services")
sys.exit(0 if OK else 1)
