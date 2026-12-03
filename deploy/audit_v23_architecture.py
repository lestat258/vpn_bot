"""Read-only static audit; never import application code or print configuration values."""
import ast, collections, hashlib, pathlib, re
from collections import Counter, defaultdict
root=pathlib.Path(".")
files=[p for p in root.rglob("*.py") if ".git" not in p.parts and not p.name.startswith("test_") and "__pycache__" not in p.parts]
names=defaultdict(list); bodies=defaultdict(list); routes=defaultdict(list); callbacks=defaultdict(list); module_defs=defaultdict(list); sizes=[]; sql=defaultdict(list); jobs=[]; imports=defaultdict(set); errors=[]; template_refs=defaultdict(list); long=[]
for p in sorted(files):
    path=p.as_posix()
    s=p.read_text(encoding="utf-8-sig")
    try: tree=ast.parse(s,filename=path)
    except SyntaxError as e:
        errors.append((path,e.lineno)); continue
    fs=[n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))]
    sizes.append((len(s.splitlines()),len(fs),path))
    def scope(node,qual):
        local=defaultdict(list)
        for n in getattr(node,"body",[]):
            if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                local[n.name].append(n.lineno)
                scope(n,qual+"."+n.name)
        for name,lines in local.items():
            if len(lines)>1: names[(path,qual,name)].extend(lines)
    scope(tree,"")
    for n in fs:
        loc=f"{path}:{n.lineno}:{n.name}"
        length=n.end_lineno-n.lineno+1
        if length>=100: long.append((length,loc))
        body=list(n.body)
        if body and isinstance(body[0],ast.Expr) and isinstance(body[0].value,ast.Constant) and isinstance(body[0].value.value,str):body=body[1:]
        if sum(1 for b in body for _ in ast.walk(b))>=45:
            sig=ast.dump(ast.Module(body=body,type_ignores=[]),include_attributes=False)
            bodies[hashlib.sha256(sig.encode()).hexdigest()].append(loc)
        for d in n.decorator_list:
            if not isinstance(d,ast.Call):continue
            f=d.func
            if isinstance(f,ast.Attribute) and f.attr in ("get","post","put","delete","patch","websocket") and d.args and isinstance(d.args[0],ast.Constant) and isinstance(d.args[0].value,str):
                routes[(f.attr,d.args[0].value)].append(loc)
            if isinstance(f,ast.Attribute) and f.attr in ("callback_query","message"):
                # Literal filter only; include full AST digest to avoid collapsing state-specific routes.
                key=ast.dump(d,include_attributes=False)
                callbacks[key].append(loc)
    for n in ast.walk(tree):
        if isinstance(n,ast.Import):
            for a in n.names:imports[path].add(a.name)
        if isinstance(n,ast.ImportFrom) and n.module:imports[path].add(n.module)
        if isinstance(n,ast.Call):
            f=n.func
            if isinstance(f,ast.Attribute) and f.attr in ("create_task","add_job","run_repeating","ensure_future"):
                jobs.append((path,n.lineno,f.attr,ast.unparse(n.args[0]).split("(")[0][:80] if n.args else ""))
            if isinstance(f,ast.Attribute) and f.attr=="execute" and n.args and isinstance(n.args[0],ast.Constant) and isinstance(n.args[0].value,str):
                v=" ".join(n.args[0].value.lower().split())
                if len(v)>100 and v.startswith(("select ","update ","insert ")):
                    sql[hashlib.sha256(v.encode()).hexdigest()].append(f"{path}:{n.lineno}")
        if isinstance(n,ast.Constant) and isinstance(n.value,str) and re.fullmatch(r"[a-zA-Z0-9_/-]+\.html",n.value):
            template_refs[n.value].append(f"{path}:{n.lineno}")
def section(name,rows,limit=40):
    rows=list(rows)
    print(f"\n=== {name} ({len(rows)}) ===")
    for row in rows[:limit]:print(row)
print("FILES",len(files),"PARSED",len(sizes),"FUNCTIONS",sum(x[1] for x in sizes),"LINES",sum(x[0] for x in sizes))
section("PARSE_ERRORS",errors)
section("SAME_SCOPE_DUPLICATES",names.items())
section("EXACT_FUNCTION_BODY_DUPLICATES",sorted((v for v in bodies.values() if len(v)>1),key=len,reverse=True))
section("SAME_HTTP_METHOD_PATH",[(k,v) for k,v in routes.items() if len(v)>1])
section("SAME_CALLBACK_DECORATOR",[(v) for v in callbacks.values() if len(v)>1])
section("LARGEST_MODULES",sorted(sizes,reverse=True),20)
section("LONG_FUNCTIONS",sorted(long,reverse=True),30)
section("IDENTICAL_LONG_SQL",sorted((v for v in sql.values() if len(v)>1),key=len,reverse=True),25)
section("BACKGROUND_TASK_CREATION",jobs,60)
section("NESTED_TEMPLATE_REFERENCES",[(k,v) for k,v in template_refs.items() if k.startswith("templates/")])
section("TOP_LEVEL_TEMPLATES_WITHOUT_LITERAL_REFERENCES",[p.name for p in sorted(pathlib.Path("templates").glob("*.html")) if p.name not in template_refs])
print("\nAUDIT COMPLETE; matches are candidates, not proof of dead code.")
