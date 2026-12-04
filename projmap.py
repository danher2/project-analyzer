#!/usr/bin/env python3
"""
projmap.py - map a project so you understand it before you touch it.

Reads a Spring Boot (Java/Kotlin), React (React Router / Next.js) or Go project
and writes ONE offline HTML page with:

  Overview      what the project is, stack, ports, a clickable architecture diagram
  Endpoints     every REST endpoint / UI route / Kafka listener / scheduled job
  Flows         one diagram per endpoint: controller -> service -> repository -> DB / HTTP / Kafka
  Environments  every environment (review, test, prod, ...) side by side: URLs, context
                paths, ports, env vars, deploy URLs from .gitlab-ci.yml (secrets hidden)
  Dependencies  declared libraries and versions

No AI and no network: it reads the source and config files with fixed patterns.
It also writes a ready-made prompt you can give Copilot for a plain-English summary.

Usage:
  python projmap.py                      # current folder
  python projmap.py path/to/project
  python projmap.py . -o map.html --json map.json --open

Standard library only. Python 3.8+.
"""

import argparse
import bisect
import datetime
import json
import os
import re
import sys
import webbrowser

VERSION = "1.5"

IGNORE_DIRS = {
    "node_modules", ".git", ".svn", ".hg", "build", "target", "dist", "out", ".gradle", ".idea",
    ".vscode", "vendor", ".next", ".nuxt", "coverage", "bin", "obj", ".terraform", "__pycache__",
    ".cache", ".mvn", ".yarn", "storybook-static", "cypress", ".angular", "tmp", "logs",
}
TEST_DIR_RE = re.compile(r"(^|/)(src/test|test|tests|__tests__|__mocks__|mocks?|e2e|testdata|fixtures?)(/|$)")
ENV_PARENTS = {"envs", "env", "environments", "environment", "live", "stages", "deployments", "deploy",
               "config", "configs", "overlays", "accounts", "workspaces", "tfvars", "vars", "values"}


def is_test_dir(r):
    """True for unit-test folders; False for env folders like envs/test or config/test."""
    r = r.replace("\\", "/")
    m = TEST_DIR_RE.search(r + "/")
    if not m:
        return False
    parts = r.split("/")
    for i, p in enumerate(parts):
        if TEST_DIR_RE.fullmatch(p) or p in ("test", "tests") or (p == "src" and parts[i + 1:i + 2] == ["test"]):
            if p == "test" and i > 0 and parts[i - 1].lower() in ENV_PARENTS:
                continue
            return True
    return False

# --------------------------------------------------------------------------
# Terminal output
# --------------------------------------------------------------------------

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code, t):
    return f"\033[{code}m{t}\033[0m" if USE_COLOR else t


def say(t=""):
    print("   " + t)


def phase(n, total, title, why):
    print()
    print(_c("1", f">> [{n}/{total}] {title}"))
    print(_c("2", f"   {why}"))


# --------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------

def read(path, limit=2_000_000):
    try:
        if os.path.getsize(path) > limit:
            return ""
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def rel(root, path):
    return os.path.relpath(path, root).replace("\\", "/")


def walk(root, exts=None, skip_tests=True):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".")
                       or d in (".gitlab",)]
        r = rel(root, dirpath)
        if skip_tests and r != "." and is_test_dir(r):
            continue
        for f in filenames:
            if exts is None or f.endswith(exts):
                yield os.path.join(dirpath, f)


class Lines:
    """Fast offset -> line number."""

    def __init__(self, text):
        self.starts = [0] + [m.end() for m in re.finditer(r"\n", text)]

    def at(self, idx):
        return bisect.bisect_right(self.starts, idx)


# --------------------------------------------------------------------------
# Source preprocessing: strip comments, mask string contents, match braces
# --------------------------------------------------------------------------

def _string_end(text, i, lang):
    """i points at a quote; return index just after the string literal."""
    n = len(text)
    q = text[i]
    if lang in ("java", "kt") and text.startswith('"""', i):
        e = text.find('"""', i + 3)
        return n if e == -1 else e + 3
    if q == "`":
        if lang == "go":
            e = text.find("`", i + 1)
            return n if e == -1 else e + 1
        # JS template literal: allow ${ ... } with nested braces/strings
        j = i + 1
        while j < n:
            c = text[j]
            if c == "\\":
                j += 2
                continue
            if c == "`":
                return j + 1
            if c == "$" and j + 1 < n and text[j + 1] == "{":
                depth = 0
                k = j + 1
                while k < n:
                    if text[k] == "{":
                        depth += 1
                    elif text[k] == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    elif text[k] in "'\"`":
                        k = _string_end(text, k, lang) - 1
                    k += 1
                j = k + 1
                continue
            j += 1
        return n
    j = i + 1
    while j < n and text[j] != q and text[j] != "\n":
        if text[j] == "\\":
            j += 1
        j += 1
    return j + 1


def strip_comments(text, lang):
    """Blank out // and /* */ comments (keeps offsets and newlines). Strings stay."""
    out = list(text)
    i, n = 0, len(text)
    quotes = "\"'`" if lang in ("js", "go") else "\"'"
    while i < n:
        c = text[i]
        if c in quotes:
            # in JS, an apostrophe inside JSX text is common; strings never span lines anyway
            i = _string_end(text, i, lang)
            continue
        if c == "/" and i + 1 < n:
            if text[i + 1] == "/":
                j = text.find("\n", i)
                j = n if j == -1 else j
                for k in range(i, j):
                    out[k] = " "
                i = j
                continue
            if text[i + 1] == "*":
                j = text.find("*/", i + 2)
                j = n if j == -1 else j + 2
                for k in range(i, j):
                    if out[k] != "\n":
                        out[k] = " "
                i = j
                continue
        i += 1
    return "".join(out)


def mask_strings(text, lang):
    """Replace the inside of string literals with '_' so braces/parens in strings don't count."""
    out = list(text)
    i, n = 0, len(text)
    quotes = "\"'`" if lang in ("js", "go") else "\"'"
    while i < n:
        c = text[i]
        if c in quotes:
            e = _string_end(text, i, lang)
            if c == "`" and lang == "js":
                # keep ${ } expressions visible, mask literal parts
                j = i + 1
                depth = 0
                while j < e - 1:
                    ch = text[j]
                    if depth == 0 and ch == "$" and j + 1 < e and text[j + 1] == "{":
                        depth = 1
                        j += 2
                        continue
                    if depth:
                        if ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1
                    elif ch != "\n":
                        out[j] = "_"
                    j += 1
            else:
                for k in range(i + 1, max(i + 1, e - 1)):
                    if out[k] != "\n":
                        out[k] = "_"
            i = e
            continue
        i += 1
    return "".join(out)


def match_close(masked, i, open_c="{", close_c="}"):
    """masked[i] == open_c; return index of its matching close (or len)."""
    depth = 0
    n = len(masked)
    while i < n:
        c = masked[i]
        if c == open_c:
            depth += 1
        elif c == close_c:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def blank_nested(masked, start, end):
    """Text of masked[start:end] with everything inside nested {...} blanked (top level kept)."""
    out = list(masked[start:end])
    depth = 0
    for k, c in enumerate(out):
        if c == "{":
            depth += 1
            if depth > 1:
                out[k] = " "
        elif c == "}":
            if depth > 1:
                out[k] = " "
            depth -= 1
        elif depth > 1 and c != "\n":
            out[k] = " "
    return "".join(out)


def literal(src, s, e):
    """Return the unquoted string literal starting at src[s] (quote char), or None."""
    if s >= len(src) or src[s] not in "\"'`":
        return None
    q = src[s]
    e2 = src.find(q, s + 1)
    return src[s + 1:e2] if e2 != -1 else None


def join_path(*parts):
    p = "/".join(x.strip("/") for x in parts if x and x.strip("/"))
    return "/" + p if p else "/"


# --------------------------------------------------------------------------
# Graph model shared by all analyzers
# --------------------------------------------------------------------------

class Model:
    def __init__(self):
        self.nodes = {}
        self.edges = {}
        self.entries = []

    def node(self, nid, label, kind, file=None, line=None, group=None, detail=None, module=None,
             snippet=None, symbol=None, extra=None, hint=None):
        n = self.nodes.get(nid)
        if not n:
            n = self.nodes[nid] = {"id": nid, "label": label, "kind": kind, "file": file,
                                   "line": line, "group": group or label, "detail": detail or "",
                                   "module": module, "snippet": snippet or "", "symbol": symbol or "",
                                   "extra": extra or [], "hint": hint or ""}
        else:
            for k, v in (("file", file), ("line", line), ("detail", detail), ("snippet", snippet),
                         ("symbol", symbol)):
                if v and not n.get(k):
                    n[k] = v
        return nid

    def edge(self, a, b, label=""):
        if a == b or a not in self.nodes or b not in self.nodes:
            return
        key = (a, b)
        if key not in self.edges or (label and not self.edges[key]):
            self.edges[key] = label

    def entry(self, **kw):
        self.entries.append(kw)

    # ---- derived views ----
    def flows(self, max_nodes=90, max_depth=12):
        out_edges = {}
        for (a, b), lbl in self.edges.items():
            out_edges.setdefault(a, []).append((b, lbl))
        for e in self.entries:
            eid = "entry:%d" % id(e)
            e["id"] = eid
            start = e.get("handler")
            nodes, edges = [], []
            if start and start in self.nodes:
                seen = {start: 0}
                queue = [start]
                while queue and len(seen) < max_nodes:
                    cur = queue.pop(0)
                    if cur != start and ":tf:stack:" in cur:
                        continue  # a module's internals are its own flow (drill down by clicking it)
                    for nxt, lbl in out_edges.get(cur, []):
                        edges.append([cur, nxt, lbl])
                        if nxt not in seen and seen[cur] < max_depth:
                            seen[nxt] = seen[cur] + 1
                            queue.append(nxt)
                nodes = list(seen)
                edges = [x for x in edges if x[0] in seen and x[1] in seen]
            e["flow"] = {"nodes": nodes, "edges": edges, "helpers": self.helpers(start, nodes, edges)}

    IMPORTANT = {"db", "http", "queue", "repository", "client", "page", "entity"}

    def helpers(self, start, nodes, edges):
        """Small helper functions in a flow: same class/package as their caller and they lead to
        nothing important (no service in another class, database, HTTP, queue). Hidden by default."""
        if not nodes or ":tf:" in (start or ""):
            return []
        kids, parents = {}, {}
        for a, b, _ in edges:
            kids.setdefault(a, []).append(b)
            parents.setdefault(b, []).append(a)
        memo = {}

        def important(n, stack=()):
            if n in memo:
                return memo[n]
            if n in stack:
                return False
            node = self.nodes[n]
            imp = node["kind"] in self.IMPORTANT or any(
                important(k, stack + (n,)) or self.nodes[k]["group"] != node["group"] and self.nodes[k]["kind"] in ("service", "controller", "component")
                for k in kids.get(n, []))
            memo[n] = imp
            return imp
        out = []
        for n in nodes:
            if n == start or n not in parents:
                continue
            node = self.nodes[n]
            if node["kind"] in self.IMPORTANT or ":mod:" in n:
                continue
            if important(n):
                continue
            same_group = all(self.nodes[p]["group"] == node["group"] for p in parents[n])
            if same_group or self.is_utility(node) or len(set(parents[n])) >= 3:
                out.append(n)
        return out

    UTIL_WORDS = {"util", "utils", "utility", "utilities", "helper", "helpers", "common", "shared", "log", "logs",
                  "logger", "logging", "errors", "error", "constants", "consts", "format", "formatter", "formatters",
                  "validation", "validator", "validators", "lib", "misc", "tools", "strings", "conv", "convert"}

    def is_utility(self, node):
        """Utility code (util/helpers/common/logging/... package, module or class): folded like helpers."""
        name = (node.get("group") or "") + " " + node["label"].split("(")[0].rsplit(".", 1)[0]
        words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", re.sub(r"\d", " ", name))
        return any(w.lower() in self.UTIL_WORDS for w in words)

    def overview(self):
        """Aggregate method-level nodes into groups (classes, modules, external systems)."""
        groups = {}
        node_group = {}
        for nid, n in self.nodes.items():
            g = (n.get("module") or "") + "::" + (n.get("group") or n["label"])
            node_group[nid] = g
            if g not in groups:
                groups[g] = {"id": g, "label": n.get("group") or n["label"], "kind": n["kind"],
                             "file": n.get("file"), "module": n.get("module"), "members": []}
            groups[g]["members"].append(nid)
            # the most "upstream" kind wins for display
        edges = {}
        for (a, b), lbl in self.edges.items():
            ga, gb = node_group[a], node_group[b]
            if ga != gb:
                edges[(ga, gb)] = edges.get((ga, gb), 0) + 1
        return {"nodes": list(groups.values()),
                "edges": [[a, b, n] for (a, b), n in edges.items()]}


# --------------------------------------------------------------------------
# Config parsing: YAML (subset), .properties, .env, JSON, TOML (subset)
# --------------------------------------------------------------------------

def _yaml_strip_comment(line):
    out, q = [], None
    for i, c in enumerate(line):
        if q:
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(c)
    return "".join(out).rstrip()


def _scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    if v.startswith("&") and " " in v:          # anchor followed by value
        v = v.split(" ", 1)[1].strip()
    return v


def parse_yaml(text):
    """Flatten YAML into a list of {dotted.key: value} dicts, one per document.
    Handles nested maps, lists, block scalars, comments and multi-documents;
    flow collections are kept as strings. Good enough for config files."""
    docs, cur = [], {}
    stack = [(-1, "", "root")]
    counters = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if re.match(r"^---(\s|$)", raw):
            if cur:
                docs.append(cur)
            cur, stack, counters = {}, [(-1, "", "root")], {}
            continue
        if raw.strip() in ("...",) or raw.lstrip().startswith("%"):
            continue
        line = _yaml_strip_comment(raw.replace("\t", "  "))
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        content = line.strip()
        is_dash = content == "-" or content.startswith("- ")
        while len(stack) > 1:
            ti, tp, tk = stack[-1]
            if indent < ti or (indent == ti and not (is_dash and tk == "key")):
                stack.pop()
            else:
                break
        prefix = stack[-1][1]
        while content == "-" or content.startswith("- "):
            idx = counters.get(prefix, 0)
            counters[prefix] = idx + 1
            prefix = f"{prefix}[{idx}]"
            stack.append((indent, prefix, "item"))
            content = content[1:].lstrip()
            indent += 2
        if not content:
            continue
        m = re.match(r'^("[^"]*"|\'[^\']*\'|<<|[^\s"\'\[\]{},#](?:[^:]|:(?!\s|$))*?)\s*:(?:\s+(.*)|$)', content)
        if m:
            key = m.group(1).strip().strip("\"'")
            val = (m.group(2) or "").strip()
            full = f"{prefix}.{key}" if prefix else key
            if re.match(r"^[|>][+-]?\d*$", val):
                block = []
                while i < len(lines) and (not lines[i].strip() or
                                          len(lines[i]) - len(lines[i].lstrip(" ")) > indent):
                    block.append(lines[i].strip())
                    i += 1
                cur[full] = ("\n" if val.startswith("|") else " ").join(block).strip()
                continue
            if val == "" or re.match(r"^&[\w-]+$", val):
                stack.append((indent, full, "key"))
                continue
            cur[full] = _scalar(val)
        else:
            cur[prefix or "_"] = _scalar(content)
    if cur:
        docs.append(cur)
    return docs


def parse_properties(text):
    out, key, buf = {}, None, ""
    for line in text.splitlines():
        s = line.strip()
        if key is not None:
            buf += s
            if buf.endswith("\\"):
                buf = buf[:-1]
                continue
            out[key] = buf
            key = None
            continue
        if not s or s[0] in "#!":
            continue
        m = re.match(r"^([^=:\s]+)\s*[=:]\s*(.*)$", s)
        if m:
            if m.group(2).endswith("\\"):
                key, buf = m.group(1), m.group(2)[:-1]
            else:
                out[m.group(1)] = m.group(2)
    return out


def parse_env(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][\w.-]*)\s*=\s*(.*)$", line)
        if not m:
            continue
        v = m.group(2).strip()
        if v[:1] in "\"'" and v[-1:] == v[:1] and len(v) > 1:
            v = v[1:-1]
        else:
            v = re.sub(r"\s+#.*$", "", v)
        out[m.group(1)] = v
    return out


def flatten_json(obj, prefix="", out=None):
    out = {} if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            flatten_json(v, f"{prefix}.{k}" if prefix else str(k), out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            flatten_json(v, f"{prefix}[{i}]", out)
    else:
        out[prefix] = "" if obj is None else str(obj)
    return out


def parse_toml(text):
    out, section = {}, ""
    for line in text.splitlines():
        s = re.sub(r"\s+#.*$", "", line.strip())
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^\[\[?([^\]]+)\]\]?$", s)
        if m:
            section = m.group(1).strip()
            continue
        m = re.match(r"^([\w.\"-]+)\s*=\s*(.*)$", s)
        if m:
            k = m.group(1).strip('"')
            out[f"{section}.{k}" if section else k] = _scalar(m.group(2))
    return out


ENV_ALIASES = {
    "local": "local", "dev": "dev", "develop": "dev", "development": "dev", "review": "review",
    "rev": "review", "test": "test", "tst": "test", "qa": "qa", "sit": "sit", "uat": "uat",
    "int": "int", "integration": "int", "stage": "stage", "staging": "stage", "stg": "stage",
    "preprod": "preprod", "pre-prod": "preprod", "perf": "perf", "sandbox": "sandbox",
    "prod": "prod", "production": "prod", "prd": "prod", "live": "prod", "default": "default",
}
ENV_ORDER = ["default", "local", "dev", "review", "int", "test", "qa", "sit", "uat", "stage",
             "preprod", "perf", "sandbox", "prod"]
CONFIG_DIRS = {"config", "configs", "conf", "env", "envs", "environments", "environment", "settings",
               "deploy", "deployment", "deployments", "k8s", "kubernetes", "helm", "charts",
               "manifests", "overlays", "resources", "openshift", "infra"}
SECRET_RE = re.compile(r"(pass(word|wd)?|pwd|secret|token|api[-_.]?key|apikey|private[-_.]?key|"
                       r"credential|client[-_.]?secret|access[-_.]?key|signing|auth[-_.]?key|jwt[-_.]?key)", re.I)


def env_of_name(name):
    return ENV_ALIASES.get(name.strip().lower().split("/")[0].split(",")[0].strip())


def detect_env(relpath):
    """(env, family) for a config file path. env None = not an env-specific file."""
    parts = relpath.split("/")
    fname = parts[-1]
    low = fname.lower()
    if low == ".env":
        return "default", "/".join(parts[:-1] + [".env"])
    m = re.match(r"^\.env\.(.+)$", low)
    if m:
        env = ENV_ALIASES.get(m.group(1), m.group(1))
        return env, "/".join(parts[:-1] + [".env"])
    stem, _, ext = fname.rpartition(".")
    stem = stem or fname
    tokens = re.split(r"[-_.]", stem)
    env = None
    for t in tokens[1:]:
        if t.lower() in ENV_ALIASES:
            env = ENV_ALIASES[t.lower()]
            break
    if env:
        base = re.sub(r"[-_.](" + "|".join(map(re.escape, ENV_ALIASES)) + r")(?=$|[-_.])", "",
                      stem, count=1, flags=re.I)
        fam_ext = "yml" if ext in ("yml", "yaml", "properties") else ext
        return env, "/".join(parts[:-1] + [f"{base}.{fam_ext}"])
    # folder-based: config/prod/app.yaml, overlays/review/...
    for i in range(len(parts) - 2, max(-1, len(parts) - 4), -1):
        d = parts[i].lower()
        if d in ENV_ALIASES and (d != "test" or (i > 0 and parts[i - 1].lower() in ENV_PARENTS)):
            fam = "/".join(parts[:i] + ["*"] + parts[i + 1:])
            return ENV_ALIASES[d], fam
    fam_ext = "yml" if ext in ("yml", "yaml", "properties") else ext
    return "default", "/".join(parts[:-1] + [f"{stem}.{fam_ext}"])


def is_config_file(relpath):
    parts = relpath.lower().split("/")
    f = parts[-1]
    if f in ("package.json", "package-lock.json", "tsconfig.json", "jsconfig.json", "composer.json",
             "angular.json", "renovate.json", ".eslintrc.json", ".prettierrc.json", "nx.json",
             "lerna.json", "turbo.json", "manifest.json", "openapi.json", "swagger.json",
             "launch.json", "settings.json", "extensions.json", "app.json", "pnpm-lock.yaml",
             ".gitlab-ci.yml", ".pre-commit-config.yaml", "mkdocs.yml", ".golangci.yml",
             ".golangci.yaml", "codecov.yml", ".travis.yml", "dependabot.yml"):
        return False
    if re.match(r"^(application|bootstrap)([-_.][\w.-]+)?\.(ya?ml|properties)$", f):
        return True
    if re.match(r"^\.env(\..+)?$", f) or f.endswith(".env"):
        return not f.endswith(".example") and not f.endswith(".sample") and "example" not in f
    if re.match(r"^(values|config|settings|appsettings)([-_.][\w-]+)?\.(ya?ml|json|toml)$", f):
        return True
    if re.match(r"^docker-compose.*\.ya?ml$", f):
        return True
    if any(p in CONFIG_DIRS for p in parts[:-1]) and re.search(r"\.(ya?ml|json|toml|properties|conf|env)$", f):
        return "i18n" not in parts and "locales" not in parts and "public" not in parts
    return False


def load_config(path, relpath):
    text = read(path, 300_000)
    low = relpath.lower()
    try:
        if low.endswith((".yml", ".yaml")):
            return parse_yaml(text)
        if low.endswith(".properties"):
            return [parse_properties(text)]
        if low.endswith(".json"):
            return [flatten_json(json.loads(text))]
        if low.endswith(".toml"):
            return [parse_toml(text)]
        if "/.env" in "/" + low or low.endswith(".env") or low.endswith(".conf"):
            return [parse_env(text)]
    except (ValueError, RecursionError):
        return []
    return []


def mask_value(key, value):
    v = str(value)
    if re.search(r"://[^/\s:@]+:[^@\s/]+@", v):
        v = re.sub(r"(://[^/\s:@]+:)[^@\s/]+@", r"\1*****@", v)
    if SECRET_RE.search(key) and v:
        m = re.fullmatch(r"\$\{([^:}]+)(:.*)?\}", v.strip())
        if m:
            return "${%s:*****}" % m.group(1) if m.group(2) and len(m.group(2)) > 1 else v
        if re.fullmatch(r"\$[A-Z_][A-Z0-9_]*", v.strip()):
            return v
        return "***** (hidden)"
    return v


def classify_value(key, value):
    """Tag interesting config values: url, host, path, port, topic."""
    v = str(value).strip()
    k = key.lower()
    if re.match(r"^[a-z][\w+.-]*://", v) or v.startswith("jdbc:"):
        return "url"
    if re.search(r"(context[-_.]?path|base[-_.]?path|basepath|contextpath)$", k):
        return "path"
    if re.search(r"(^|[._-])port$", k) and re.fullmatch(r"\d{2,5}", v):
        return "port"
    if re.search(r"(host|hostname|domain|server|servers|endpoint|uri|url|address|bootstrap|broker)",
                 k) and re.fullmatch(r"[\w-]+(\.[\w-]+)+(:\d+)?(,\s*[\w-]+(\.[\w-]+)+(:\d+)?)*", v):
        return "host"
    if re.search(r"(topic|queue|exchange|channel|subject)", k) and v and " " not in v:
        return "topic"
    if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}/\d{1,2}", v) or (v.startswith("[") and re.search(r"\d+\.\d+\.\d+\.\d+/\d+", v)):
        return "cidr"
    if re.search(r"(^|[._-])region$", k) and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", v):
        return "region"
    if re.search(r"(instance_class|instance_type|desired_count|min_size|max_size|replicas|multi_az|node_count|sku|tier|size)$", k) and v:
        return "sizing"
    if re.search(r"(^|[._-])(domain|fqdn|hostname|dns_name)$", k) and "." in v:
        return "host"
    return ""


def snippet_of(src, start, end, max_lines=18, max_chars=1400):
    """Original source lines [start, end) for the code preview, trimmed."""
    ls = src.rfind("\n", 0, start) + 1
    text = src[ls:end]
    lines = text.splitlines()
    cut = len(lines) > max_lines
    lines = lines[:max_lines]
    # dedent
    ind = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
    out = "\n".join(l[ind:] for l in lines)
    if len(out) > max_chars:
        out, cut = out[:max_chars], True
    return out + ("\n..." if cut else "")


def resolve_placeholders(text, cfg):
    def rep(m):
        key, default = m.group(1), m.group(2)
        if key in cfg:
            return str(cfg[key])
        return default if default is not None else m.group(0)
    return re.sub(r"\$\{([^}:]+)(?::([^}]*))?\}", rep, text or "")


def short_key(text):
    m = re.fullmatch(r"\$\{([^}:]+)(?::[^}]*)?\}", (text or "").strip())
    return m.group(1).split(".")[-1] if m else None


# ==========================================================================
# Spring Boot (Java / Kotlin)
# ==========================================================================

ANN_RE = re.compile(r"@(\w+)(\s*\((?:[^()]|\([^()]*\))*\))?")
CLASS_RE = re.compile(r"\b(class|interface|record|enum|object)\s+([A-Z]\w*)")
JFIELD_RE = re.compile(
    r"((?:@\w+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*)*)"
    r"(?:(?:private|protected|public|static|final|transient|volatile)\s+)*"
    r"([A-Z][\w.]*(?:\s*<[^;(){}=]*>)?)\s+(\w+)\s*(?:=[^;{}]*)?;")
KFIELD_RE = re.compile(r"(?:(?:private|protected|internal|public|override|lateinit)\s+)*(?:val|var)\s+(\w+)\s*:\s*([A-Z][\w.]*)")
JMETHOD_RE = re.compile(
    r"((?:@\w+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*)*)"
    r"(?:(?:public|protected|private|static|final|abstract|synchronized|default|native)\s+)*"
    r"(?:<[^<>]*(?:<[^<>]*>[^<>]*)*>\s+)?"
    r"([\w.$]+(?:\s*<[^;{}()]*?>)?(?:\[\])*)\s+(\w+)\s*\(")
KMETHOD_RE = re.compile(
    r"((?:@\w+(?:\s*\((?:[^()]|\([^()]*\))*\))?\s*)*)"
    r"(?:(?:override|public|private|protected|internal|open|suspend|inline|operator)\s+)*"
    r"fun\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)\s*\(")
MAPPINGS = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "DeleteMapping": "DELETE",
            "PatchMapping": "PATCH", "RequestMapping": None}
EXTERNAL_TYPES = {
    "RestTemplate": "http", "WebClient": "http", "RestClient": "http", "KafkaTemplate": "kafka",
    "StreamBridge": "kafka", "JdbcTemplate": "sql", "NamedParameterJdbcTemplate": "sql",
    "RabbitTemplate": "rabbit", "JmsTemplate": "jms", "MongoTemplate": "mongo",
    "RedisTemplate": "redis", "StringRedisTemplate": "redis", "S3Client": "s3", "AmazonS3": "s3",
    "SqsTemplate": "sqs", "SnsTemplate": "sns", "JavaMailSender": "mail",
}
NOT_CALLS = {"if", "for", "while", "switch", "catch", "return", "new", "throw", "synchronized",
             "super", "this", "assert", "try", "else", "when"}


def parse_anns(text):
    out = {}
    for m in ANN_RE.finditer(text):
        args = (m.group(2) or "").strip()
        if args.startswith("("):
            args = args[1:-1]
        out.setdefault(m.group(1), args)
    return out


def ann_strings(args, *attrs):
    """Strings of the given attributes (or the positional value) of an annotation."""
    if not args:
        return []
    for a in attrs:
        m = re.search(r"\b%s\s*=\s*(\{[^}]*\}|\[[^\]]*\]|\"[^\"]*\"|[\w.]+)" % a, args)
        if m:
            vals = re.findall(r'"([^"]*)"', m.group(1))
            return vals or [m.group(1)]
    m = re.match(r'^\s*(\{[^}]*\}|\[[^\]]*\]|"[^"]*")', args)
    if m:
        return re.findall(r'"([^"]*)"', m.group(1))
    return []


def split_args(text):
    """Arguments of a call, given the text right after '(' (stops at the closing paren)."""
    out, depth, cur, q = [], 0, "", None
    for c in text:
        if q:
            cur += c
            if c == q:
                q = None
            continue
        if c in "\"'`":
            q = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
            continue
        cur += c
    if cur.strip():
        out.append(cur.strip())
    return out


def first_arg(src_args):
    """First argument text of a call, given the text right after '('."""
    depth = 0
    for i, c in enumerate(src_args):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return src_args[:i].strip()
            depth -= 1
        elif c == "," and depth == 0:
            return src_args[:i].strip()
    return src_args.strip()


class SpringAnalyzer:
    def __init__(self, root, project_root, module, model, cfg):
        self.root = root
        self.proot = project_root
        self.module = module
        self.m = model
        self.cfg = cfg
        self.classes = {}
        self.wrappers = []
        self.node_meth = {}
        self.db_label = "Database"
        url = cfg.get("spring.datasource.url", "")
        mdb = re.match(r"jdbc:(\w+)", url)
        if mdb:
            self.db_label = {"postgresql": "PostgreSQL", "mysql": "MySQL", "oracle": "Oracle",
                             "sqlserver": "SQL Server", "h2": "H2", "mariadb": "MariaDB",
                             "db2": "DB2"}.get(mdb.group(1), mdb.group(1))
        elif cfg.get("spring.data.mongodb.uri") or cfg.get("spring.data.mongodb.host"):
            self.db_label = "MongoDB"

    # ---------------- parsing ----------------
    def run(self):
        for path in walk(self.root, (".java", ".kt")):
            self.parse_file(path)
        for c in self.classes.values():
            for name, meths in c["methods"].items():
                for meth in meths:
                    if meth["body"]:
                        self.calls(c, meth)
        self.resolve_wrappers()
        self.entries()

    def parse_file(self, path):
        src = read(path)
        if not src:
            return
        lang = "kt" if path.endswith(".kt") else "java"
        s = strip_comments(src, lang)
        m = mask_strings(s, lang)
        L = Lines(src)
        relp = rel(self.proot, path)
        for cm in CLASS_RE.finditer(m):
            if cm.start() > 0 and m[cm.start() - 1] == "@":
                continue
            brace = self._body_open(m, cm.end())
            if brace < 0:
                continue
            end = match_close(m, brace)
            pre_start = max(0, cm.start() - 3000)
            pre = m[pre_start:cm.start()]
            cut = max(pre.rfind(";"), pre.rfind("}"), pre.rfind("{"))
            anns = parse_anns(s[pre_start + cut + 1:cm.start()])
            header = s[cm.end():brace]
            name = cm.group(2)
            c = {"name": name, "kw": cm.group(1), "file": relp, "line": L.at(cm.start()),
                 "anns": anns, "src": src, "s": s, "m": m, "lang": lang, "L": L,
                 "start": brace, "end": end, "fields": {}, "values": {}, "methods": {},
                 "supers": [], "entity": None}
            ctor = ""
            if lang == "kt" and header.lstrip().startswith("("):
                hs = header.index("(")
                hm = mask_strings(header, lang)
                he = match_close(hm, hs, "(", ")")
                ctor, header = header[hs + 1:he], header[he + 1:]
            kw = re.search(r"\b(extends|implements)\b|:", header)
            if kw:
                c["supers"] = re.findall(r"\b([A-Z]\w*)", header[kw.start():])
            mrepo = re.search(r"(\w*Repository)\s*<\s*(\w+)", header)
            if mrepo:
                c["entity"] = mrepo.group(2)
            c["kind"] = self._kind(c)
            if c["kind"] == "client" and "FeignClient" in anns:
                fa = anns.get("FeignClient", "")
                c["feign"] = {"name": (ann_strings(fa, "name", "value") or [name])[0],
                              "url": (ann_strings(fa, "url") or [""])[0]}
            top = blank_nested(m, brace, end + 1)
            self._fields(c, top, brace, ctor)
            self._methods(c, top, brace)
            # inner classes are parsed by their own CLASS_RE match; last definition wins
            if name not in self.classes or c["kind"] != "class":
                self.classes[name] = c

    @staticmethod
    def _body_open(m, pos):
        depth = 0
        for i in range(pos, min(len(m), pos + 2000)):
            ch = m[i]
            if ch in "(<":
                depth += 1
            elif ch in ")>":
                depth -= 1
            elif ch == "{" and depth <= 0:
                return i
            elif ch == ";" and depth <= 0:
                return -1
            elif ch == "\n" and depth <= 0 and m[i:i + 3] == "\n\n":
                return -1
        return -1

    def _kind(self, c):
        a, n = c["anns"], c["name"]
        if "RestController" in a or "Controller" in a:
            return "controller"
        if "FeignClient" in a:
            return "client"
        if "Repository" in a or any(x.endswith("Repository") for x in c["supers"]):
            return "repository"
        if "Service" in a:
            return "service"
        if "Entity" in a or "Document" in a or "Table" in a:
            return "entity"
        if "Configuration" in a:
            return "config"
        for suf, k in (("Controller", "controller"), ("Resource", "controller"), ("ServiceImpl", "service"),
                       ("Service", "service"), ("Repository", "repository"), ("Dao", "repository"),
                       ("Client", "client"), ("Listener", "component"), ("Publisher", "component"),
                       ("Producer", "component"), ("Consumer", "component")):
            if n.endswith(suf):
                return k
        if "Component" in a:
            return "component"
        return "class"

    def _fields(self, c, top, off, ctor):
        s = c["s"]
        if c["lang"] == "java":
            for fm in JFIELD_RE.finditer(top):
                typ = re.sub(r"\s*<.*", "", fm.group(2)).split(".")[-1]
                c["fields"][fm.group(3)] = typ
                ann = s[off + fm.start(1):off + fm.end(1)]
                mv = re.search(r'@Value\s*\(\s*"\$\{([^}:"]+)', ann)
                if mv:
                    c["values"][fm.group(3)] = mv.group(1)
        else:
            for text in (top, ctor):
                for fm in KFIELD_RE.finditer(text):
                    c["fields"][fm.group(1)] = fm.group(2).split(".")[-1]
            for mv in re.finditer(r'@Value\s*\(\s*"\\?\$\{([^}:"]+)[^)]*\)\s*(?:\w+\s+)*(?:val|var)\s+(\w+)', ctor + s[off:c["end"]]):
                c["values"][mv.group(2)] = mv.group(1)

    def _methods(self, c, top, off):
        s, m, L = c["s"], c["m"], c["L"]
        rx = JMETHOD_RE if c["lang"] == "java" else KMETHOD_RE
        for mm in rx.finditer(top):
            name = mm.group(3) if c["lang"] == "java" else mm.group(2)
            if name in NOT_CALLS:
                continue
            p_open = off + mm.end() - 1
            p_close = match_close(m, p_open, "(", ")")
            params = s[p_open + 1:p_close]
            j = p_close + 1
            body = None
            if c["lang"] == "java":
                tm = re.match(r"\s*(?:throws\s+[\w.,\s]+)?\s*([{;])", m[j:j + 300])
                if tm and tm.group(1) == "{":
                    bs = j + tm.start(1)
                    body = (bs, match_close(m, bs))
            else:
                tm = re.match(r"[^{=\n]*?([{=])", m[j:j + 300])
                if tm and tm.group(1) == "{":
                    bs = j + tm.start(1)
                    body = (bs, match_close(m, bs))
                elif tm:
                    bs = j + tm.start(1)
                    nl = m.find("\n", bs)
                    body = (bs, nl if nl != -1 else len(m))
            anns = parse_anns(s[off + mm.start(1):off + mm.end(1)])
            meth = {"name": name, "anns": anns, "params": params, "line": L.at(off + mm.start(2)),
                    "start": off + mm.start(2), "body": body,
                    "ret": mm.group(2) if c["lang"] == "java" else ""}
            c["methods"].setdefault(name, []).append(meth)

    # ---------------- graph ----------------
    def impl_of(self, cname):
        c = self.classes.get(cname)
        if not c:
            return None
        if c["kw"] != "interface" or c["kind"] in ("repository", "client"):
            return c
        impls = [x for x in self.classes.values() if cname in x["supers"] and x["kw"] != "interface"]
        impls.sort(key=lambda x: (not x["name"].endswith("Impl"), "mock" in x["name"].lower()))
        return impls[0] if impls else c

    def mnode(self, c, mname):
        nid = f"{self.module}:java:{c['name']}.{mname}"
        meths = c["methods"].get(mname) or []
        meth = next((x for x in meths if x["body"]), meths[0] if meths else None)
        line = meth["line"] if meth else c["line"]
        snip = ""
        if meth:
            end = meth["body"][1] + 1 if meth["body"] else meth["start"] + 200
            snip = snippet_of(c["src"], meth["start"], end)
        kind = c["kind"] if c["kind"] != "class" else "component"
        self.m.node(nid, f"{c['name']}.{mname}()", kind, c["file"], line, c["name"],
                    module=self.module, snippet=snip, symbol=f"{c['name']}.{mname}()",
                    detail=f"{c['kw']} {c['name']} ({kind})"
                           + (f", implements {', '.join(c['supers'][:3])}" if c["supers"] and c["kind"] not in ("repository",) else ""))
        return nid

    def calls(self, c, meth):
        src_id = self.mnode(c, meth["name"])
        self.node_meth[src_id] = (c, meth)
        bs, be = meth["body"]
        bm, bsrc = c["m"][bs:be], c["s"][bs:be]
        for cm in re.finditer(r"(?<![\w.])(?:this\.)?(\w+)\s*\.\s*(\w+)\s*\(", bm):
            var, called = cm.group(1), cm.group(2)
            args = bsrc[cm.end():cm.end() + 400]
            if var in c["fields"]:
                typ = c["fields"][var]
                if typ in EXTERNAL_TYPES:
                    self.external(c, src_id, EXTERNAL_TYPES[typ], typ, called, args, bsrc, cm.start(), meth)
                    continue
                target = self.impl_of(typ)
                if target:
                    self.link(src_id, target, called)
            elif re.match(r"[A-Z]", var) and var in self.classes and self.classes[var]["kind"] not in ("entity",):
                self.link(src_id, self.classes[var], called)
        own = set(c["methods"])
        for cm in re.finditer(r"(?:(?<![\w.])|this\.|this::)(\w+)\s*(?:\(|(?=[,)]))", bm):
            name = cm.group(1)
            if name in own and name != meth["name"] and name not in NOT_CALLS:
                pre = bm[max(0, cm.start() - 6):cm.start()]
                if cm.group(0).endswith("(") or "::" in pre or "this::" in cm.group(0):
                    tgt = self.mnode(c, name)
                    self.m.edge(src_id, tgt)

    def link(self, src_id, target, called):
        if target["kind"] == "client" and "feign" in target:
            self.feign_node(src_id, target, called)
            return
        tid = self.mnode(target, called)
        self.m.edge(src_id, tid)
        if target["kind"] == "repository":
            ent = self.classes.get(target.get("entity") or "")
            table = None
            if ent:
                t = ann_strings(ent["anns"].get("Table", ""), "name", "value")
                table = t[0] if t else ent["name"]
            table = table or (target.get("entity") or target["name"].replace("Repository", ""))
            dbid = f"{self.module}:db:{table}"
            self.m.node(dbid, f"{table} (table)", "db", group=self.db_label, module=self.module,
                        detail=f"{self.db_label} table/collection used through {target['name']}"
                               + (f"; entity {ent['name']} in {ent['file']}" if ent else ""),
                        file=ent["file"] if ent else None, line=ent["line"] if ent else None)
            op = "read" if re.match(r"(find|get|read|count|exists|query|search|stream|load)", called) else "write"
            self.m.edge(tid, dbid, op)

    def feign_node(self, src_id, target, called):
        f = target["feign"]
        meths = target["methods"].get(called) or []
        verb, path, line = "", "", target["line"]
        if meths:
            meth = meths[0]
            line = meth["line"]
            for an, v in MAPPINGS.items():
                if an in meth["anns"]:
                    args = meth["anns"][an]
                    verb = v or ((re.findall(r"RequestMethod\.(\w+)", args) or ["ANY"])[0])
                    path = (ann_strings(args, "value", "path") or [""])[0]
        url = resolve_placeholders(f["url"], self.cfg)
        nid = f"{self.module}:http:feign:{target['name']}.{called}"
        self.m.node(nid, f"{f['name']}: {verb} {path}".strip(), "http", target["file"], line,
                    f"{f['name']} API", module=self.module, symbol=f"{target['name']}.{called}()",
                    snippet=snippet_of(target["src"], meths[0]["start"], meths[0]["start"] + 300) if meths else "",
                    detail=f"Feign client {target['name']} -> {url or f['url'] or '(url from discovery)'}"
                           + (f"  [config: {f['url']}]" if f["url"].startswith("${") else ""))
        self.m.edge(src_id, nid, verb)

    def external(self, c, src_id, kind, typ, called, args, bsrc, pos, meth=None):
        arg = first_arg(args)
        pnames = self.param_names(c, meth) if meth else []
        def val(a):
            a = a.strip()
            if a[:1] in "\"'" and a[-1:] == a[:1]:
                return a.strip("\"'"), None
            if a in c["values"]:
                key = c["values"][a]
                return resolve_placeholders("${%s}" % key, self.cfg), key
            if "+" in a or a in pnames:
                return self.java_url(c, a), None
            return a, None
        if kind == "kafka" and called in ("send", "sendDefault", "executeInTransaction"):
            topic, key = val(arg)
            label = key.split(".")[-1] if key else topic
            nid = f"{self.module}:kafka:{key or topic}"
            self.m.node(nid, f"Kafka: {label}", "queue", group="Kafka", module=self.module,
                        detail=f"topic {topic}" + (f" (config key {key}; value differs per environment)" if key else ""))
            self.m.edge(src_id, nid, "publish")
        elif kind == "http":
            if called in ("get", "post", "put", "delete", "patch"):
                verb = called.upper()
                mu = re.search(r"\.uri\(\s*([^,)]+)", bsrc[pos:pos + 400])
                url, key = val(mu.group(1)) if mu else ("(see code)", None)
            else:
                verb = ("GET" if called.startswith("get") else "POST" if called.startswith("post")
                        else "PATCH" if called.startswith("patch") else called.upper())
                if called == "exchange":
                    mv = re.search(r"HttpMethod\.(\w+)", args)
                    verb = mv.group(1) if mv else "HTTP"
                url, key = val(arg)
            nid = f"{self.module}:http:{verb}:{url}"
            used = [p for p in pnames if "{%s}" % p in (url or "")]
            if used:
                self.wrappers.append({"src": src_id, "cls": c["name"], "name": meth["name"], "idx": pnames.index(used[0]),
                                      "param": used[0], "verb": verb, "url": url, "generic": nid})
            host = re.match(r"https?://[^/]+", url or "")
            self.m.node(nid, f"HTTP {verb} {url}", "http", group=host.group(0) if host else "External HTTP",
                        module=self.module, detail=f"{typ}.{called}" + (f"; URL from config key {key}" if key else ""))
            self.m.edge(src_id, nid, verb)
        elif kind == "sql":
            mt = re.search(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([\w.\"]+)", arg, re.I)
            table = mt.group(1).strip('"') if mt else "sql"
            nid = f"{self.module}:db:{table}"
            self.m.node(nid, f"{table} (table)", "db", group=self.db_label, module=self.module,
                        detail=f"SQL via {typ}")
            op = (re.match(r"\W*(\w+)", arg.strip("\"'")) or [None, "sql"])[1].upper()
            self.m.edge(src_id, nid, op)
        else:
            target, key = val(arg)
            nid = f"{self.module}:ext:{typ}:{target[:60]}"
            self.m.node(nid, f"{typ}: {target[:50]}", "queue" if kind in ("rabbit", "jms", "sqs", "sns") else "http",
                        group=typ, module=self.module, detail=f"{typ}.{called}(...)")
            self.m.edge(src_id, nid, called)

    @staticmethod
    def param_names(c, meth):
        out = []
        for p in split_args(meth["params"] + ")"):
            p = re.sub(r"@\w+(\([^)]*\))?", "", p).strip()
            if c["lang"] == "kt":
                m = re.match(r"(?:va[lr]\s+)?(\w+)\s*:", p)
            else:
                m = re.search(r"(\w+)\s*$", p)
            if m:
                out.append(m.group(1))
        return out

    def java_url(self, c, expr):
        """baseUrl + "/x/" + id  ->  http://host/x/{id} (fields with @Value resolve from config)."""
        out = ""
        for part in split_args(expr.replace("+", ",") + ")"):
            part = part.strip()
            if part[:1] == '"':
                out += part.strip('"')
            elif part in c["values"]:
                out += resolve_placeholders("${%s}" % c["values"][part], self.cfg)
            elif part:
                out += "{%s}" % re.sub(r"\(.*", "", part).split(".")[-1]
        return out

    def resolve_wrappers(self):
        """get("/api/x/" + sku) where get() builds the URL from its parameter -> concrete call."""
        for w in self.wrappers:
            callers = {a for (a, b) in list(self.m.edges) if b == w["src"]}
            done = False
            for cid in callers:
                cm_ = self.node_meth.get(cid)
                if not cm_:
                    continue
                c, meth = cm_
                bs, be = meth["body"]
                bm, bsrc = c["m"][bs:be], c["s"][bs:be]
                for cm in re.finditer(r"(?<![\w])(?:[\w.]+\.)?%s\s*\(" % re.escape(w["name"]), bm):
                    args = split_args(bsrc[cm.end():cm.end() + 500])
                    if len(args) <= w["idx"] or '"' not in args[w["idx"]]:
                        continue
                    url = w["url"].replace("{%s}" % w["param"], self.java_url(c, args[w["idx"]]))
                    nid = f"{self.module}:http:{w['verb']}:{url}"
                    host = re.match(r"https?://[^/]+", url)
                    line = c["L"].at(bs + cm.start())
                    self.m.node(nid, f"HTTP {w['verb']} {url}", "http", c["file"], line,
                                group=host.group(0) if host else "External HTTP", module=self.module,
                                detail=f"called from {c['file']}:{line}, sent through {w['cls']}.{w['name']}()", hint=f"via {w['name']}()")
                    self.m.edge(cid, nid, w["verb"])
                    done = True
            if done:
                self.m.edges.pop((w["src"], w["generic"]), None)

    # ---------------- entry points ----------------
    def entries(self):
        for c in self.classes.values():
            prefixes = [""]
            if c["kind"] == "controller" and "RequestMapping" in c["anns"]:
                prefixes = ann_strings(c["anns"]["RequestMapping"], "value", "path") or [""]
            for meths in c["methods"].values():
                for meth in meths:
                    self._entry_for(c, meth, prefixes)

    def _entry_for(self, c, meth, prefixes):
        a = meth["anns"]
        info = {}
        if c["kind"] == "controller":
            for an, verb in MAPPINGS.items():
                if an not in a:
                    continue
                args = a[an]
                paths = ann_strings(args, "value", "path") or [""]
                verbs = [verb] if verb else (re.findall(r"RequestMethod\.(\w+)", args) or ["ANY"])
                p = meth["params"]
                body = re.search(r"@RequestBody\s+(?:@\w+(?:\([^)]*\))?\s+)*(?:final\s+)?([\w.<>]+)", p)
                if not body and c["lang"] == "kt":
                    body = re.search(r"@RequestBody\s+(?:@\w+\s+)*\w+\s*:\s*([\w.<>]+)", p)
                pv = re.findall(r"@PathVariable(?:\([^)]*\))?\s+(?:final\s+)?[\w<>]+\s+(\w+)", p)
                qp = re.findall(r"@RequestParam(?:\([^)]*\))?\s+(?:final\s+)?[\w<>]+\s+(\w+)", p)
                if body:
                    info["Request body"] = body.group(1)
                if pv:
                    info["Path variables"] = ", ".join(pv)
                if qp:
                    info["Query params"] = ", ".join(qp)
                if meth["ret"]:
                    info["Returns"] = meth["ret"]
                hid = self.mnode(c, meth["name"])
                for pre in prefixes:
                    for path in paths:
                        for v in verbs:
                            self.m.entry(type="REST", method=v.upper(), path=join_path(pre, path),
                                         handler=hid, file=c["file"], line=meth["line"],
                                         module=self.module, info=dict(info),
                                         symbol=f"{c['name']}.{meth['name']}()")
                return
        listeners = {"KafkaListener": ("KAFKA", ("topics", "topicPattern", "value")),
                     "RabbitListener": ("RABBIT", ("queues", "value")),
                     "JmsListener": ("JMS", ("destination",)),
                     "SqsListener": ("SQS", ("value", "queueNames"))}
        for an, (typ, attrs) in listeners.items():
            if an in a:
                raw = ann_strings(a[an], *attrs) or ["?"]
                for t in raw:
                    shown = resolve_placeholders(t, self.cfg)
                    self.m.entry(type=typ, method="CONSUME", path=shown, handler=self.mnode(c, meth["name"]),
                                 file=c["file"], line=meth["line"], module=self.module,
                                 info={"Config key": t} if t.startswith("${") else {},
                                 symbol=f"{c['name']}.{meth['name']}()")
        if "Scheduled" in a:
            args = a["Scheduled"]
            mc = re.search(r'(cron|fixedRate|fixedDelay|fixedRateString|fixedDelayString)\s*=\s*("[^"]*"|[\w.]+)', args)
            what = f"{mc.group(1)} {mc.group(2).strip(chr(34))}" if mc else "schedule"
            self.m.entry(type="SCHEDULED", method="JOB", path=resolve_placeholders(what, self.cfg),
                         handler=self.mnode(c, meth["name"]), file=c["file"], line=meth["line"],
                         module=self.module, info={}, symbol=f"{c['name']}.{meth['name']}()")


# ==========================================================================
# Go (gin, echo, chi, gorilla/mux, fiber, net/http)
# ==========================================================================

GO_FUNC_RE = re.compile(r"^func\s*(?:\(\s*(\w+)?\s*\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\s*\(", re.M)
GO_ROUTER_CTORS = re.compile(r"(\w+)\s*:?=\s*(?:gin\.(?:Default|New)|chi\.NewRouter|chi\.NewMux|mux\.NewRouter|"
                             r"echo\.New|fiber\.New|http\.NewServeMux|httprouter\.New)\s*\(")
GO_ROUTER_TYPES = re.compile(r"\*?(?:gin\.(?:Engine|RouterGroup|IRouter\w*)|chi\.(?:Router|Mux)|mux\.Router|"
                             r"echo\.(?:Echo|Group)|fiber\.(?:App|Router)|http\.ServeMux|\w*Router\w*|\w*Group)\b")
GO_VERBS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "Any", "Get", "Post", "Put",
            "Delete", "Patch", "Head", "Options", "HandleFunc", "Handle", "All"}
GO_GENERIC = {"Error", "String", "Close", "Get", "Set", "Run", "Start", "Stop", "New", "Do", "Write",
              "Read", "Init", "Name", "Len", "Add", "Delete", "Update", "Create", "List", "Find", "Next"}
GO_BUILTINS = {"len", "cap", "make", "new", "append", "copy", "delete", "panic", "recover", "print",
               "println", "close", "min", "max", "func", "if", "for", "switch", "return", "go", "defer",
               "string", "int", "int64", "float64", "byte", "rune", "error", "bool", "uint", "any"}


class GoAnalyzer:
    def __init__(self, root, project_root, module, model):
        self.root = root
        self.proot = project_root
        self.module = module
        self.m = model
        self.files = []
        self.funcs = {}          # (pkg, recvType or "", name) -> info
        self.by_name = {}        # name -> [keys]
        self.structs = {}        # type -> {field: (pkgAlias, Type)}
        self.ifaces = set()
        self.pkgs = set()
        self.frameworks = set()
        self.port = None
        self.wrappers = []
        self.node_info = {}

    def run(self):
        for path in walk(self.root, (".go",)):
            if path.endswith("_test.go") or "/mocks/" in path.replace("\\", "/"):
                continue
            self.index(path)
        mounts = self.find_mounts()
        for f in self.files:
            self.routes(f, mounts)
        self.resolve_wrappers()
        return self

    # ---------------- index ----------------
    def index(self, path):
        src = read(path)
        if not src:
            return
        s = strip_comments(src, "go")
        m = mask_strings(s, "go")
        pm = re.search(r"^package\s+(\w+)", m, re.M)
        pkg = pm.group(1) if pm else "main"
        self.pkgs.add(pkg)
        imports = re.findall(r'"([^"]+)"', " ".join(re.findall(r"import\s*\(([\s\S]*?)\)", s)) +
                             " ".join(re.findall(r'^import\s+(?:\w+\s+)?("[^"]+")', s, re.M)))
        for imp in imports:
            for fw, key in (("gin", "gin-gonic/gin"), ("echo", "labstack/echo"), ("chi", "go-chi/chi"),
                            ("gorilla/mux", "gorilla/mux"), ("fiber", "gofiber/fiber"),
                            ("httprouter", "julienschmidt/httprouter"), ("grpc", "google.golang.org/grpc")):
                if key in imp:
                    self.frameworks.add(fw)
        f = {"path": path, "rel": rel(self.proot, path), "src": src, "s": s, "m": m, "pkg": pkg,
             "L": Lines(src), "funcs": []}
        self.files.append(f)
        mp = re.search(r'(?:Run|ListenAndServe(?:TLS)?|Listen|Start)\(\s*"[^"]*:(\d{2,5})"', s) or \
            re.search(r'Addr:\s*"[^"]*:(\d{2,5})"', s)
        if mp and not self.port:
            self.port = mp.group(1)
        for tm in re.finditer(r"\btype\s+(\w+)\s+(struct|interface)\s*\{", m):
            end = match_close(m, tm.end() - 1)
            body = s[tm.end():end]
            if tm.group(2) == "interface":
                self.ifaces.add(tm.group(1))
                continue
            fields = {}
            for line in re.split(r"[;\n]", body):
                fm = re.match(r"^\s*(\w+(?:\s*,\s*\w+)*)\s+\*?(?:\[\])?\*?(?:(\w+)\.)?(\w+)", line)
                if fm:
                    for name in re.split(r"\s*,\s*", fm.group(1)):
                        fields[name] = (fm.group(2), fm.group(3))
            self.structs[tm.group(1)] = fields
        for fm in GO_FUNC_RE.finditer(m):
            recv_var, recv_type, name = fm.group(1), fm.group(2) or "", fm.group(3)
            p_open = fm.end() - 1
            p_close = match_close(m, p_open, "(", ")")
            body_open = self._body_open(m, p_close + 1)
            if body_open < 0:
                continue
            body_end = match_close(m, body_open)
            params = {}
            pending = []  # Go groups params: (m, u string) -> both are strings
            for part in split_args(s[p_open + 1:p_close] + ")"):
                pm2 = re.match(r"\s*(\w+)\s+(?:\.\.\.)?[*\[\]]*(?:(\w+)\.)?(\w+)", part)
                if pm2:
                    for pn in pending + [pm2.group(1)]:
                        params[pn] = (pm2.group(2), pm2.group(3))
                    pending = []
                elif re.fullmatch(r"\s*\w+\s*", part):
                    pending.append(part.strip())
            info = {"file": f, "pkg": pkg, "recv_var": recv_var, "recv_type": recv_type, "name": name,
                    "start": fm.start(), "body": (body_open, body_end), "line": f["L"].at(fm.start()),
                    "params": params, "sig": s[fm.start():body_open].strip()}
            key = (pkg, recv_type, name)
            self.funcs[key] = info
            self.by_name.setdefault(name, []).append(key)
            f["funcs"].append(info)

    @staticmethod
    def _body_open(m, i):
        depth = 0
        n = len(m)
        while i < n:
            c = m[i]
            if c in "([":
                depth += 1
            elif c in ")]":
                depth -= 1
            elif c == "{" and depth == 0:
                if re.search(r"(interface|struct)\s*$", m[max(0, i - 12):i]):
                    i = match_close(m, i) + 1
                    continue
                return i
            elif c == "\n" and depth == 0 and i > 0 and m[i - 1] not in ",(":
                # declaration without body (e.g. assembly stubs)
                if not re.search(r"[\w)\]*]\s*$", m[max(0, i - 2):i]):
                    pass
            i += 1
        return -1

    # ---------------- nodes ----------------
    def kind_for(self, pkg, typ, name):
        t = f"{pkg} {typ} {name}".lower()
        for words, k in ((("handler", "controller", "api", "route", "http", "endpoint", "server"), "controller"),
                         (("service", "usecase", "svc", "business", "domain"), "service"),
                         (("repo", "store", "dao", "db", "persistence", "storage", "repository"), "repository"),
                         (("client", "notifier", "gateway", "adapter", "producer", "publisher"), "client")):
            if any(w in t for w in words):
                return k
        return "function"

    def fnode(self, key):
        info = self.funcs[key]
        pkg, typ, name = key
        label = f"{typ}.{name}()" if typ else f"{pkg}.{name}()"
        nid = f"{self.module}:go:{pkg}.{typ}.{name}"
        f = info["file"]
        self.m.node(nid, label, self.kind_for(pkg, typ, name), f["rel"], info["line"],
                    group=typ or f"package {pkg}", module=self.module, symbol=label,
                    snippet=snippet_of(f["src"], info["start"], info["body"][1] + 1),
                    detail=f"package {pkg}" + (f", method on {typ}" if typ else ", function"))
        self.node_info[nid] = info
        if nid not in getattr(self, "_done", set()):
            self._done = getattr(self, "_done", set()) | {nid}
            self.calls(info, nid)
        return nid

    def resolve_wrappers(self):
        """n.post(ctx, "/api/x") where post() builds the URL from its parameter -> concrete call."""
        for w in self.wrappers:
            callers = {a for (a, b) in list(self.m.edges) if b == w["src"]}
            done = False
            for cid in callers:
                ci = self.node_info.get(cid)
                if not ci:
                    continue
                f = ci["file"]
                bs, be = ci["body"]
                bm, bsrc = f["m"][bs:be], f["s"][bs:be]
                for cm in re.finditer(r"(?<![\w])(?:\w+\.)?%s\s*\(" % re.escape(w["name"]), bm):
                    args = split_args(bsrc[cm.end():cm.end() + 500])
                    if len(args) <= w["idx"]:
                        continue
                    a = args[w["idx"]]
                    if '"' not in a and "`" not in a:
                        continue
                    url = go_url(w["expr"]).replace("{%s}" % w["param"], go_url(a))
                    verb = w["verb"]
                    vi = w.get("verb_idx")
                    if vi is not None and len(args) > vi:
                        cand = re.sub(r"^http\.Method", "", args[vi].strip()).strip('"').upper()
                        if cand in HTTP_VERBS:
                            verb = cand
                    nid = f"{self.module}:http:{verb}:{url}"
                    host = re.match(r"https?://[^/]+|\{[^}]+\}", url)
                    line = f["L"].at(bs + cm.start())
                    self.m.node(nid, f"HTTP {verb} {url}" if verb != "HTTP" else f"HTTP {url}", "http", f["rel"], line,
                                group=host.group(0) if host else "External HTTP", module=self.module,
                                detail=f"called from {f['rel']}:{line}, sent through {w['name']}()", hint=f"via {w['name']}()")
                    self.m.edge(cid, nid, verb)
                    done = True
            if done:
                self.m.edges.pop((w["src"], w["generic"]), None)

    def method_on(self, typ, name, prefer_pkg=None):
        """Key of method `name` on type `typ` (or on an implementation if typ is an interface)."""
        cands = [k for k in self.by_name.get(name, []) if k[1]]
        exact = [k for k in cands if k[1] == typ]
        if exact:
            return exact[0]
        if typ in self.ifaces or not exact:
            tl = typ.lower()
            cands.sort(key=lambda k: (not (k[1].lower() in tl or tl in k[1].lower()),
                                      "mock" in k[1].lower(), k[0] != prefer_pkg))
            return cands[0] if cands else None
        return None

    def calls(self, info, src_id):
        f = info["file"]
        bs, be = info["body"]
        bm, bsrc = f["m"][bs:be], f["s"][bs:be]
        rv, rt, pkg = info["recv_var"], info["recv_type"], info["pkg"]
        fields = self.structs.get(rt, {})
        for cm in re.finditer(r"(?<![\w.])(\w+)\.(\w+)\.(\w+)\s*\(", bm):
            v, fld, meth = cm.groups()
            if v == rv and fld in fields:
                key = self.method_on(fields[fld][1], meth, fields[fld][0])
                if key:
                    self.m.edge(src_id, self.fnode(key))
        for cm in re.finditer(r"(?<![\w.])(\w+)\.(\w+)\s*\(", bm):
            v, name = cm.groups()
            key = None
            if v == rv and rt:
                key = (pkg, rt, name) if (pkg, rt, name) in self.funcs else None
            elif v in self.pkgs and v not in info["params"]:
                key = next((k for k in self.by_name.get(name, []) if k[0] == v and not k[1]), None)
            elif v in info["params"]:
                ptype = info["params"][v][1]
                if ptype in self.structs or ptype in self.ifaces:
                    key = self.method_on(ptype, name)
            if key is None and name not in GO_GENERIC and len(name) > 3:
                cands = [k for k in self.by_name.get(name, []) if k[1] and "mock" not in k[1].lower()]
                if len(cands) == 1 and v not in ("c", "ctx", "w", "r", "http", "json", "fmt", "log", "errors"):
                    key = cands[0]
            if key and key in self.funcs and key != (pkg, rt, info["name"]):
                self.m.edge(src_id, self.fnode(key))
        for cm in re.finditer(r"(?<![\w.])(\w+)\s*\(", bm):
            name = cm.group(1)
            if name in GO_BUILTINS:
                continue
            key = (pkg, "", name)
            if key in self.funcs and name != info["name"]:
                self.m.edge(src_id, self.fnode(key))
        self.externals(f, bm, bsrc, src_id, info)

    def externals(self, f, bm, bsrc, src_id, info=None):
        for em in re.finditer(r"\.(Query|QueryRow|Exec|QueryContext|QueryRowContext|ExecContext|Select|"
                              r"Get|NamedExec|NamedQuery|Raw|QueryxContext|Queryx|SelectContext|GetContext)\s*\(", bm):
            args = bsrc[em.end():em.end() + 600]
            sm = re.search(r'([`"])([\s\S]*?)\1', args[:400])
            if not sm:
                continue
            sql = sm.group(2)
            tm = re.search(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([\w.\"]+)", sql, re.I)
            vm = re.match(r"\s*(\w+)", sql)
            if not tm or not vm or vm.group(1).upper() not in ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "UPSERT", "MERGE"):
                continue
            table = tm.group(1).strip('"')
            nid = f"{self.module}:db:{table}"
            self.m.node(nid, f"{table} (table)", "db", group="Database", module=self.module,
                        detail="SQL: " + re.sub(r"\s+", " ", sql)[:160])
            self.m.edge(src_id, nid, vm.group(1).upper())
        for em in re.finditer(r"\.(?:Table|Model)\(\s*(?:\"(\w+)\"|&?(\w+)\{)", bsrc):
            table = em.group(1) or em.group(2)
            nid = f"{self.module}:db:{table}"
            self.m.node(nid, f"{table} (gorm)", "db", group="Database", module=self.module, detail="GORM model/table")
            self.m.edge(src_id, nid)
        for em in re.finditer(r"http\.(Get|Post|Head|PostForm)\(\s*", bm):
            self._http(src_id, em.group(1).upper().replace("POSTFORM", "POST"), first_arg(bsrc[em.end():em.end() + 300]), info)
        for em in re.finditer(r"http\.NewRequest(?:WithContext)?\(\s*", bm):
            parts = split_args(bsrc[em.end():em.end() + 400])
            if "ctx" in parts[0].lower() or "context" in parts[0].lower():
                parts = parts[1:]
            if len(parts) >= 2:
                verb = re.sub(r"^http\.Method", "", parts[0]).strip('"')
                self._http(src_id, verb.upper() if verb.upper() in HTTP_VERBS else verb, parts[1], info)
        for em in re.finditer(r"\.R\(\)[\s\S]{0,200}?\.(Get|Post|Put|Delete|Patch)\(\s*", bm):
            self._http(src_id, em.group(1).upper(), first_arg(bsrc[em.end():em.end() + 300]), info)
        for em in re.finditer(r"\bTopic:\s*([^,}\n]+)", bsrc):
            t = em.group(1).strip().strip('"')
            nid = f"{self.module}:kafka:{t}"
            self.m.node(nid, f"Kafka: {t}", "queue", group="Kafka", module=self.module, detail=f"topic {t}")
            self.m.edge(src_id, nid, "publish")

    def _http(self, src_id, verb, expr, info=None):
        url = go_url(expr)
        verb_param = None
        if verb not in HTTP_VERBS:
            # method comes from a variable (e.g. a request-builder helper): show it as plain HTTP
            verb_param, verb = verb, "HTTP"
        nid = f"{self.module}:http:{verb}:{url}"
        if info:
            names = list(info["params"])
            idents = re.findall(r"(?<![\w.])(\w+)(?![\w(])", re.sub(r'"[^"]*"|`[^`]*`', "", expr))
            for idx, pn in enumerate(names):
                if pn in idents:
                    self.wrappers.append({"src": src_id, "name": info["name"], "idx": idx, "param": pn,
                                          "verb": verb, "expr": expr, "generic": nid,
                                          "verb_idx": names.index(verb_param) if verb_param in names else None})
                    break
        host = re.match(r"https?://[^/]+", url)
        base = re.match(r"\{(\w+)\}", url)
        grp = host.group(0) if host else (f"{{{base.group(1)}}}" if base else "External HTTP")
        self.m.node(nid, f"HTTP {verb} {url}" if verb != "HTTP" else f"HTTP {url}", "http", group=grp,
                    module=self.module, detail=f"Go HTTP call: {expr[:120]}")
        self.m.edge(src_id, nid, verb if verb != "HTTP" else "")

    # ---------------- routes ----------------
    def _router_vars(self, info):
        f = info["file"]
        bs, be = info["body"]
        body = f["m"][bs:be]
        vars_ = {v for v, (_, t) in info["params"].items() if GO_ROUTER_TYPES.fullmatch(t) or
                 GO_ROUTER_TYPES.search(f"{_}.{t}" if _ else t)}
        vars_ |= {m.group(1) for m in GO_ROUTER_CTORS.finditer(body)}
        changed = True
        while changed:
            changed = False
            for gm in re.finditer(r"(\w+)\s*:?=\s*(\w+)\.(?:Group|PathPrefix|Route|Subrouter|Prefix)\(", body):
                if gm.group(2) in vars_ and gm.group(1) not in vars_:
                    vars_.add(gm.group(1))
                    changed = True
        vars_.add("http")
        return vars_

    def _prefixes(self, info, base):
        f = info["file"]
        bs, be = info["body"]
        body, src = f["m"][bs:be], f["s"][bs:be]
        pre = {}
        for v in self._router_vars(info):
            pre.setdefault(v, base)
        for gm in re.finditer(r"(\w+)\s*:?=\s*(\w+)\.(?:Group|PathPrefix|Prefix)\(\s*", body):
            lit = literal(src, gm.end(), 0) or ""
            pre[gm.group(1)] = join_path(pre.get(gm.group(2), base), lit) if lit else pre.get(gm.group(2), base)
        regions = []
        for rm in re.finditer(r"(\w+)\.Route\(\s*", body):
            lit = literal(src, rm.end(), 0)
            if lit is None:
                continue
            fm = re.search(r"func\s*\(\s*(\w+)\s+[\w.*]+\)\s*\{", body[rm.end():rm.end() + 200])
            if not fm:
                continue
            o = rm.end() + fm.end() - 1
            regions.append((o, match_close(body, o), fm.group(1), rm.group(1), lit))
        return pre, regions, body, src

    def find_mounts(self):
        mounts = {}
        for _ in range(3):
            for f in self.files:
                for info in f["funcs"]:
                    base = mounts.get(info["name"], "")
                    pre, regions, body, src = self._prefixes(info, base)
                    for mm in re.finditer(r"(\w+)\.Mount\(\s*", body):
                        lit = literal(src, mm.end(), 0)
                        cm = re.search(r",\s*(?:\w+\.)?(\w+)\s*\(?", body[mm.end():mm.end() + 120])
                        if lit is not None and cm:
                            mounts[cm.group(1)] = join_path(pre.get(mm.group(1), base), lit)
                    for cm in re.finditer(r"(?:\w+\.)?(\w+)\(\s*(\w+)\.Group\(\s*", body):
                        lit = literal(src, cm.end(), 0)
                        if lit is not None:
                            mounts[cm.group(1)] = join_path(pre.get(cm.group(2), base), lit)
                    for cm in re.finditer(r"(?:\w+\.)?(\w+)\(\s*(\w+)\s*\)", body):
                        if cm.group(2) in pre and pre[cm.group(2)] not in ("", "/") and cm.group(1) in self.by_name:
                            mounts.setdefault(cm.group(1), pre[cm.group(2)])
        return mounts

    def routes(self, f, mounts):
        for info in f["funcs"]:
            base = mounts.get(info["name"], "")
            pre, regions, body, src = self._prefixes(info, base)
            routers = set(pre)
            for rm in re.finditer(r"(?<![\w.])(\w+)\.(\w+)\(\s*", body):
                var, verb = rm.groups()
                if verb not in GO_VERBS or var not in routers:
                    continue
                path = literal(src, rm.end(), 0)
                if path is None:
                    continue
                if var == "http" and verb not in ("HandleFunc", "Handle"):
                    continue
                call_open = rm.end() - 1
                while body[call_open] != "(":
                    call_open -= 1
                call_close = match_close(body, call_open, "(", ")")
                args = src[call_open + 1:call_close]
                handler_expr = args.split(",", 1)[1].strip() if "," in args else ""
                prefix = pre.get(var, base)
                for (o, c, v, outer, lit) in sorted(regions, key=lambda r: r[0]):
                    if o < rm.start() < c and v == var:
                        prefix = join_path(self._region_prefix(regions, o, outer, pre, base), lit)
                methods = [verb.upper()] if verb.upper() in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS") else ["ANY"]
                mm = re.match(r"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+(.*)$", path)
                if mm:
                    methods, path = [mm.group(1)], mm.group(2)
                mx = re.match(r"\s*\.Methods\(([^)]*)\)", body[call_close + 1:call_close + 120])
                if mx:
                    methods = re.findall(r"[A-Z]+", src[call_close + 1:call_close + 120][mx.start(1):mx.end(1)]) or methods
                full = join_path(prefix, path) if path not in ("", "/") else (prefix or "/")
                hid = self.handler_node(info, handler_expr, call_open + 1 + args.find(handler_expr) + info["body"][0] if handler_expr else 0)
                for meth in methods:
                    self.m.entry(type="REST", method=meth, path=full, handler=hid, file=f["rel"],
                                 line=f["L"].at(info["body"][0] + rm.start()), module=self.module,
                                 info={"Framework": ", ".join(sorted(self.frameworks)) or "net/http",
                                       "Registered in": f"{info['name']}()"},
                                 symbol=self.m.nodes[hid]["symbol"] if hid in self.m.nodes else handler_expr)

    def _region_prefix(self, regions, pos, var, pre, base):
        prefix = pre.get(var, base)
        for (o, c, v, outer, lit) in sorted(regions, key=lambda r: r[0]):
            if o < pos < c and v == var:
                prefix = join_path(self._region_prefix(regions, o, outer, pre, base), lit)
        return prefix

    def handler_node(self, info, expr, abs_pos):
        f = info["file"]
        expr_m = mask_strings(expr, "go")
        if re.match(r"\s*func\s*\(", expr_m):
            o = abs_pos + expr_m.find("{")
            info2 = dict(info, name=f"{info['name']}$inline", start=abs_pos, body=(o, match_close(f["m"], o)),
                         line=f["L"].at(abs_pos), recv_var=None, recv_type="", params={})
            nid = f"{self.module}:go:inline:{f['rel']}:{info2['line']}"
            self.m.node(nid, f"inline handler ({os.path.basename(f['rel'])}:{info2['line']})", "controller",
                        f["rel"], info2["line"], group=f"package {info['pkg']}", module=self.module,
                        snippet=snippet_of(f["src"], abs_pos, info2["body"][1] + 1),
                        symbol="inline func", detail="anonymous handler function")
            self.calls(info2, nid)
            return nid
        tokens = [t for t in re.finditer(r"([A-Za-z_]\w*(?:\.\w+)?)\s*(\()?", expr_m)]
        cands = [t.group(1) for t in tokens if not t.group(2)] or [t.group(1) for t in tokens]
        for tok in reversed(cands):
            if "." in tok:
                a, b = tok.split(".", 1)
                if a in self.pkgs:
                    key = next((k for k in self.by_name.get(b, []) if k[0] == a and not k[1]), None)
                else:
                    keys = [k for k in self.by_name.get(b, []) if k[1]]
                    keys.sort(key=lambda k: (self.kind_for(*k) != "controller", "mock" in k[1].lower()))
                    key = keys[0] if keys else None
            else:
                key = (info["pkg"], "", tok) if (info["pkg"], "", tok) in self.funcs else None
            if key:
                return self.fnode(key)
        nid = f"{self.module}:go:unresolved:{expr.strip()[:60]}"
        self.m.node(nid, expr.strip()[:60] or "handler", "controller", f["rel"], info["line"],
                    module=self.module, detail="handler expression not resolved to a function")
        return nid


HTTP_VERBS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def go_url(expr):
    """Readable URL from a Go expression: "a" + x.base + "/p/" + id -> {base}/p/{id}."""
    expr = expr.strip()
    fm = re.match(r'fmt\.Sprintf\(\s*"([^"]*)"\s*(?:,(.*))?\)$', expr, re.S)
    if fm:
        args = [a.strip().split(".")[-1] for a in (fm.group(2) or "").split(",") if a.strip()]
        out = fm.group(1)
        for a in args:
            out = re.sub(r"%[sdvq]", "{%s}" % re.sub(r"\W", "", a), out, count=1)
        return out
    parts = []
    for p in re.split(r"\s*\+\s*", expr):
        if p[:1] in "\"`":
            parts.append(p.strip("\"`"))
        elif p:
            parts.append("{%s}" % re.sub(r"\(.*", "", p).split(".")[-1])
    return "".join(parts)


# ==========================================================================
# React (React Router, Next.js) + API calls
# ==========================================================================

JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs")
HTTP_OBJ = r"(?:axios|\w*[aA]pi\w*|\w*[cC]lient\w*|http\w*|\$http|request|instance|service|fetcher|ky)"


def js_url(text):
    """`${import.meta.env.VITE_X}/a/${id}` -> {VITE_X}/a/:id"""
    def rep(m):
        expr = m.group(1).strip()
        last = re.split(r"[.\s]", expr)[-1]
        if m.start() == 0 or re.search(r"(URL|URI|BASE|HOST|API|ENV|ORIGIN|DOMAIN|ENDPOINT)", expr, re.I):
            return "{%s}" % last
        return ":" + re.sub(r"\W", "", last)
    return re.sub(r"\$\{([^}]*)\}", rep, text)


def js_defs(m):
    """Function definitions in masked JS: (offset, name, params). Covers function declarations,
    arrow functions, object/class methods and anonymous default exports."""
    rx = re.compile(
        r"export\s+default\s+(?:async\s+)?function\s*\*?\s*\(([^)]*)\)"
        r"|(?:async\s+)?function\s*\*?\s*([\w$]+)\s*\(([^)]*)\)"
        r"|(?:const|let|var)\s+([\w$]+)\s*=\s*(?:async\s+)?(?:function\s*\*?\s*\(([^)]*)\)|\(([^)]*)\)\s*=>|([\w$]+)\s*=>)"
        r"|export\s+default\s+(?:async\s+)?(?:\(([^)]*)\)|([\w$]+))\s*=>"
        r"|(?:^|[,{\s])([\w$]+)\s*:\s*(?:async\s+)?(?:function\s*\(([^)]*)\)|\(([^)]*)\)\s*=>|([\w$]+)\s*=>)"
        r"|^\s*(?:static\s+)?(?:async\s+)?([\w$]+)\s*\(([^)]*)\)\s*\{", re.M)
    out = []
    for dm in rx.finditer(m):
        g = dm.groups()
        if g[0] is not None:
            out.append((dm.start(), "default", g[0]))
        elif g[1]:
            out.append((dm.start(), g[1], g[2]))
        elif g[3]:
            out.append((dm.start(), g[3], next((x for x in g[4:7] if x is not None), "")))
        elif g[7] is not None or g[8]:
            out.append((dm.start(), "default", g[7] if g[7] is not None else g[8]))
        elif g[9]:
            out.append((dm.start(), g[9], next((x for x in g[10:13] if x is not None), "")))
        elif g[13] and g[13] not in ("if", "for", "while", "switch", "catch", "return", "function"):
            out.append((dm.start(), g[13], g[14]))
    return out


def js_params(params):
    """(index, name, key): plain params give key None; destructured {a, b} give each key."""
    out = []
    for idx, p in enumerate(split_args((params or "") + ")")):
        p = p.strip()
        if p.startswith("{"):
            for k in re.findall(r"([\w$]+)\s*(?:[:=][^,}]*)?(?:,|$|})", p.strip("{} ")):
                out.append((idx, k, k))
        else:
            mm = re.match(r"(?:\.\.\.)?\s*([\w$]+)", p)
            if mm:
                out.append((idx, mm.group(1), None))
    return out


def js_expr_to_template(arg, before):
    """URL argument -> template text with ${...} for variables. A local variable is replaced by
    the expression it was assigned (const url = `${BASE}${path}`)."""
    if not arg:
        return None
    a = arg.strip()
    if a[0] in "`'\"":
        return a[1:-1] if a[-1] == a[0] else a[1:]
    if re.fullmatch(r"[\w$.]+", a):
        am = None
        for am in re.finditer(r"(?:const|let|var)\s+%s\s*=\s*([^;\n]+)" % re.escape(a), before):
            pass
        if am:
            return js_expr_to_template(am.group(1), "")
        return "${%s}" % a
    if re.fullmatch(r"[\w$.'\"`/\s+:{}-]+", a) and "+" in a:
        out = ""
        for x in a.split("+"):
            x = x.strip()
            out += x[1:-1] if x[:1] in "'\"`" else "${%s}" % x
        return out
    return None


class ReactAnalyzer:
    def __init__(self, root, project_root, module, model, pkg):
        self.root = root
        self.proot = project_root
        self.module = module
        self.m = model
        self.pkg = pkg
        deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
        self.is_next = "next" in deps
        self.files = {}
        self.base_urls = []
        self.env_reads = []
        self.consts = {}

    def run(self):
        for path in walk(self.root, JS_EXTS):
            low = path.lower()
            if re.search(r"\.(test|spec|stories|cy|d)\.[jt]sx?$", low):
                continue
            self.parse(path)
        self.resolve_wrappers()
        for f in self.files.values():
            self.jsx_routes(f)
            self.object_routes(f)
        if self.is_next:
            self.next_routes()
        return self

    def parse(self, path):
        src = read(path, 600_000)
        if not src:
            return
        s = strip_comments(src, "js")
        m = mask_strings(s, "js")
        f = {"path": path, "rel": rel(self.proot, path), "src": src, "s": s, "m": m, "L": Lines(src),
             "imports": {}, "deps": set(), "http": []}
        d = os.path.dirname(path)
        for im in re.finditer(r"\bimport\s+(?:type\s+)?([\w*{}\s,$]+?)\s+from\s+['\"]([^'\"]+)['\"]", s):
            target = self.resolve(d, im.group(2))
            if not target:
                continue
            f["deps"].add(target)
            spec = im.group(1)
            dm = re.match(r"\s*([\w$]+)", spec)
            if dm and dm.group(1) not in ("type",):
                f["imports"][dm.group(1)] = target
            for nm in re.finditer(r"([\w$]+)(?:\s+as\s+([\w$]+))?", (re.search(r"\{([^}]*)\}", spec) or [None, ""])[1]):
                f["imports"][nm.group(2) or nm.group(1)] = target
        for im in re.finditer(r"(?:const|let|var)\s+([\w$]+)\s*=\s*(?:React\.)?lazy\(\s*\(\)\s*=>\s*import\(\s*['\"]([^'\"]+)['\"]", s):
            target = self.resolve(d, im.group(2))
            if target:
                f["imports"][im.group(1)] = target
                f["deps"].add(target)
        for im in re.finditer(r"\b(?:export\s+(?:\*|\{[^}]*\})\s+from|import\(|require\()\s*['\"]([^'\"]+)['\"]", s):
            target = self.resolve(d, im.group(1))
            if target:
                f["deps"].add(target)
        L = f["L"]
        pats = [
            (r"\bfetch\(\s*", None),
            (rf"\b{HTTP_OBJ}\.(get|post|put|delete|patch|head)\s*(?:<[^>()]*>)?\(\s*", 1),
        ]
        f["env_consts"] = {cm.group(1): cm.group(2) for cm in re.finditer(
            r"(?:const|let|var)\s+(\w+)\s*=\s*(?:process\.env|import\.meta\.env)\.(\w+)", s)}
        f["wrappers"] = []
        defs = js_defs(m)
        for rx, vg in pats:
            for hm in re.finditer(rx, m):
                arg = first_arg(s[hm.end():hm.end() + 500])
                enclosing = [x for x in defs if x[0] < hm.start()]
                fstart = enclosing[-1][0] if enclosing else 0
                raw = js_expr_to_template(arg, s[fstart:hm.start()])
                if raw is None:
                    continue
                if vg:
                    verb = hm.group(vg).upper()
                else:
                    mm = re.search(r"method\s*:\s*['\"](\w+)", s[hm.end():hm.end() + 400])
                    verb = mm.group(1).upper() if mm else "GET"
                generic = False
                if enclosing:
                    _, fname, params = enclosing[-1]
                    for idx, pn, key in js_params(params):
                        if re.search(r"\$\{\s*%s\s*\}" % re.escape(pn), raw):
                            f["wrappers"].append({"name": fname, "idx": idx, "param": pn, "key": key, "verb": verb,
                                                  "raw": raw, "line": L.at(hm.start())})
                            generic = True
                            break
                url = self.pretty_url(f, raw)
                f["http"].append((verb, url, L.at(hm.start()), "", generic))
        f["default_import"] = {dm.group(1): self.resolve(d, dm.group(2)) for dm in re.finditer(
            r"\bimport\s+([\w$]+)\s*(?:,\s*\{[^}]*\})?\s+from\s+['\"]([^'\"]+)['\"]", s)}
        for cm in re.finditer(r"(?:const|let|var)\s+(\w+)\s*=\s*(['\"`])([^'\"`\n]*)\2", s):
            self.consts.setdefault(cm.group(1), cm.group(3))
        for cm in re.finditer(r"['\"]?(\w+)['\"]?\s*:\s*(['\"`])(/[^'\"`\n]*|https?://[^'\"`\n]*)\2", s):
            self.consts.setdefault(cm.group(1), cm.group(3))
        for hm in re.finditer(r"\bquery\s*:\s*\(?[\w\s,{}]*\)?\s*=>\s*(?:\(\s*\{\s*url\s*:\s*)?([`'\"])", s):
            q = hm.group(1)
            e = s.find(q, hm.end())
            body = s[hm.end():e]
            mm = re.search(r"method\s*:\s*['\"](\w+)", s[e:e + 200])
            f["http"].append(((mm.group(1).upper() if mm else "GET"), js_url(body), L.at(hm.start()), "", False))
        for bm in re.finditer(r"baseURL\s*:\s*([^,}\n]+)", s):
            self.base_urls.append((bm.group(1).strip(), f["rel"]))
        for em in re.finditer(r"(?:process\.env|import\.meta\.env)\.([A-Z_][A-Z0-9_]*)", s):
            self.env_reads.append((em.group(1), f["rel"], L.at(em.start())))
        self.files[path] = f

    def pretty_url(self, f, raw):
        """Template URL -> readable form; consts read from env vars show the env var name."""
        out = raw
        for const, env in f.get("env_consts", {}).items():
            out = re.sub(r"\$\{\s*%s\s*\}" % re.escape(const), "${%s}" % env, out)
        out = re.sub(r"\$\{\s*(\w+)\s*\}(?=.)", lambda mm: "${%s}" % mm.group(1), out)
        url = js_url(out)
        return url

    def resolve_wrappers(self):
        """Calls like fetchFromApi('/api/x') -> concrete HTTP calls in the caller's file.
        Handles named, default and object-method helpers, object parameters ({ relativePath }),
        and paths kept in constants (ENDPOINTS.LIST)."""
        self.resolved_wrappers = set()
        by_file = {p: f["wrappers"] for p, f in self.files.items() if f.get("wrappers")}
        if not by_file:
            return
        for path, f in self.files.items():
            targets = []
            defaults = {loc: tgt for loc, tgt in f.get("default_import", {}).items() if tgt}
            imported_files = set(f["imports"].values()) | set(defaults.values())
            for wfile in imported_files | ({path} if path in by_file else set()):
                for w in by_file.get(wfile, []):
                    names = set()
                    if w["name"] == "default":
                        names |= {loc for loc, tgt in defaults.items() if tgt == wfile}
                    else:
                        names |= {loc for loc, tgt in f["imports"].items() if tgt == wfile and loc == w["name"]}
                        if wfile == path:
                            names.add(w["name"])
                    for n in names:
                        targets.append((rf"(?<![\w.]){re.escape(n)}\s*\(", n, w, wfile))
                    if wfile != path and w["name"] != "default":
                        targets.append((rf"\b[\w$]+\.{re.escape(w['name'])}\s*\(", w["name"], w, wfile))
            for rx, name, w, wfile in targets:
                for cm in re.finditer(rx, f["m"]):
                    pre = f["m"][max(0, cm.start() - 20):cm.start()]
                    if re.search(r"(function|async)\s*$", pre) or re.search(r"(?:const|let|var)\s+$", pre):
                        continue
                    args = split_args(f["s"][cm.end():cm.end() + 800])
                    if len(args) <= w["idx"]:
                        continue
                    a = args[w["idx"]].strip()
                    if w.get("key"):
                        km = re.search(r"\b%s\s*:\s*([^,}]+)" % re.escape(w["key"]), a)
                        if not km:
                            continue
                        a = km.group(1).strip()
                    lit = self.arg_value(a)
                    if lit is None:
                        continue
                    filled = re.sub(r"\$\{\s*%s\s*\}" % re.escape(w["param"]), lambda _: lit, w["raw"])
                    url = self.pretty_url(self.files[wfile], filled)
                    via = f"{name}() in {rel(self.proot, wfile)}:{w['line']}"
                    f["http"].append((w["verb"], url, f["L"].at(cm.start()), via, False))
                    self.resolved_wrappers.add((wfile, w["name"]))
                    f.setdefault("uses_wrapper", set()).add(wfile)
        self.__dict__.pop("_reach", None)

    def arg_value(self, a):
        """A call argument as text: literals, templates, constants (ENDPOINTS.X) and their concatenation."""
        a = a.strip()
        if not a:
            return None
        if a[0] == "`" and a[-1] == "`":
            return a[1:-1]
        if a[0] in "'\"" and a[-1] == a[0]:
            return a[1:-1]
        parts = [x.strip() for x in a.split("+")]
        out, known = "", False
        for p in parts:
            if p[:1] in "'\"`" and p[-1:] == p[:1]:
                out += p[1:-1]
                known = True
            elif re.fullmatch(r"[\w$.]+", p):
                key = p.split(".")[-1]
                if key in self.consts:
                    out += self.consts[key]
                    known = True
                else:
                    out += "${%s}" % key
            else:
                return None
        return out if known else None

    def is_component(self, path):
        f = self.files.get(path)
        if not f:
            return False
        low = path.replace("\\", "/").lower()
        if re.search(r"/(api|apis|services?|clients?|http|store|slices?|utils?|helpers?|constants?|config)/", low):
            return False
        return bool(re.search(r"<[A-Za-z][\w.]*[\s/>]", f["m"]))

    def resolve(self, d, spec):
        if spec.startswith("."):
            base = os.path.normpath(os.path.join(d, spec))
        elif spec.startswith(("@/", "~/")):
            base = os.path.join(self.root, "src", spec[2:])
        elif spec.startswith(("src/", "app/", "components/", "pages/")):
            base = os.path.join(self.root, spec) if not spec.startswith("src/") else os.path.join(self.root, spec)
        else:
            return None
        for ext in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", "/index.ts", "/index.tsx", "/index.js", "/index.jsx"):
            p = base + ext
            if os.path.isfile(p):
                return p
        return None

    # ---------------- routes ----------------
    def jsx_routes(self, f):
        m, s = f["m"], f["s"]
        if "<Route" not in m:
            return
        events = [(x.start(), "open") for x in re.finditer(r"<Route\b", m)]
        events += [(x.start(), "close") for x in re.finditer(r"</Route\s*>", m)]
        stack = []
        for pos, ev in sorted(events):
            if ev == "close":
                if stack:
                    stack.pop()
                continue
            depth, i = 0, pos
            while i < len(m):
                if m[i] == "{":
                    depth += 1
                elif m[i] == "}":
                    depth -= 1
                elif m[i] == ">" and depth == 0:
                    break
                i += 1
            tag = s[pos:i + 1]
            selfclose = m[i - 1] == "/"
            pm = re.search(r"\bpath\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|\{\s*[\"'`]([^\"'`]*)[\"'`]\s*\})", tag)
            path = next((g for g in pm.groups() if g is not None), None) if pm else None
            index = bool(re.search(r"\bindex\b(?!\s*=\s*\{\s*false)", tag))
            comp = re.search(r"element\s*=\s*\{\s*<\s*([A-Z][\w.]*)", tag) or \
                re.search(r"(?:component|Component)\s*=\s*\{\s*([A-Z][\w.]*)", tag)
            parents = [p for p in stack if p]
            if path is not None or index:
                full = join_path(*parents, path or "") if not (path or "").startswith("/") else join_path(path)
                redirect = re.search(r"<Navigate\b[^>]*\bto\s*=\s*[{\"']+\s*[\"'`]?([^\"'`}]+)", tag)
                self.add_route(f, full, comp.group(1) if comp else None, f["L"].at(pos),
                               redirect.group(1) if redirect else None, index=index)
            if not selfclose:
                stack.append(path if path and not path.startswith("/") else (path or ""))
                if path and path.startswith("/"):
                    stack[:] = [path]

    def object_routes(self, f):
        m, s = f["m"], f["s"]
        if not re.search(r"createBrowserRouter|createHashRouter|createMemoryRouter|useRoutes|RouteObject|"
                         r"\broutes\s*[:=]\s*\[", m):
            return
        events = []
        for x in re.finditer(r"[{}]", m):
            events.append((x.start(), x.group(0)))
        for x in re.finditer(r"\bpath\s*:\s*", m):
            lit = literal(s, x.end(), 0)
            if lit is not None:
                events.append((x.start(), ("path", lit)))
        for x in re.finditer(r"\belement\s*:\s*<\s*([A-Z][\w.]*)|\b(?:Component|component)\s*:\s*([A-Z][\w.]*)", m):
            events.append((x.start(), ("comp", x.group(1) or x.group(2))))
        for x in re.finditer(r"\blazy\s*:\s*\(\)\s*=>\s*import\(\s*", m):
            lit = literal(s, x.end(), 0)
            if lit:
                events.append((x.start(), ("lazy", lit)))
        for x in re.finditer(r"\bindex\s*:\s*true", m):
            events.append((x.start(), ("index", True)))
        for x in re.finditer(r"\bchildren\s*:", m):
            events.append((x.start(), ("children", True)))
        stack = []
        for pos, ev in sorted(events, key=lambda e: e[0]):
            if ev == "{":
                stack.append({"pos": pos})
            elif ev == "}":
                if not stack:
                    continue
                fr = stack.pop()
                if ("path" in fr or fr.get("index")) and any(k in fr for k in ("comp", "lazy", "children", "index")):
                    parents = [x["path"] for x in stack if "path" in x]
                    p = fr.get("path", "")
                    full = join_path(p) if p.startswith("/") else join_path(*parents, p)
                    comp = fr.get("comp")
                    target = None
                    if fr.get("lazy"):
                        target = self.resolve(os.path.dirname(f["path"]), fr["lazy"])
                    self.add_route(f, full, comp, f["L"].at(fr["pos"]), None, target=target, index=fr.get("index"))
            elif stack:
                k, v = ev
                stack[-1].setdefault(k, v)

    def add_route(self, f, path, comp, line, redirect=None, target=None, index=False):
        if comp in ("Navigate", "Redirect"):
            comp = None
        target = target or (f["imports"].get(comp.split(".")[0]) if comp else None)
        if comp and not target:
            # component defined in the same file
            if re.search(r"(?:function|const|class)\s+%s\b" % re.escape(comp), f["s"]):
                target = f["path"]
        info = {}
        if comp:
            info["Component"] = comp
        if redirect:
            info["Redirects to"] = redirect
        if index:
            info["Index route"] = "yes"
        hid = self.page_node(target, comp) if (target or comp) else None
        if hid is None and redirect:
            hid = self.m.node(f"{self.module}:redirect:{path}", f"redirect -> {redirect}", "component",
                              f["rel"], line, group="Router", module=self.module)
        for e in self.m.entries:
            if e.get("module") == self.module and e["type"] == "ROUTE" and e["path"] == path and e["handler"] == hid:
                return
        self.m.entry(type="ROUTE", method="PAGE", path=path, handler=hid, file=f["rel"], line=line,
                     module=self.module, info=info, symbol=comp or (f"redirect -> {redirect}" if redirect else ""))

    def page_node(self, target, comp):
        if not target:
            nid = f"{self.module}:page:{comp}"
            self.m.node(nid, comp, "page", group=comp, module=self.module, detail="component (file not resolved)")
            return nid
        return self.mod_node(target, kind="page", label=comp)

    def mod_node(self, path, kind=None, label=None, depth=0, seen=None):
        f = self.files.get(path)
        r = rel(self.proot, path)
        nid = f"{self.module}:mod:{r}"
        base = os.path.splitext(os.path.basename(path))[0]
        if base == "index":
            base = os.path.basename(os.path.dirname(path))
        if not kind:
            low = r.lower()
            kind = ("service" if re.search(r"/(api|apis|services?|clients?|http|requests?|queries|store|slices?)/", "/" + low)
                    or re.search(r"(api|service|client)\.[jt]sx?$", low)
                    else "hook" if base.startswith("use") else "component")
        exists = nid in self.m.nodes
        snip = ""
        if f:
            dm = re.search(r"export\s+default\s+(?:async\s+)?function|export\s+(?:const|function|async)", f["s"])
            start = dm.start() if dm else 0
            snip = snippet_of(f["src"], start, min(len(f["src"]), start + 900))
        self.m.node(nid, label or base, kind if kind != "hook" else "component", r,
                    1, group=label or base, module=self.module, snippet=snip, symbol=base,
                    detail={"page": "page component (route target)", "service": "API / data module",
                            "component": "component or hook"}.get(kind, kind))
        if exists or not f:
            return nid
        seen = seen or set()
        seen.add(path)
        for verb, url, line, via, generic in self.eff_http(path):
            full = url
            if not re.match(r"(https?://|\{)", url) and self.base_urls:
                full = "{%s}%s" % (js_url(self.base_urls[0][0]).strip("{}").split(".")[-1].strip("`'\" "), url if url.startswith("/") else "/" + url)
            hid = f"{self.module}:http:{verb}:{full}"
            host = re.match(r"https?://[^/]+|\{[^}]+\}", full)
            self.m.node(hid, f"{verb} {full}", "http", r, line, group=host.group(0) if host else "API (relative)",
                        module=self.module, detail=f"called from {r}:{line}" + (f", sent through {via}" if via else "")
                        + (". The path is filled in by each caller; see the pages that use it." if generic else ""),
                        hint=f"via {via.split('(')[0]}()" if via else "")
            self.m.edge(nid, hid, verb)
        if depth < 5:
            shown = 0
            for dep in sorted(f["deps"]):
                if dep in seen or dep not in self.files:
                    continue
                wrapper = dep in f.get("uses_wrapper", ())
                if self.reaches_http(dep, set()) or wrapper:
                    self.m.edge(nid, self.mod_node(dep, depth=depth + 1, seen=seen), "calls" if wrapper else "")
                elif depth <= 1 and shown < 8 and self.is_component(dep):
                    shown += 1
                    self.m.edge(nid, self.mod_node(dep, depth=depth + 1, seen=seen), "renders")
        return nid

    def eff_http(self, path):
        """HTTP calls of a file; a helper's generic call is hidden once its callers were resolved."""
        f = self.files.get(path) or {"http": []}
        resolved = {w for wf, w in getattr(self, "resolved_wrappers", set()) if wf == path}
        out = []
        for verb, url, line, via, generic in f["http"]:
            if generic and resolved:
                continue
            out.append((verb, url, line, via, generic))
        return out

    def reaches_http(self, path, seen, depth=0):
        cache = self.__dict__.setdefault("_reach", {})
        if path in cache:
            return cache[path]
        f = self.files.get(path)
        if not f or path in seen or depth > 6:
            return False
        if self.eff_http(path):
            cache[path] = True
            return True
        seen.add(path)
        r = any(self.reaches_http(d, seen, depth + 1) for d in f["deps"])
        if depth == 0:
            cache[path] = r
        return r

    def next_routes(self):
        for top in ("pages", "src/pages", "app", "src/app"):
            d = os.path.join(self.root, top)
            if not os.path.isdir(d):
                continue
            for path in walk(d, JS_EXTS):
                r = rel(d, path)
                stem = os.path.splitext(r)[0]
                parts = [p for p in stem.split("/") if not (p.startswith("(") and p.endswith(")")) and not p.startswith("@")]
                conv = []
                for p in parts:
                    p = re.sub(r"^\[\[?\.\.\.(\w+)\]?\]$", r"*\1", p)
                    p = re.sub(r"^\[(\w+)\]$", r":\1", p)
                    conv.append(p)
                f = self.files.get(path)
                if not f:
                    continue
                if top.endswith("pages"):
                    if parts[-1].startswith("_"):
                        continue
                    if conv and conv[-1] == "index":
                        conv = conv[:-1]
                    if conv and conv[0] == "api":
                        self._next_api(f, join_path(*conv), ["ANY"])
                    else:
                        self.add_route(f, join_path(*conv), None, 1, target=path)
                else:
                    if parts[-1] == "page":
                        self.add_route(f, join_path(*conv[:-1]), None, 1, target=path)
                    elif parts[-1] == "route":
                        verbs = re.findall(r"export\s+(?:async\s+)?(?:function|const)\s+(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b", f["s"]) or ["ANY"]
                        self._next_api(f, join_path(*conv[:-1]), verbs)

    def _next_api(self, f, path, verbs):
        hid = self.mod_node(f["path"], kind="controller", label=f"API {path}")
        for v in verbs:
            self.m.entry(type="REST", method=v, path=path, handler=hid, file=f["rel"], line=1,
                         module=self.module, info={"Framework": "Next.js API route"}, symbol=f["rel"])


# ==========================================================================
# Terraform (HCL)
# ==========================================================================

def _hcl_string_end(t, i):
    """t[i] == '"'; index after the closing quote (handles ${ } and %{ } with nested strings)."""
    n = len(t)
    j = i + 1
    while j < n:
        c = t[j]
        if c == "\\":
            j += 2
            continue
        if c == '"':
            return j + 1
        if c in "$%" and j + 1 < n and t[j + 1] == "{":
            depth, k = 0, j + 1
            while k < n:
                if t[k] == "{":
                    depth += 1
                elif t[k] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                elif t[k] == '"':
                    k = _hcl_string_end(t, k) - 1
                k += 1
            j = k + 1
            continue
        if c == "\n":
            return j
        j += 1
    return n


def hcl_prepare(text):
    """(stripped, masked): comments blanked; in `masked` string and heredoc bodies are '_'."""
    s = list(text)
    m = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            e = _hcl_string_end(text, i)
            for k in range(i + 1, max(i + 1, e - 1)):
                if m[k] != "\n":
                    m[k] = "_"
            i = e
            continue
        if c == "<" and text.startswith("<<", i):
            hm = re.match(r"<<-?\s*([A-Za-z_]\w*)[ \t]*\n", text[i:i + 80])
            if hm:
                marker = hm.group(1)
                em = re.compile(r"^[ \t]*" + re.escape(marker) + r"[ \t]*$", re.M).search(text, i + hm.end())
                e = em.end() if em else n
                for k in range(i + hm.end(), em.start() if em else n):
                    if m[k] != "\n":
                        m[k] = "_"
                i = e
                continue
        if c == "#" or (c == "/" and text.startswith("//", i)):
            j = text.find("\n", i)
            j = n if j == -1 else j
            for k in range(i, j):
                s[k] = m[k] = " "
            i = j
            continue
        if c == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            for k in range(i, j):
                if s[k] != "\n":
                    s[k] = m[k] = " "
            i = j
            continue
        i += 1
    return "".join(s), "".join(m)


_IDENT = re.compile(r"[A-Za-z_][\w-]*")


def hcl_parse(s, m, start, end, L):
    """Parse an HCL body into attributes and blocks (values kept as expression text)."""
    items = []
    i = start
    while i < end:
        c = m[i]
        if c in " \t\r\n,;":
            i += 1
            continue
        im = _IDENT.match(m, i, end)
        if not im:
            i += 1
            continue
        name = im.group(0)
        j = im.end()
        while j < end and m[j] in " \t":
            j += 1
        if j < end and m[j] == "=" and m[j + 1:j + 2] != "=":
            k = j + 1
            depth = 0
            while k < end:
                ch = m[k]
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                elif ch == "\n" and depth == 0:
                    # an expression may continue after a trailing operator
                    if not re.search(r"(\?|:|&&|\|\||[+\-*/,(]|=>)\s*$", m[j + 1:k]):
                        break
                k += 1
            items.append({"t": "attr", "name": name, "expr": s[j + 1:k].strip(), "line": L.at(i), "pos": i, "end": k})
            i = k
            continue
        labels = []
        while j < end:
            while j < end and m[j] in " \t":
                j += 1
            if j < end and m[j] == '"':
                e = _hcl_string_end(s, j)
                labels.append(s[j + 1:e - 1])
                j = e
            else:
                lm = _IDENT.match(m, j, end)
                if lm:
                    labels.append(lm.group(0))
                    j = lm.end()
                else:
                    break
        if j < end and m[j] == "{":
            close = match_close(m, j)
            items.append({"t": "block", "type": name, "labels": labels, "line": L.at(i), "start": i, "end": close,
                          "body": hcl_parse(s, m, j + 1, min(close, end), L)})
            i = close + 1
        else:
            i = j + 1
    return items


def hcl_attrs(body, prefix=""):
    """Flatten attributes of a body (nested blocks become prefix.attr)."""
    out = []
    for it in body:
        if it["t"] == "attr":
            out.append((prefix + it["name"], it["expr"], it["line"]))
        else:
            out += hcl_attrs(it["body"], prefix + it["type"] + ".")
    return out


def hcl_unquote(expr):
    e = expr.strip()
    if len(e) >= 2 and e[0] == '"' and e[-1] == '"' and _hcl_string_end(e, 0) == len(e):
        return e[1:-1]
    return e


def hcl_flatten(prefix, expr, out, depth=0):
    """Flatten an HCL value: objects become key.sub entries; lists and expressions stay as text."""
    e = expr.strip()
    if e.startswith("{") and e.endswith("}") and depth < 6:
        s_, m_ = hcl_prepare(e)
        L = Lines(e)
        body = hcl_parse(s_, m_, 1, len(e) - 1, L)
        entries = [it for it in body if it["t"] == "attr"]
        # object keys written as "key" = value or key: value
        if not entries:
            for km in re.finditer(r'(?:^|[\n,{])\s*"?([\w.-]+)"?\s*[:=]\s*', e):
                pass
        if entries:
            for it in entries:
                hcl_flatten(f"{prefix}.{it['name']}" if prefix else it["name"], it["expr"], out, depth + 1)
            return out
        for km in re.finditer(r'"([^"]+)"\s*[:=]\s*("[^"]*"|[^,\n}]+)', e):
            out[f"{prefix}.{km.group(1)}" if prefix else km.group(1)] = hcl_unquote(km.group(2))
        if not any(k.startswith(prefix) for k in out):
            out[prefix] = re.sub(r"\s+", " ", e)
        return out
    out[prefix] = hcl_unquote(re.sub(r"\s+", " ", e))
    return out


TF_REF_RE = re.compile(r"(?<![\w.$-])(?:(var|local|module)\.([\w-]+)(?:\.([\w-]+))?|data\.([\w-]+)\.([\w-]+)|"
                       r"([a-z][a-z0-9]*_[a-z0-9_]+)\.([A-Za-z_][\w-]*))")
TF_KINDS = [
    (r"^(random|null|time|tls|local|external|template|archive)_", "helper"),
    (r"(cloudwatch|_log_|logging|_alarm|monitor|dashboard|datadog|grafana|prometheus|newrelic|_metric)", "monitoring"),
    (r"(_db_|_rds|rds_|dynamodb|elasticache|redshift|docdb|neptune|_sql|cosmosdb|opensearch|elasticsearch|"
     r"memorydb|bigtable|spanner|_redis|postgres|mysql|mongodb)", "db"),
    (r"(_sqs|_sns|kinesis|_msk|kafka|eventbridge|cloudwatch_event|event_grid|eventgrid|pubsub|mq_broker|servicebus|_sfn|step_function)", "queue"),
    (r"(_lb|_alb|_elb|load_balancer|application_gateway|cloudfront|api_gateway|apigatewayv2|_ingress|route53|dns|"
     r"front_door|cdn|_waf)", "edge"),
    (r"(_iam|_kms|secret|_acm|certificate|key_vault|security_hub|guardduty|ssm_parameter|_role|_policy|cognito)", "security"),
    (r"(_vpc|subnet|route_table|_route\b|internet_gateway|nat_gateway|security_group|network_acl|_eip|vpc_endpoint|"
     r"virtual_network|network_interface|firewall|peering|transit_gateway|_network)", "network"),
    (r"(_s3|_efs|_ebs|storage|bucket|_ecr|backup|glacier|fsx|_disk)", "storage"),
    (r"(_ecs|_eks|_instance|launch_template|autoscaling|lambda|function|container|kubernetes_|helm_release|_batch|"
     r"app_service|cloud_run|compute|_vm|virtual_machine|beanstalk|_job)", "compute"),
]
TF_FRIENDLY = {
    "aws_vpc": "VPC (private network)", "aws_subnet": "Subnet", "aws_internet_gateway": "Internet gateway",
    "aws_nat_gateway": "NAT gateway", "aws_security_group": "Security group (firewall rules)",
    "aws_lb": "Load balancer", "aws_alb": "Load balancer", "aws_lb_listener": "Load balancer listener (port/protocol)",
    "aws_lb_target_group": "Target group (where the LB sends traffic)", "aws_lb_listener_rule": "Listener routing rule",
    "aws_route53_record": "DNS record", "aws_route53_zone": "DNS zone", "aws_cloudfront_distribution": "CDN distribution",
    "aws_ecs_cluster": "ECS cluster", "aws_ecs_service": "ECS service (runs the containers)",
    "aws_ecs_task_definition": "ECS task definition (container spec)", "aws_eks_cluster": "Kubernetes cluster (EKS)",
    "aws_instance": "EC2 virtual machine", "aws_lambda_function": "Lambda function", "aws_autoscaling_group": "Auto scaling group",
    "aws_db_instance": "RDS database", "aws_rds_cluster": "Aurora database cluster", "aws_db_subnet_group": "Database subnet group",
    "aws_dynamodb_table": "DynamoDB table", "aws_elasticache_cluster": "ElastiCache (Redis/Memcached)",
    "aws_s3_bucket": "S3 bucket", "aws_ecr_repository": "Container image registry (ECR)",
    "aws_sqs_queue": "SQS queue", "aws_sns_topic": "SNS topic (notifications)", "aws_sns_topic_subscription": "SNS subscription",
    "aws_msk_cluster": "Kafka cluster (MSK)", "aws_iam_role": "IAM role (permissions identity)", "aws_iam_policy": "IAM policy",
    "aws_iam_role_policy_attachment": "Attaches a policy to a role", "aws_kms_key": "Encryption key (KMS)",
    "aws_secretsmanager_secret": "Secret (Secrets Manager)", "aws_secretsmanager_secret_version": "Secret value",
    "aws_acm_certificate": "TLS certificate", "aws_cloudwatch_log_group": "Log group", "aws_cloudwatch_metric_alarm": "Alarm",
    "aws_apigatewayv2_api": "API Gateway (HTTP API)", "aws_apigatewayv2_route": "API Gateway route",
    "aws_apigatewayv2_integration": "API Gateway integration (backend target)", "aws_iam_policy_document": "IAM policy JSON (built in code)",
    "random_password": "Generated random password", "kubernetes_deployment": "Kubernetes deployment",
    "kubernetes_service": "Kubernetes service", "helm_release": "Helm chart release",
    "azurerm_resource_group": "Azure resource group", "azurerm_kubernetes_cluster": "AKS cluster",
    "google_container_cluster": "GKE cluster", "google_sql_database_instance": "Cloud SQL database",
}


def tf_kind(rtype):
    for rx, k in TF_KINDS:
        if re.search(rx, rtype):
            return k
    return "infra"


def tf_friendly(rtype):
    if rtype in TF_FRIENDLY:
        return TF_FRIENDLY[rtype]
    prov, _, rest = rtype.partition("_")
    return f"{prov.upper()} {rest.replace('_', ' ')}"


def tf_dirs(root):
    dirs = set()
    for path in walk(root, (".tf",)):
        dirs.add(os.path.dirname(path))
    return dirs


class TerraformAnalyzer:
    def __init__(self, root, project_root, module, model):
        self.root = root
        self.proot = project_root
        self.module = module
        self.m = model
        self.stacks = {}
        self.families = []
        self.deps = []
        self.providers = {}
        self.backends = set()
        self.tf_version = ""

    # ---------------- parse ----------------
    def run(self):
        for d in sorted(tf_dirs(self.root)):
            self.parse_stack(d)
        called = set()
        for st in self.stacks.values():
            for mc in st["modules"].values():
                if mc["local"] in self.stacks:
                    called.add(mc["local"])
                    self.stacks[mc["local"]].setdefault("callers", []).append(f"{st['rel']} (module.{mc['name']})")
        for st in self.stacks.values():
            st["root"] = st["rel"] not in called or bool(st["backend"])
        for st in self.stacks.values():
            self.stack_node(st)
        for st in self.stacks.values():
            self.graph(st)
        for st in self.stacks.values():
            self.entries(st)
        self.env_families()
        return self

    def parse_stack(self, d):
        r = rel(self.proot, d)
        st = {"dir": d, "rel": r, "files": [], "variables": {}, "locals": {}, "resources": {}, "data": {},
              "modules": {}, "outputs": {}, "providers": [], "backend": None, "tfvars": []}
        for f in sorted(os.listdir(d)):
            p = os.path.join(d, f)
            if not os.path.isfile(p):
                continue
            if f.endswith(".tf"):
                self.parse_file(st, p)
            elif f.endswith((".tfvars", ".tfvars.json")) or (f.endswith((".hcl", ".tfbackend")) and "backend" in f.lower()):
                st["tfvars"].append(p)
        self.stacks[r] = st

    def parse_file(self, st, path):
        src = read(path)
        s, m = hcl_prepare(src)
        L = Lines(src)
        fr = rel(self.proot, path)
        st["files"].append(fr)
        for b in hcl_parse(s, m, 0, len(m), L):
            if b["t"] != "block":
                continue
            t, lab = b["type"], b["labels"]
            snip = snippet_of(src, b["start"], b["end"] + 1, max_lines=30, max_chars=2200)
            info = {"file": fr, "line": b["line"], "snippet": snip, "body": b["body"], "attrs": hcl_attrs(b["body"])}
            if t == "resource" and len(lab) >= 2:
                st["resources"][f"{lab[0]}.{lab[1]}"] = dict(info, type=lab[0], name=lab[1])
            elif t == "data" and len(lab) >= 2:
                st["data"][f"data.{lab[0]}.{lab[1]}"] = dict(info, type=lab[0], name=lab[1])
            elif t == "module" and lab:
                attrs = {a: e for a, e, _ in info["attrs"]}
                source = hcl_unquote(attrs.get("source", ""))
                local = None
                if source.startswith((".", "/")):
                    local = rel(self.proot, os.path.normpath(os.path.join(os.path.dirname(path), source)))
                st["modules"][lab[0]] = dict(info, name=lab[0], source=source, version=hcl_unquote(attrs.get("version", "")),
                                             local=local, inputs={k: v for k, v in attrs.items()
                                                                  if k not in ("source", "version", "providers", "count", "for_each", "depends_on")})
                if not local:
                    self.deps.append({"name": source, "version": hcl_unquote(attrs.get("version", "")) or "(none)",
                                      "scope": f"module in {st['rel']}"})
            elif t == "variable" and lab:
                attrs = {a: e for a, e, _ in info["attrs"] if "." not in a}
                st["variables"][lab[0]] = {"type": attrs.get("type", ""), "default": attrs.get("default"),
                                           "description": hcl_unquote(attrs.get("description", "")),
                                           "sensitive": attrs.get("sensitive", "") == "true", "file": fr, "line": b["line"]}
            elif t == "output" and lab:
                attrs = {a: e for a, e, _ in info["attrs"] if "." not in a}
                st["outputs"][lab[0]] = {"value": attrs.get("value", ""), "description": hcl_unquote(attrs.get("description", "")),
                                         "sensitive": attrs.get("sensitive", "") == "true", "file": fr, "line": b["line"]}
            elif t == "locals":
                for it in b["body"]:
                    if it["t"] == "attr":
                        st["locals"][it["name"]] = {"expr": it["expr"], "file": fr, "line": it["line"]}
            elif t == "provider" and lab:
                attrs = {a: e for a, e, _ in info["attrs"]}
                st["providers"].append({"name": lab[0], "alias": hcl_unquote(attrs.get("alias", "")),
                                        "region": attrs.get("region", ""), "file": fr, "line": b["line"]})
            elif t == "terraform":
                for it in b["body"]:
                    if it["t"] == "attr" and it["name"] == "required_version":
                        self.tf_version = hcl_unquote(it["expr"])
                    if it["t"] == "block" and it["type"] == "backend":
                        st["backend"] = {"type": (it["labels"] or ["?"])[0],
                                         "config": {a: hcl_unquote(e) for a, e, _ in hcl_attrs(it["body"])},
                                         "file": fr, "line": it["line"]}
                        self.backends.add(st["backend"]["type"])
                    if it["t"] == "block" and it["type"] == "required_providers":
                        for p in it["body"]:
                            if p["t"] != "attr":
                                continue
                            flat = hcl_flatten("", p["expr"], {})
                            src_ = flat.get("source", p["name"])
                            ver = flat.get("version", hcl_unquote(p["expr"]) if not p["expr"].startswith("{") else "")
                            self.providers[p["name"]] = (src_, ver)

    # ---------------- graph ----------------
    def nid(self, st, addr):
        return f"{self.module}:tf:{st['rel']}:{addr}"

    def refs(self, st, expr, seen=None):
        """Addresses (resource/data/module.x) referenced by an expression; locals are followed."""
        out, uses = [], set()
        seen = seen or set()
        for m in TF_REF_RE.finditer(expr):
            if m.group(1) == "local":
                name = m.group(2)
                uses.add(f"local.{name}")
                if name in st["locals"] and name not in seen:
                    seen.add(name)
                    o2, u2 = self.refs(st, st["locals"][name]["expr"], seen)
                    out += o2
                    uses |= u2
            elif m.group(1) == "var":
                uses.add(f"var.{m.group(2)}")
            elif m.group(1) == "module":
                out.append(("module." + m.group(2), m.group(3) or ""))
            elif m.group(4):
                out.append((f"data.{m.group(4)}.{m.group(5)}", ""))
            elif m.group(6):
                out.append((f"{m.group(6)}.{m.group(7)}", ""))
        return out, uses

    def stack_node(self, st):
        rel_ = st["rel"]
        sid = f"{self.module}:tf:stack:{rel_}"
        kind = "stack" if st["root"] else "module"
        first = next((f for f in st["files"] if f.endswith("main.tf")), st["files"][0] if st["files"] else None)
        extra = []
        if st["variables"]:
            extra.append({"title": "Variables (inputs)", "cols": ["Name", "Type", "Default", "Description"],
                          "rows": [[k + (" (sensitive)" if v["sensitive"] else ""), v["type"],
                                    "required" if v["default"] is None else mask_value(k if not v["sensitive"] else "secret", re.sub(r"\s+", " ", v["default"])[:80]),
                                    v["description"]] for k, v in st["variables"].items()]})
        if st["outputs"]:
            extra.append({"title": "Outputs (what it exports)", "cols": ["Name", "Value", "Description"],
                          "rows": [[k, "(sensitive)" if v["sensitive"] else re.sub(r"\s+", " ", v["value"])[:90], v["description"]]
                                   for k, v in st["outputs"].items()]})
        if st["locals"]:
            extra.append({"title": "Locals", "cols": ["Name", "Expression", "Where"],
                          "rows": [[k, re.sub(r"\s+", " ", v["expr"])[:90], f"{v['file']}:{v['line']}"] for k, v in st["locals"].items()]})
        info_rows = []
        if st["backend"]:
            b = st["backend"]
            info_rows.append(["State backend", f"{b['type']} " + ", ".join(f"{k}={v}" for k, v in b["config"].items())])
        for p in st["providers"]:
            info_rows.append(["Provider", f"{p['name']}" + (f" (alias {p['alias']})" if p["alias"] else "") +
                              (f", region {p['region']}" if p["region"] else "") + f"  [{p['file']}:{p['line']}]"])
        if st.get("callers"):
            info_rows.append(["Used by", ", ".join(st["callers"])])
        if st["tfvars"]:
            info_rows.append(["Variable files", ", ".join(rel(self.proot, x) for x in st["tfvars"])])
        info_rows.append(["Files", ", ".join(st["files"])])
        extra.insert(0, {"title": "Stack", "cols": ["", ""], "rows": info_rows})
        self.m.node(sid, rel_, kind, first, 1, group=rel_, module=self.module, symbol=rel_,
                    hint="root stack" if st["root"] else "module code",
                    detail=("Root stack: you run terraform plan/apply here." if st["root"] else
                            "Reusable module: called by other stacks, not applied on its own.")
                           + f" {len(st['resources'])} resources, {len(st['modules'])} module calls.",
                    extra=extra)

    def graph(self, st):
        rel_ = st["rel"]
        sid = f"{self.module}:tf:stack:{rel_}"
        items = {}
        for addr, r in list(st["resources"].items()) + list(st["data"].items()):
            nid = self.nid(st, addr)
            count = next((a for a, _, _ in r["attrs"] if a in ("count", "for_each")), None)
            dep = next((e for a, e, _ in r["attrs"] if a == "depends_on"), None)
            _, uses = self.refs(st, " ".join(e for _, e, _ in r["attrs"]))
            det = tf_friendly(r["type"]) + (f". Multiple copies via {count}." if count else ".")
            if uses:
                det += " Uses " + ", ".join(sorted(uses)[:8]) + "."
            self.m.node(nid, addr, "tfdata" if addr.startswith("data.") else tf_kind(r["type"]), r["file"], r["line"],
                        group=rel_, module=self.module, snippet=r["snippet"], symbol=addr, detail=det,
                        hint=tf_friendly(r["type"]),
                        extra=[{"title": "Settings", "cols": ["Attribute", "Value"],
                                "rows": [[a, mask_value(a, re.sub(r"\s+", " ", e)[:120])] for a, e, _ in r["attrs"][:40]]}])
            items[addr] = (nid, r)
        for name, mc in st["modules"].items():
            nid = self.nid(st, "module." + name)
            det = f"Calls module {mc['source']}" + (f" version {mc['version']}" if mc["version"] else "") + "."
            self.m.node(nid, f"module.{name}", "module", mc["file"], mc["line"], group=rel_, module=self.module,
                        snippet=mc["snippet"], symbol=f"module.{name}", detail=det,
                        hint="module " + (mc["local"] or mc["source"].split("/")[-2] if "/" in mc["source"] else mc["source"]),
                        extra=[{"title": "Inputs passed to the module", "cols": ["Input", "Value"],
                                "rows": [[k, mask_value(k, re.sub(r"\s+", " ", v)[:120])] for k, v in mc["inputs"].items()]}])
            items["module." + name] = (nid, mc)
        targets = set()
        for addr, (nid, r) in items.items():
            for a, e, _ in r["attrs"]:
                if a in ("source", "version"):
                    continue
                found, _ = self.refs(st, e)
                for ref, sub in found:
                    if ref in items and ref != addr:
                        lbl = a.split(".")[-1] if a != "depends_on" else "depends on"
                        if ref.startswith("module.") and sub:
                            lbl = sub
                        self.m.edge(nid, items[ref][0], lbl)
                        targets.add(ref)
        for name, mc in st["modules"].items():
            src_id = items["module." + name][0]
            if mc["local"] and mc["local"] in self.stacks:
                self.m.edge(src_id, f"{self.module}:tf:stack:{mc['local']}", "module code")
            elif mc["source"]:
                ext = f"{self.module}:tf:ext:{mc['source']}"
                self.m.node(ext, mc["source"].split("//")[0][-48:], "module", group="external modules", module=self.module,
                            detail=f"External module {mc['source']}" + (f" version {mc['version']}" if mc["version"] else "")
                                   + ". Its code is not in this repository.")
                self.m.edge(src_id, ext, mc["version"] or "module code")
        tops = [a for a in items if a not in targets] or list(items)
        tops.sort(key=lambda a: (not a.startswith("module."), tf_kind(items[a][1].get("type", "")) not in ("edge",), a))
        for a in tops:
            self.m.edge(sid, items[a][0], "")

    def entries(self, st):
        sid = f"{self.module}:tf:stack:{st['rel']}"
        env, _ = detect_env(st["rel"] + "/x.tf")
        info = {"Kind": "root stack (plan/apply here)" if st["root"] else "reusable module",
                "Resources": str(len(st["resources"])), "Module calls": str(len(st["modules"]))}
        if st["root"] and env != "default":
            info["Environment"] = env
        if st["backend"]:
            info["State"] = f"{st['backend']['type']}: " + st["backend"]["config"].get("key", "") if st["backend"]["config"] else st["backend"]["type"]
        if st.get("callers"):
            info["Used by"] = ", ".join(st["callers"])
        if st["outputs"]:
            info["Outputs"] = ", ".join(st["outputs"])
        first = next((f for f in st["files"] if f.endswith("main.tf")), st["files"][0] if st["files"] else "")
        self.m.entry(type="STACK" if st["root"] else "MODULE", method="ROOT" if st["root"] else "MODULE",
                     path=st["rel"], handler=sid, file=first, line=1, module=self.module, info=info, symbol=st["rel"])
        for addr, r in st["resources"].items():
            if r["type"] == "aws_apigatewayv2_route":
                rk = next((hcl_unquote(e) for a, e, _ in r["attrs"] if a == "route_key"), "")
                mm = re.match(r"(\w+)\s+(\S+)", rk)
                self.m.entry(type="API GATEWAY", method=(mm.group(1) if mm else "ANY"), path=(mm.group(2) if mm else rk),
                             handler=self.nid(st, addr), file=r["file"], line=r["line"], module=self.module,
                             info={"Stack": st["rel"], "Resource": addr}, symbol=addr)
            if r["type"] in ("aws_lb_listener_rule", "aws_alb_listener_rule"):
                for a, e, _ in r["attrs"]:
                    if a.endswith("path_pattern.values"):
                        for v in re.findall(r'"([^"]+)"', e):
                            self.m.entry(type="LB RULE", method="ANY", path=v, handler=self.nid(st, addr),
                                         file=r["file"], line=r["line"], module=self.module,
                                         info={"Stack": st["rel"], "Resource": addr}, symbol=addr)

    # ---------------- environments ----------------
    def env_families(self):
        envs_found = set()
        # (a) variable files per stack: defaults vs each *.tfvars
        for st in self.stacks.values():
            if not st["tfvars"]:
                continue
            raw = {"default": {}}
            sens = {k for k, v in st["variables"].items() if v["sensitive"]}
            for k, v in st["variables"].items():
                if v["default"] is not None:
                    hcl_flatten("var." + k, v["default"], raw["default"])
            files = [{"path": st["variables"][k]["file"], "env": "default"} for k in list(st["variables"])[:1]]
            folder_env, _ = detect_env(st["rel"] + "/x.tf")
            for p in st["tfvars"]:
                r = rel(self.proot, p)
                fname = os.path.basename(p)
                if fname in ("terraform.tfvars", "terraform.tfvars.json") or fname.endswith(".auto.tfvars"):
                    env = folder_env
                else:
                    env, _ = detect_env(r)
                    if env == "default":
                        env = os.path.splitext(fname)[0].replace(".tfvars", "")
                files.append({"path": r, "env": env})
                prefix = "backend." if fname.endswith((".hcl", ".tfbackend")) else "var."
                text = read(p)
                vals = {}
                if p.endswith(".json"):
                    try:
                        vals = {prefix + k: v for k, v in flatten_json(json.loads(text)).items()}
                    except ValueError:
                        pass
                else:
                    s_, m_ = hcl_prepare(text)
                    for it in hcl_parse(s_, m_, 0, len(m_), Lines(text)):
                        if it["t"] == "attr":
                            hcl_flatten(prefix + it["name"], it["expr"], vals)
                for k in list(vals):
                    if k.split(".")[1] in sens:
                        vals[k] = "***** (sensitive)"
                raw.setdefault(env, {}).update(vals)
            if not raw["default"]:
                del raw["default"]
                files = [f for f in files if f["env"] != "default"]
            if len(raw) > 1 or folder_env != "default":
                if folder_env != "default" and set(raw) <= {"default", folder_env}:
                    continue  # covered by the env-folder comparison below
                self.families.append(self._family(f"{st['rel']}/*.tfvars", raw, files))
                envs_found |= set(raw)
        # (b) one folder per environment: compare module inputs, backend, provider and tfvars
        groups = {}
        for st in self.stacks.values():
            if not st["root"]:
                continue
            env, fam = detect_env(st["rel"] + "/main.tf")
            if env == "default":
                continue
            vals = {}
            for name, mc in st["modules"].items():
                for k, v in mc["inputs"].items():
                    hcl_flatten(f"module.{name}.{k}", v, vals)
                if mc["version"]:
                    vals[f"module.{name}.version"] = mc["version"]
            if st["backend"]:
                for k, v in st["backend"]["config"].items():
                    vals[f"backend.{k}"] = v
            for p in st["providers"]:
                if p["region"]:
                    vals[f"provider.{p['name']}.region"] = hcl_unquote(p["region"])
            for k, v in st["variables"].items():
                if v["default"] is not None:
                    hcl_flatten("var." + k, v["default"], vals)
            for p in st["tfvars"]:
                if os.path.basename(p) in ("terraform.tfvars",) or p.endswith(".auto.tfvars"):
                    text = read(p)
                    s_, m_ = hcl_prepare(text)
                    for it in hcl_parse(s_, m_, 0, len(m_), Lines(text)):
                        if it["t"] == "attr":
                            key = "var." + it["name"]
                            if it["name"] in st["variables"] and st["variables"][it["name"]]["sensitive"]:
                                vals[key] = "***** (sensitive)"
                            else:
                                hcl_flatten(key, it["expr"], vals)
            g = groups.setdefault(os.path.dirname(fam), {"raw": {}, "files": []})
            g["raw"][env] = vals
            g["files"] += [{"path": f, "env": env} for f in st["files"]] + \
                          [{"path": rel(self.proot, p), "env": env} for p in st["tfvars"]]
        for fam, g in groups.items():
            if len(g["raw"]) >= 1:
                self.families.append(self._family(f"{fam} (one folder per environment)", g["raw"], g["files"]))
                envs_found |= set(g["raw"])
        # (c) maps keyed by environment name (terraform.workspace lookups)
        for st in self.stacks.values():
            raw = {}
            files = []
            for kind, table in (("local", st["locals"]), ("var", st["variables"])):
                for name, v in table.items():
                    expr = v.get("expr") if kind == "local" else v.get("default")
                    if not expr or "{" not in expr:
                        continue
                    flat = hcl_flatten("", re.sub(r"\[\s*terraform\.workspace\s*\]\s*$", "", expr.strip()), {})
                    per_env = {}
                    for k, val in flat.items():
                        head, _, rest = k.partition(".")
                        if head and env_of_name(head) and env_of_name(head) != "default":
                            per_env.setdefault(env_of_name(head), {})[f"{kind}.{name}" + (f".{rest}" if rest else "")] = val
                    if len(per_env) >= 2:
                        for e, kv in per_env.items():
                            raw.setdefault(e, {}).update(kv)
                        files.append({"path": f"{v['file']}:{v['line']}", "env": "workspace map"})
            if raw:
                self.families.append(self._family(f"{st['rel']} (values chosen by terraform.workspace)", raw, files))
                envs_found |= set(raw)
        self.envs = envs_found

    def _family(self, name, raw, files):
        envs = sorted(raw, key=env_rank)
        base = raw.get("default", {})
        keys = []
        for e in envs:
            for k in raw[e]:
                if k not in keys:
                    keys.append(k)
        eff = {}
        for e in envs:
            eff[e] = {}
            for k in keys:
                if k in raw[e]:
                    eff[e][k] = {"v": mask_value(k, raw[e][k]), "own": True}
                elif k in base and e != "default":
                    eff[e][k] = {"v": mask_value(k, base[k]), "own": False}
        return {"family": name, "module": self.module, "files": files, "envs": envs, "keys": keys, "values": eff,
                "tags": {k: classify_value(k, next((raw[e][k] for e in envs if k in raw[e]), "")) for k in keys}}

    def required_inputs(self):
        """Root-stack variables with no default: where each one gets its value."""
        out = []
        for st in self.stacks.values():
            if not st["root"]:
                continue
            given = {}
            for p in st["tfvars"]:
                text = read(p)
                s_, m_ = hcl_prepare(text)
                for it in hcl_parse(s_, m_, 0, len(m_), Lines(text)):
                    if it["t"] == "attr":
                        given.setdefault(it["name"], []).append(rel(self.proot, p))
            for k, v in st["variables"].items():
                if v["default"] is None:
                    out.append({"stack": st["rel"], "name": k, "type": v["type"], "description": v["description"],
                                "sensitive": v["sensitive"], "set_in": given.get(k, []),
                                "declared": f"{v['file']}:{v['line']}"})
        return out

    def stack_facts(self):
        stack, facts = [], {}
        if self.tf_version:
            stack.append(f"Terraform {self.tf_version}")
        for name, (src_, ver) in sorted(self.providers.items()):
            stack.append(f"{name} provider {ver}".strip())
            self.deps.insert(0, {"name": src_, "version": ver or "(any)", "scope": "provider"})
        for b in sorted(self.backends):
            stack.append(f"{b} state backend")
        roots = [s["rel"] for s in self.stacks.values() if s["root"]]
        mods = [s["rel"] for s in self.stacks.values() if not s["root"]]
        facts["Root stacks (you apply these)"] = ", ".join(roots) or "-"
        facts["Reusable modules"] = ", ".join(mods) or "-"
        facts["Resources declared"] = str(sum(len(s["resources"]) for s in self.stacks.values()))
        ext = sorted({d["name"] for d in self.deps if d["scope"].startswith("module")})
        if ext:
            facts["External modules"] = ", ".join(ext)
        return stack, facts


# ==========================================================================
# CI/CD pipeline (.gitlab-ci.yml) and container (Dockerfile)
# ==========================================================================

CI_RESERVED = {"stages", "variables", "include", "default", "workflow", "image", "services", "cache",
               "before_script", "after_script", "spec", "pages"}
DEFAULT_STAGES = [".pre", "build", "test", "deploy", ".post"]


def flow_list(v):
    """'[a, "b:c"]' -> ['a', 'b:c']"""
    v = (v or "").strip()
    if v.startswith("[") and v.endswith("]"):
        return [x.strip().strip("\"'") for x in split_args(v[1:-1] + ")") if x.strip()]
    return [v.strip("\"'")] if v else []


def env_from_name(name):
    toks = [t for t in re.split(r"[^A-Za-z0-9]+", (name or "").lower()) if t]
    if len(toks) == 1 and toks[0] in ("test", "tests"):
        return None  # a plain "test" stage/job/script runs unit tests, it is not the test environment
    for t in toks:
        if t in ENV_ALIASES and t not in ("default", "local"):
            return ENV_ALIASES[t]
    return None


def _top_keys(text):
    """Top-level YAML keys in order with their line numbers and anchors."""
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(r'^("[^"]+"|\'[^\']+\'|[^\s#\-](?:[^:\n]|:(?!\s|$))*?):(?=\s|$)(?:\s+(&[\w-]+))?', line)
        if m and not line.startswith((" ", "\t", "-")):
            out.append((m.group(1).strip("\"'"), i, (m.group(2) or "")[1:]))
    return out


def _group_flat(flat, keys):
    """Split a flat YAML dict into {top_key: {sub_key: value}}."""
    names = sorted({k for k, _, _ in keys}, key=len, reverse=True)
    out = {}
    for k, v in flat.items():
        for n in names:
            if k == n:
                out.setdefault(n, {})[""] = v
                break
            if k.startswith(n + ".") or k.startswith(n + "["):
                sub = k[len(n):]
                out.setdefault(n, {})[sub[1:] if sub.startswith(".") else sub] = v
                break
    return out


def analyze_pipeline(repo_root, proot):
    """Read .gitlab-ci.yml (and local includes) into stages, jobs, includes and variables."""
    main = os.path.join(repo_root, ".gitlab-ci.yml")
    if not os.path.isfile(main):
        return None
    files, queue = [], [main]
    raw_jobs, anchors, includes, variables, stages = {}, {}, [], {}, []
    while queue:
        path = queue.pop(0)
        if path in files or not os.path.isfile(path):
            continue
        files.append(path)
        text = read(path)
        fr = rel(proot, path)
        keys = _top_keys(text)
        line_of = {k: ln for k, ln, _ in keys}
        for k, ln, a in keys:
            if a:
                anchors[a] = k
        docs = parse_yaml(text)
        flat = {}
        for d in docs:
            flat.update(d)
        groups = _group_flat(flat, keys)
        # includes
        inc = groups.get("include", {})
        items = {}
        for sk, v in inc.items():
            m = re.match(r"^(?:\[(\d+)\])?\.?(.*)$", sk)
            idx, rest = (m.group(1) or "0"), m.group(2)
            items.setdefault(idx, {})[rest or "local"] = v
        for idx, it in sorted(items.items()):
            kind = next((k for k in ("component", "project", "remote", "template", "local") if k in it), "local")
            value = it.get(kind, "")
            if kind == "local" and not value:
                value = it.get("", "")
            inputs = {k.split(".", 1)[1]: v for k, v in it.items() if k.startswith("inputs.")}
            extra = {k: v for k, v in it.items() if k in ("file", "ref") or k.startswith("file[")}
            includes.append({"type": kind, "value": value, "inputs": inputs, "extra": extra, "file": fr,
                             "line": line_of.get("include", 1)})
            if kind == "local" and value:
                pat = os.path.join(repo_root, value.lstrip("/"))
                if "*" in pat:
                    import glob
                    queue += sorted(glob.glob(pat, recursive=True))
                else:
                    queue.append(pat)
        if "stages" in groups:
            st = groups["stages"]
            vals = [v for k, v in sorted(st.items(), key=lambda kv: int(re.sub(r"\D", "", kv[0]) or 0)) if k]
            if not vals and "" in st:
                vals = flow_list(st[""])
            stages += [s for s in vals if s not in stages]
        for k, v in groups.get("variables", {}).items():
            name = k.split(".")[0]
            if k.endswith(".description"):
                continue
            variables[name] = v
        for name, sub in groups.items():
            if name in CI_RESERVED:
                continue
            raw_jobs[name] = {"keys": sub, "file": fr, "line": line_of.get(name, 1)}
    # resolve <<: *anchor and extends
    def resolved(name, depth=0):
        j = raw_jobs.get(name)
        if not j or depth > 5:
            return {}
        out = {}
        merge = j["keys"].get("<<", "")
        for a in re.findall(r"\*([\w-]+)", merge):
            out.update(resolved(anchors.get(a, a), depth + 1))
        ext = [v for k, v in j["keys"].items() if k == "extends" or re.match(r"extends\[\d+\]$", k)]
        for e in ext:
            for t in flow_list(e):
                out.update(resolved(t, depth + 1))
        out.update({k: v for k, v in j["keys"].items() if k != "<<"})
        return out
    if not stages:
        stages = list(DEFAULT_STAGES)
    jobs = []
    for name, j in raw_jobs.items():
        if name.startswith("."):
            continue
        k = resolved(name)
        def lst(prefix):
            vals = [v for kk, v in k.items() if re.fullmatch(re.escape(prefix) + r"(\[\d+\])?(\.job)?", kk)]
            out = []
            for v in vals:
                out += flow_list(v)
            return out
        rules = []
        for kk, v in sorted(k.items()):
            m = re.match(r"rules\[(\d+)\]\.(\w+)", kk)
            if m:
                while len(rules) <= int(m.group(1)):
                    rules.append({})
                rules[int(m.group(1))][m.group(2)] = v
        env_name = k.get("environment.name") or k.get("environment", "")
        when = k.get("when", "")
        manual = when == "manual" or any(r.get("when") == "manual" for r in rules)
        stage = k.get("stage", "test")
        env = env_of_name(env_name) if env_name else None
        env = env or env_from_name(name) or env_from_name(stage)
        jobs.append({
            "name": name, "stage": stage, "file": j["file"], "line": j["line"],
            "image": k.get("image") or k.get("image.name", ""),
            "script": [v for kk, v in sorted(k.items(), key=lambda kv: kv[0]) if re.fullmatch(r"(before_script|script|after_script)(\[\d+\])?", kk)],
            "needs": lst("needs"), "dependencies": lst("dependencies"), "extends": lst("extends"),
            "when": when, "manual": manual, "rules": rules,
            "only": lst("only"), "except": lst("except"),
            "environment": {"name": env_name, "url": k.get("environment.url", ""), "action": k.get("environment.action", "")},
            "env": env, "trigger": k.get("trigger") or k.get("trigger.project") or k.get("trigger.include", ""),
            "variables": {kk.split(".", 1)[1].split(".")[0]: v for kk, v in k.items() if kk.startswith("variables.")
                          and not kk.endswith(".description")},
            "artifacts": lst("artifacts.paths"), "tags": lst("tags"),
            "allow_failure": k.get("allow_failure", ""),
        })
    for j in jobs:
        if j["stage"] not in stages:
            stages.append(j["stage"])
    local_names = {j["name"] for j in jobs}
    external_needs = {}
    for j in jobs:
        for n in j["needs"] + j["dependencies"]:
            if n not in local_names:
                external_needs.setdefault(n, []).append(j["name"])
    remote = [i for i in includes if i["type"] != "local"]
    stage_list = []
    for s in stages:
        sj = [j["name"] for j in jobs if j["stage"] == s]
        stage_list.append({"name": s, "env": env_from_name(s), "jobs": sj,
                           "external": not sj and bool(remote)})
    envs = {}
    for s in stage_list:
        if s["env"]:
            envs.setdefault(s["env"], {"stages": [], "jobs": [], "external_jobs": [], "urls": [], "manual": False})["stages"].append(s["name"])
    for j in jobs:
        if j["env"]:
            e = envs.setdefault(j["env"], {"stages": [], "jobs": [], "external_jobs": [], "urls": [], "manual": False})
            e["jobs"].append(j["name"])
            e["manual"] = e["manual"] or j["manual"]
            if j["environment"]["url"]:
                e["urls"].append(j["environment"]["url"])
            for vk, vv in j["variables"].items():
                if re.search(r"(URL|URI|HOST|DOMAIN|ENDPOINT)", vk) and re.search(r"://|\.", vv):
                    e["urls"].append(f"{vk}={vv}")
    for n in external_needs:
        e = env_from_name(n)
        if e:
            envs.setdefault(e, {"stages": [], "jobs": [], "external_jobs": [], "urls": [], "manual": False})["external_jobs"].append(n)
    return {"files": [rel(proot, f) for f in files], "stages": stage_list, "jobs": jobs, "includes": includes,
            "variables": variables, "external_needs": external_needs, "envs": envs, "root": rel(proot, repo_root)}


def pipeline_family(p, module):
    """Pipeline variables as an environment comparison (global vars = default column)."""
    raw = {"default": {}}
    files = [{"path": f, "env": "pipeline"} for f in p["files"]]
    for k, v in p["variables"].items():
        raw["default"][k] = v
    for inc in p["includes"]:
        if inc["inputs"]:
            short = re.sub(r"@.*$", "", inc["value"].split("/")[-1])
            for k, v in inc["inputs"].items():
                raw["default"][f"include {short} · input {k}"] = v
    for j in p["jobs"]:
        if not j["env"]:
            continue
        d = raw.setdefault(j["env"], {})
        for k, v in j["variables"].items():
            d[k] = v
        if j["environment"]["url"]:
            d[f"deploy URL ({j['name']})"] = j["environment"]["url"]
    if not any(raw.values()):
        return None
    if not raw["default"]:
        del raw["default"]
    envs = sorted(raw, key=env_rank)
    keys = []
    for e in envs:
        for k in raw[e]:
            if k not in keys:
                keys.append(k)
    base = raw.get("default", {})
    vals = {e: {k: ({"v": mask_value(k, raw[e][k]), "own": True} if k in raw[e] else
                    {"v": mask_value(k, base[k]), "own": False}) for k in keys if k in raw[e] or (k in base and e != "default")}
            for e in envs}
    return {"family": f"{p['root'] if p['root'] != '.' else ''}/.gitlab-ci.yml (pipeline variables)".lstrip("/"),
            "module": module, "files": files, "envs": envs, "keys": keys, "values": vals,
            "tags": {k: classify_value(k, next((raw[e][k] for e in envs if k in raw[e]), "")) for k in keys}}


def analyze_docker(d, proot):
    out = []
    for path in walk(d, None):
        b = os.path.basename(path)
        if not re.match(r"^(Dockerfile|Containerfile)(\..+)?$|.+\.Dockerfile$", b):
            continue
        r = rel(proot, path)
        if r.count("/") > 3:
            continue
        info = {"file": r, "stages": [], "expose": [], "env": [], "args": [], "cmd": "", "entrypoint": "", "workdir": ""}
        text = read(path)
        joined = re.sub(r"\\\n", " ", text)
        for i, line in enumerate(text.splitlines(), 1):
            s = line.strip()
            m = re.match(r"(?i)^FROM\s+(\S+)(?:\s+AS\s+(\S+))?", s)
            if m:
                info["stages"].append({"image": m.group(1), "name": m.group(2) or "", "line": i})
            m = re.match(r"(?i)^EXPOSE\s+(.+)", s)
            if m:
                info["expose"] += m.group(1).split()
            m = re.match(r"(?i)^(ENV|ARG)\s+(\w+)(?:\s*=\s*|\s+)?(.*)$", s)
            if m:
                info["env" if m.group(1).upper() == "ENV" else "args"].append(
                    {"name": m.group(2), "value": mask_value(m.group(2), m.group(3).strip().strip('"')), "line": i})
            m = re.match(r"(?i)^(CMD|ENTRYPOINT|WORKDIR)\s+(.+)", s)
            if m:
                info[m.group(1).lower()] = m.group(2)
        out.append(info)
    return out


def script_env_family(d, proot, module):
    """Env vars set in package.json scripts, package config and dev-server/proxy configs."""
    raw, files = {}, []
    pkg_path = os.path.join(d, "package.json")
    pkg = load_json(pkg_path) if os.path.isfile(pkg_path) else {}
    if not isinstance(pkg, dict):
        pkg = {}
    for name, cmd in (pkg.get("scripts") or {}).items():
        env = env_from_name(name) or "default"
        for m in re.finditer(r"(?:^|[\s;&(])([A-Z][A-Z0-9_]{1,})=(\"[^\"]*\"|'[^']*'|[^\s;&]+)", cmd):
            raw.setdefault(env, {})[f"npm run {name} · {m.group(1)}"] = m.group(2).strip("\"'")
        for m in re.finditer(r"--(target|port|mode|base-?href|env(?:\.\w+)?|configuration|api|host)[= ](\S+)", cmd):
            raw.setdefault(env, {})[f"npm run {name} · --{m.group(1)}"] = m.group(2)
    for k, v in flatten_json(pkg.get("config") or {}).items():
        raw.setdefault("default", {})[f"package.json config.{k}"] = v
    if raw:
        files.append({"path": rel(proot, pkg_path), "env": "scripts"})
    before = sum(len(v) for v in raw.values())
    # Makefile (any ecosystem): top-level variables and env vars / flags set inside targets
    for mk in ("Makefile", "makefile", "GNUmakefile"):
        mp = os.path.join(d, mk)
        if not os.path.isfile(mp):
            continue
        target = None
        for line in read(mp).splitlines():
            if re.match(r"^\s*#", line):
                continue
            tm = re.match(r"^([\w./-]+)\s*:(?!=)", line)
            if tm and not line.startswith("\t"):
                target = tm.group(1)
                continue
            vm = re.match(r"^([A-Za-z_][\w]*)\s*(\?=|:=|=|\+=)\s*(.*)$", line)
            if vm and not line.startswith("\t"):
                raw.setdefault("default", {})[f"Makefile · {vm.group(1)}"] = vm.group(3).strip()
                target = None
                continue
            if line.startswith("\t") and target:
                env = env_from_name(target) or "default"
                for m in re.finditer(r"(?:^|[\s;&(])([A-Z][A-Z0-9_]{1,})=(\"[^\"]*\"|'[^']*'|[^\s;&]+)", line):
                    raw.setdefault(env, {})[f"make {target} · {m.group(1)}"] = m.group(2).strip("\"'")
                for m in re.finditer(r"(-var-file[= ]\S+|-var[= ]['\"]?[\w.-]+=[^'\"\s]+|--?spring\.profiles\.active=\S+|"
                                     r"-D[\w.]+=\S+|-X\s+[\w./]+=\S+|--(?:env|profile|target|port)[= ]\S+|-chdir=\S+|workspace (?:select|new) \S+)", line):
                    k, _, v = m.group(1).replace(" ", "=", 1).partition("=")
                    raw.setdefault(env, {})[f"make {target} · {k}"] = v.strip("'\"")
        files.append({"path": rel(proot, mp), "env": "Makefile"})
    # Gradle: bootRun / test environment, system properties, JVM args, program args
    for gf in ("build.gradle", "build.gradle.kts"):
        gp = os.path.join(d, gf)
        if not os.path.isfile(gp):
            continue
        text = strip_comments(read(gp), "kt")
        for bm in re.finditer(r"\b(bootRun|test|run|bootTestRun|tasks\.named\([\"'](\w+)[\"']\))\s*(?:\([^)]*\))?\s*\{", text):
            task = bm.group(2) or bm.group(1)
            body = text[bm.end():match_close(mask_strings(text, "kt"), bm.end() - 1)]
            for m in re.finditer(r"environment\s*\(?\s*[\"']([^\"']+)[\"']\s*,\s*[\"']([^\"']*)[\"']", body):
                raw.setdefault("default", {})[f"gradle {task} · env {m.group(1)}"] = m.group(2)
            for m in re.finditer(r"systemProperty\s*\(?\s*[\"']([^\"']+)[\"']\s*,\s*[\"']([^\"']*)[\"']", body):
                raw.setdefault("default", {})[f"gradle {task} · -D{m.group(1)}"] = m.group(2)
            for m in re.finditer(r"[\"'](-D[\w.-]+|--[\w.-]+)=([^\"']*)[\"']", body):
                raw.setdefault("default", {})[f"gradle {task} · {m.group(1)}"] = m.group(2)
        files.append({"path": rel(proot, gp), "env": "gradle"})
    # Maven: profiles (often one per environment) and plugin JVM arguments
    pom = os.path.join(d, "pom.xml")
    if os.path.isfile(pom):
        text = read(pom)
        for pm in re.finditer(r"<profile>(.*?)</profile>", text, re.S):
            body = pm.group(1)
            pid = re.search(r"<id>\s*([^<]+)</id>", body)
            if not pid:
                continue
            env = env_of_name(pid.group(1)) or pid.group(1).strip()
            props = re.search(r"<properties>(.*?)</properties>", body, re.S)
            for m in re.finditer(r"<([\w.-]+)>([^<]*)</\1>", props.group(1) if props else ""):
                raw.setdefault(env, {})[f"maven profile · {m.group(1)}"] = m.group(2).strip()
            if "activeByDefault>true" in body.replace(" ", ""):
                raw.setdefault(env, {})["maven profile · active by default"] = "true"
        for m in re.finditer(r"<(jvmArguments|profiles|arguments)>(.*?)</\1>", text, re.S):
            raw.setdefault("default", {})[f"spring-boot-maven-plugin · {m.group(1)}"] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(2))).strip()
        files.append({"path": rel(proot, pom), "env": "maven"})
    if sum(len(v) for v in raw.values()) == before:
        files = [f for f in files if f["env"] not in ("Makefile", "gradle", "maven")]
    for path in walk(d, (".js", ".cjs", ".mjs", ".ts", ".json")):
        b = os.path.basename(path)
        if not re.match(r"^(webpack.*|vite\.config.*|setupProxy.*|craco\.config.*|next\.config.*|vue\.config.*|"
                        r"proxy\.conf.*|proxy.*\.(js|json)|rsbuild\.config.*|\.?umirc.*)$", b):
            continue
        r = rel(proot, path)
        if rel(d, path).count("/") > 1:
            continue
        text = read(path)
        env = env_from_name(b) or "default"
        found = False
        for m in re.finditer(r"[\"']([^\"']+)[\"']\s*:\s*\{[^{}]*?target\s*:\s*[\"']([^\"']+)", text):
            raw.setdefault(env, {})[f"{b} · proxy {m.group(1)}"] = m.group(2)
            found = True
        if not found:
            for m in re.finditer(r"target\s*:\s*[\"'](https?://[^\"']+)", text):
                raw.setdefault(env, {})[f"{b} · proxy target"] = m.group(1)
                found = True
        pm = re.search(r"\bport\s*:\s*(\d{2,5})", text)
        if pm:
            raw.setdefault(env, {})[f"{b} · dev server port"] = pm.group(1)
            found = True
        for m in re.finditer(r"[\"'](process\.env\.\w+|import\.meta\.env\.\w+)[\"']\s*:", text):
            raw.setdefault(env, {})[f"{b} · defines {m.group(1)}"] = "(set at build time)"
            found = True
        if found:
            files.append({"path": r, "env": env})
    if not raw:
        return None
    envs = sorted(raw, key=env_rank)
    keys = []
    for e in envs:
        for k in raw[e]:
            if k not in keys:
                keys.append(k)
    vals = {e: {k: {"v": mask_value(k, raw[e][k]), "own": True} for k in keys if k in raw[e]} for e in envs}
    return {"family": f"{rel(proot, d) if rel(proot, d) != '.' else ''}/build and run settings (scripts, Makefile, Gradle/Maven, dev server)".lstrip("/"),
            "module": module, "files": files, "envs": envs, "keys": keys, "values": vals,
            "tags": {k: classify_value(k.split(" · ")[-1], next((raw[e][k] for e in envs if k in raw[e]), "")) or
                     ("url" if any("://" in str(raw[e].get(k, "")) for e in envs) else "") for k in keys}}


# ==========================================================================
# "How to run it": commands per ecosystem, explained in plain words
# ==========================================================================

CMD_RULES = [
    (r"start-server-and-test", "Starts the app, waits until it answers, then runs the tests against it"),
    (r"\bcypress\s+open\b", "Opens the Cypress window to run end-to-end tests by hand in a visible browser"),
    (r"\bcypress\s+run\b|cypress-parallel", "Runs the Cypress end-to-end tests without a window (the way CI runs them)"),
    (r"\bcypress\s+verify\b", "Checks that Cypress is installed and can start"),
    (r"\bcypress\s+info\b", "Prints Cypress details: version, browsers found, settings"),
    (r"\b(jest|vitest|react-scripts\s+test|mocha|karma|ava)\b", "Runs the unit tests"),
    (r"\b(playwright\s+test)\b", "Runs the Playwright end-to-end tests"),
    (r"(webpack\s+serve|webpack-dev-server|react-scripts\s+start|next\s+dev|ng\s+serve|\bvite(\s+dev)?(\s+--|\s*$))",
     "Starts the local development server; the page reloads when you save a file"),
    (r"(\bwebpack\b|vite\s+build|react-scripts\s+build|next\s+build|ng\s+build|rollup|parcel\s+build)",
     "Builds the app for deployment (bundled files, usually in dist/ or build/)"),
    (r"\bnext\s+start\b", "Runs the already-built Next.js app"),
    (r"\beslint\b.*--fix", "Checks the code for style problems and common mistakes, and fixes what it can"),
    (r"\beslint\b|\btslint\b|stylelint", "Checks the code for style problems and common mistakes (lint)"),
    (r"\bprettier\b", "Formats the code"),
    (r"\btsc\b", "Type-checks / compiles the TypeScript code"),
    (r"\bhusky\b", "Installs the git hooks (checks that run before commit or push)"),
    (r"lint-staged", "Lints only the files you are about to commit"),
    (r"(npm-run-all|run-[ps]\b|concurrently)", "Runs several of the other scripts together"),
    (r"(http-server|\bserve\s)", "Serves the built files locally"),
    (r"\b(rimraf|rm\s+-rf)\b", "Deletes old build output (clean)"),
    (r"\bdocker\s+compose\s+up|docker-compose\s+up", "Starts the containers defined in docker-compose"),
    (r"\bdocker\s+build\b", "Builds the Docker image"),
    (r"\bdocker\s+push\b", "Pushes the Docker image to the registry"),
    (r"\bkubectl\s+apply\b", "Deploys manifests to Kubernetes"),
    (r"\bhelm\s+(upgrade|install)\b", "Deploys the Helm chart"),
    (r"\bgo\s+run\b", "Runs the Go program"),
    (r"\bgo\s+build\b", "Builds the Go binary"),
    (r"\bgo\s+test\b", "Runs the Go tests"),
    (r"\bgo\s+vet\b|golangci-lint|staticcheck", "Checks the Go code for problems (lint)"),
    (r"\bgo\s+generate\b|mockgen|\bsqlc\b|protoc", "Generates code (mocks, SQL or protobuf bindings)"),
    (r"\bswag\s+init\b", "Generates the Swagger/OpenAPI docs"),
    (r"terraform\b.*\binit\b", "Prepares the stack: downloads providers and modules, connects to the state backend"),
    (r"terraform\b.*\bplan\b", "Shows what would change in the cloud, without changing anything"),
    (r"terraform\b.*\bapply\b", "Makes the changes in the cloud"),
    (r"terraform\b.*\bdestroy\b", "Deletes everything this stack created"),
    (r"terraform\b.*\b(fmt|validate)\b", "Formats / validates the Terraform files"),
    (r"terraform\b.*\bworkspace\s+select\b", "Switches to another Terraform workspace (environment)"),
    (r"(gradlew|gradle)\b.*\bbootRun\b|spring-boot:run", "Starts the Spring Boot app locally"),
    (r"(gradlew|gradle)\b.*\b(bootJar|assemble)\b|mvn\b.*\bpackage\b", "Builds the runnable jar"),
    (r"(gradlew|gradle)\b.*\bbuild\b|mvn\b.*\b(verify|install)\b", "Compiles, runs the tests and builds the jar"),
    (r"(gradlew|gradle)\b.*\btest\b|mvn\b.*\btest\b", "Runs the tests"),
    (r"\bnpm\s+(ci|install)\b|\byarn(\s+install)?\s*$", "Installs the dependencies"),
    (r"\bnode\s+(\S+\.m?[jt]s)", "Runs a Node script"),
    (r"^\s*echo\b", "Prints a message"),
]


def explain_cmd(cmd):
    parts = [x for x in re.split(r"\s*(?:&&|;|\|\||\n)\s*", cmd.strip()) if x.strip()]
    if len(parts) > 1:
        steps = []
        for part in parts:
            e = _explain_one(part)
            if e != "Custom command: see what it runs" and e not in steps:
                steps.append(e)
        if len(steps) > 1:
            return "Several steps: " + "; then ".join(x[0].lower() + x[1:] for x in steps)
        if steps:
            return steps[0]
    return _explain_one(cmd)


def _explain_one(cmd):
    what = ""
    for rx, text in CMD_RULES:
        if re.search(rx, cmd):
            what = text
            break
    nm = re.search(r"\bnode\s+(\S+\.m?[jt]s)", cmd)
    if what == "Runs a Node script" and nm:
        what = f"Runs the Node script {nm.group(1)}"
    chained = re.findall(r"(?:npm run|yarn|pnpm run)\s+([\w:.-]+)", cmd)
    if not what and chained:
        what = "Runs these other scripts: " + ", ".join(chained)
    envs = re.findall(r"(?:^|[\s;&(])([A-Z][A-Z0-9_]{1,})=([^\s;&]+)", cmd)
    if envs:
        what = (what or "Runs a command") + " with " + ", ".join(f"{k}={mask_value(k, v)}" for k, v in envs[:4])
    return what or "Custom command: see what it runs"


def _line_in(text, needle):
    i = text.find(needle)
    return text.count("\n", 0, i) + 1 if i >= 0 else 1


def shell_scripts(d, proot):
    out = []
    for path in walk(d, (".sh", ".ps1", ".bat", ".cmd")):
        r = rel(d, path)
        if r.count("/") > 2:
            continue
        text = read(path, 200_000)
        desc = ""
        for line in text.splitlines()[:15]:
            m = re.match(r"^\s*(?:#|::|REM\s|//)\s*(?!!)(.{8,})$", line, re.I)
            if m and not re.match(r"(?i)(usage|set |shellcheck|-\*-)", m.group(1)):
                desc = m.group(1).strip()
                break
        if not desc:
            desc = explain_cmd(text[:2000])
            desc = desc if desc != "Custom command: see what it runs" else "Shell script (no description comment)"
        run = ("./" if path.endswith(".sh") else ".\\\\") + r.replace("/", "\\\\" if not path.endswith(".sh") else "/")
        out.append({"cmd": run, "runs": "", "what": desc, "source": f"{rel(proot, path)}:1", "kind": "script"})
    return out


def makefile_cmds(d, proot):
    out = []
    for mk in ("Makefile", "makefile", "GNUmakefile"):
        p = os.path.join(d, mk)
        if not os.path.isfile(p):
            continue
        lines = read(p).splitlines()
        i = 0
        while i < len(lines):
            m = re.match(r"^([\w./-]+)\s*:(?!=)([^\n]*)$", lines[i])
            if m and not lines[i].startswith("\t") and m.group(1) not in (".PHONY", ".DEFAULT_GOAL"):
                name, deps = m.group(1), m.group(2).split("#")[0].strip()
                comment = ""
                if i > 0 and lines[i - 1].lstrip().startswith("#"):
                    comment = lines[i - 1].lstrip("# ").strip()
                inline = re.search(r"##\s*(.+)$", lines[i])
                comment = (inline.group(1).strip() if inline else comment)
                recipe = []
                j = i + 1
                while j < len(lines) and (lines[j].startswith("\t") or not lines[j].strip()):
                    if lines[j].strip():
                        recipe.append(lines[j].strip().lstrip("@-"))
                    j += 1
                runs = " && ".join(recipe) or (f"(runs targets: {deps})" if deps else "")
                what = comment or (explain_cmd("\n".join(recipe)) if recipe else (f"Runs the targets {deps}" if deps else "Does nothing by itself"))
                out.append({"cmd": f"make {name}", "runs": runs, "what": what, "source": f"{rel(proot, p)}:{i + 1}", "kind": "make"})
                i = j
                continue
            i += 1
    return out


def commands_for(kind, d, proot, analyzer=None):
    """Commands a developer can run, with what each one does and where it is defined."""
    out = []
    if kind == "react":
        p = os.path.join(d, "package.json")
        text = read(p)
        pkg = load_json(p)
        scripts = pkg.get("scripts") or {} if isinstance(pkg, dict) else {}
        for name, cmd in scripts.items():
            run = "npm start" if name == "start" else "npm test" if name == "test" else f"npm run {name}"
            what = explain_cmd(cmd)
            if name == "prepare":
                what = "Runs automatically after npm install. " + what
            elif name in ("precommit", "pre-commit", "prepush", "pre-push", "commitmsg"):
                what = f"Git hook: runs before every {'push' if 'push' in name else 'commit'}. " + what
            elif re.match(r"^(pre|post)(.+)$", name) and re.match(r"^(pre|post)(.+)$", name).group(2) in scripts:
                pp, base = re.match(r"^(pre|post)(.+)$", name).groups()
                what = f"Runs automatically {'before' if pp == 'pre' else 'after'} npm run {base}. " + what
            out.append({"cmd": run, "runs": cmd, "what": what, "source": f"{rel(proot, p)}:{_line_in(text, json.dumps(name) + ':')}",
                        "kind": "npm"})
    elif kind == "spring":
        gradle = next((f for f in ("build.gradle", "build.gradle.kts") if os.path.isfile(os.path.join(d, f))), None)
        res = os.path.join(d, "src", "main", "resources")
        profiles = sorted({m.group(1) for f in (os.listdir(res) if os.path.isdir(res) else [])
                           for m in [re.match(r"application-([\w-]+)\.(ya?ml|properties)$", f)] if m}, key=env_rank)
        if gradle:
            gp = os.path.join(d, gradle)
            text = read(gp)
            src = f"{rel(proot, gp)}:1"
            wrapper = "./gradlew" if os.path.exists(os.path.join(d, "gradlew")) else "gradle"
            out += [{"cmd": f"{wrapper} bootRun", "runs": "", "what": "Starts the Spring Boot app locally (default profile)", "source": src, "kind": "gradle"},
                    {"cmd": f"{wrapper} test", "runs": "", "what": "Runs the tests", "source": src, "kind": "gradle"},
                    {"cmd": f"{wrapper} build", "runs": "", "what": "Compiles, runs the tests and builds the jar in build/libs/", "source": src, "kind": "gradle"},
                    {"cmd": f"{wrapper} dependencies --configuration runtimeClasspath", "runs": "", "what": "Shows the full dependency tree (useful for vulnerabilities)", "source": src, "kind": "gradle"}]
            for pr in profiles:
                out.append({"cmd": f"{wrapper} bootRun --args='--spring.profiles.active={pr}'", "runs": "",
                            "what": f"Starts the app locally with the {pr} settings (application-{pr} file)", "source": f"{rel(proot, res)}/application-{pr}.*", "kind": "gradle"})
            for m in re.finditer(r"(?:tasks\.register\s*\(\s*[\"'](\w+)[\"']|^\s*task\s+(\w+))", text, re.M):
                name = m.group(1) or m.group(2)
                body = text[m.end():m.end() + 600]
                dm = re.search(r"description\s*=?\s*[\"']([^\"']+)", body)
                out.append({"cmd": f"{wrapper} {name}", "runs": "", "what": dm.group(1) if dm else "Custom Gradle task (no description set)",
                            "source": f"{rel(proot, gp)}:{text.count(chr(10), 0, m.start()) + 1}", "kind": "gradle"})
        if os.path.isfile(os.path.join(d, "pom.xml")):
            pp = os.path.join(d, "pom.xml")
            text = read(pp)
            mvn = "./mvnw" if os.path.exists(os.path.join(d, "mvnw")) else "mvn"
            src = f"{rel(proot, pp)}:1"
            out += [{"cmd": f"{mvn} spring-boot:run", "runs": "", "what": "Starts the Spring Boot app locally", "source": src, "kind": "maven"},
                    {"cmd": f"{mvn} test", "runs": "", "what": "Runs the tests", "source": src, "kind": "maven"},
                    {"cmd": f"{mvn} verify", "runs": "", "what": "Compiles, tests and packages the jar in target/", "source": src, "kind": "maven"},
                    {"cmd": f"{mvn} dependency:tree", "runs": "", "what": "Shows the full dependency tree", "source": src, "kind": "maven"}]
            for m in re.finditer(r"<profile>\s*<id>\s*([^<]+)</id>", text):
                out.append({"cmd": f"{mvn} -P{m.group(1).strip()} spring-boot:run", "runs": "",
                            "what": f"Runs with the Maven profile {m.group(1).strip()}", "source": f"{rel(proot, pp)}:{text.count(chr(10), 0, m.start()) + 1}", "kind": "maven"})
            for pr in profiles:
                out.append({"cmd": f"{mvn} spring-boot:run -Dspring-boot.run.profiles={pr}", "runs": "",
                            "what": f"Starts the app locally with the {pr} settings", "source": f"{rel(proot, res)}/application-{pr}.*", "kind": "maven"})
    elif kind == "go":
        mains = []
        for path in walk(d, (".go",)):
            if path.endswith("_test.go"):
                continue
            t = read(path, 400_000)
            if re.search(r"^package\s+main\b", t, re.M) and re.search(r"^func\s+main\s*\(", t, re.M):
                rd = rel(d, os.path.dirname(path))
                if rd not in [x[0] for x in mains]:
                    mains.append((rd, rel(proot, path), t.count("\n", 0, re.search(r"^func\s+main", t, re.M).start()) + 1))
        for rd, fp, ln in mains:
            target = "." if rd == "." else "./" + rd
            out.append({"cmd": f"go run {target}", "runs": "", "what": f"Starts the program in {rd if rd != '.' else 'the repo root'}", "source": f"{fp}:{ln}", "kind": "go"})
        gm = rel(proot, os.path.join(d, "go.mod"))
        out += [{"cmd": "go test ./...", "runs": "", "what": "Runs all the tests", "source": f"{gm}:1", "kind": "go"},
                {"cmd": "go build ./...", "runs": "", "what": "Compiles everything (checks that it builds)", "source": f"{gm}:1", "kind": "go"},
                {"cmd": "go mod tidy", "runs": "", "what": "Cleans go.mod/go.sum after dependency changes", "source": f"{gm}:1", "kind": "go"}]
    elif kind == "terraform" and analyzer:
        for st in sorted(analyzer.stacks.values(), key=lambda s: s["rel"]):
            if not st["root"]:
                continue
            chdir = rel(d, st["dir"])
            cd = f"terraform -chdir={chdir}" if chdir != "." else "terraform"
            src = f"{st['files'][0]}:1" if st["files"] else st["rel"]
            backends = [os.path.basename(p) for p in st["tfvars"] if p.endswith((".hcl", ".tfbackend"))]
            varfiles = [os.path.basename(p) for p in st["tfvars"] if p.endswith((".tfvars", ".tfvars.json"))
                        and os.path.basename(p) != "terraform.tfvars" and not p.endswith(".auto.tfvars")]
            if backends:
                for b in backends:
                    out.append({"cmd": f"{cd} init -backend-config={b}", "runs": "", "what": explain_cmd("terraform init") + f" ({env_from_name(b) or b} state)", "source": src, "kind": "terraform"})
            else:
                out.append({"cmd": f"{cd} init", "runs": "", "what": explain_cmd("terraform init"), "source": src, "kind": "terraform"})
            for v in varfiles or [None]:
                flag = f" -var-file={v}" if v else ""
                envn = env_from_name(v) if v else env_from_name(st["rel"])
                tag = f" for {envn}" if envn else ""
                out.append({"cmd": f"{cd} plan{flag}", "runs": "", "what": explain_cmd("terraform plan") + tag, "source": src, "kind": "terraform"})
                out.append({"cmd": f"{cd} apply{flag}", "runs": "", "what": explain_cmd("terraform apply") + tag + " (asks for confirmation)", "source": src, "kind": "terraform"})
    out += makefile_cmds(d, proot)
    out += shell_scripts(d, proot)
    return out


# ==========================================================================
# Project detection, environments, dependencies, facts
# ==========================================================================

def load_json(path):
    try:
        return json.loads(read(path) or "{}")
    except ValueError:
        return {}


def find_modules(root):
    mods = []
    tf_found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".")]
        r = rel(root, dirpath)
        if r != "." and (is_test_dir(r) or r.count("/") >= 4):
            dirnames[:] = []
            continue
        fs = set(filenames)
        if "go.mod" in fs:
            mods.append(("go", dirpath))
        if fs & {"build.gradle", "build.gradle.kts", "pom.xml"} and any(
                os.path.isdir(os.path.join(dirpath, "src", "main", x)) for x in ("java", "kotlin")):
            mods.append(("spring", dirpath))
        if any(f.endswith(".tf") for f in fs):
            tf_found.append(dirpath)
        if "package.json" in fs:
            pkg = load_json(os.path.join(dirpath, "package.json"))
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            if any(k in deps for k in ("react", "next", "react-dom")):
                mods.append(("react", dirpath))
    if tf_found:
        common = os.path.commonpath(tf_found)
        # one level up when all stacks sit in a single folder named like infra/terraform
        mods.append(("terraform", common if len(tf_found) > 1 else tf_found[0]))
    return mods


def module_name(kind, d):
    if kind == "terraform":
        b = os.path.basename(os.path.abspath(d))
        return b if b.lower() not in ("terraform", "infra", "infrastructure", "tf", "iac") else f"{os.path.basename(os.path.dirname(os.path.abspath(d)))}/{b}"
    if kind == "react":
        return load_json(os.path.join(d, "package.json")).get("name") or os.path.basename(d)
    if kind == "go":
        m = re.search(r"^module\s+(\S+)", read(os.path.join(d, "go.mod")), re.M)
        return m.group(1).split("/")[-1] if m else os.path.basename(d)
    for f in ("settings.gradle", "settings.gradle.kts"):
        m = re.search(r"rootProject\.name\s*=\s*['\"]([^'\"]+)", read(os.path.join(d, f)))
        if m:
            return m.group(1)
    m = re.search(r"<artifactId>([^<]+)</artifactId>", re.sub(r"<parent>.*?</parent>", "", read(os.path.join(d, "pom.xml")), flags=re.S))
    return m.group(1) if m else os.path.basename(os.path.abspath(d))


def readme_summary(d):
    for name in ("README.md", "readme.md", "README.MD", "README", "README.txt", "Readme.md"):
        text = read(os.path.join(d, name))
        if not text:
            continue
        paras = re.split(r"\n\s*\n", text)
        out = []
        for p in paras:
            p = p.strip()
            if not p or p.startswith(("#", "![", "[![", "```", "<", "|", "---", "===")) or re.match(r"^[=-]+$", p):
                continue
            p = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", p)
            p = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", p)
            p = re.sub(r"[*_`]{1,3}", "", p)
            p = re.sub(r"\s+", " ", p).strip()
            if re.search(r"(?i)^(be sure to|make sure to|see also|for more info|check out|this project was (bootstrapped|generated)|"
                         r"getting started|table of contents|todo)\b|go/\w+.*go/\w+", p):
                continue
            if len(p) > 25:
                out.append(p)
            if sum(len(x) for x in out) > 350:
                break
        return " ".join(out)[:600]
    return ""


def deps_and_stack(kind, d):
    deps, stack, facts = [], [], {}
    if kind == "react":
        pkg = load_json(os.path.join(d, "package.json"))
        for scope, key in (("runtime", "dependencies"), ("dev", "devDependencies")):
            for n, v in (pkg.get(key) or {}).items():
                deps.append({"name": n, "version": v, "scope": scope})
        names = {x["name"]: x["version"] for x in deps}
        for lib, label in (("next", "Next.js"), ("react", "React"), ("react-router-dom", "React Router"),
                           ("react-router", "React Router"), ("typescript", "TypeScript"), ("vite", "Vite"),
                           ("react-scripts", "Create React App"), ("webpack", "webpack"),
                           ("@reduxjs/toolkit", "Redux Toolkit"), ("redux", "Redux"),
                           ("@tanstack/react-query", "React Query"), ("react-query", "React Query"),
                           ("axios", "axios"), ("@mui/material", "MUI"), ("tailwindcss", "Tailwind"),
                           ("jest", "Jest"), ("vitest", "Vitest"), ("cypress", "Cypress"),
                           ("@playwright/test", "Playwright"), ("zustand", "Zustand"), ("graphql", "GraphQL"),
                           ("@apollo/client", "Apollo")):
            if lib in names and not any(s.startswith(label) for s in stack):
                stack.append(f"{label} {re.sub(r'^[^0-9]*', '', names[lib])}".strip())
        if pkg.get("proxy"):
            facts["Dev proxy"] = pkg["proxy"]
        if pkg.get("description"):
            facts["_description"] = pkg["description"]
    elif kind == "go":
        text = read(os.path.join(d, "go.mod"))
        gv = re.search(r"^go\s+([\d.]+)", text, re.M)
        if gv:
            stack.append(f"Go {gv.group(1)}")
        for m in re.finditer(r"^\s*(?:require\s+)?([\w./-]+\.[\w./-]+)\s+(v[\w.+-]+)(\s*//\s*indirect)?", text, re.M):
            deps.append({"name": m.group(1), "version": m.group(2), "scope": "indirect" if m.group(3) else "direct"})
        for key, label in (("gin-gonic/gin", "gin"), ("labstack/echo", "echo"), ("go-chi/chi", "chi"),
                           ("gorilla/mux", "gorilla/mux"), ("gofiber/fiber", "fiber"), ("grpc", "gRPC"),
                           ("gorm.io", "GORM"), ("jmoiron/sqlx", "sqlx"), ("jackc/pgx", "pgx (PostgreSQL)"),
                           ("lib/pq", "lib/pq (PostgreSQL)"), ("go-sql-driver/mysql", "MySQL"),
                           ("segmentio/kafka-go", "Kafka"), ("IBM/sarama", "Kafka (sarama)"),
                           ("Shopify/sarama", "Kafka (sarama)"), ("confluent-kafka-go", "Kafka"),
                           ("redis/go-redis", "Redis"), ("spf13/viper", "viper config"),
                           ("aws-sdk-go", "AWS SDK"), ("uber.org/zap", "zap logging"), ("sirupsen/logrus", "logrus")):
            if any(key in x["name"] for x in deps if x["scope"] == "direct") and label not in stack:
                stack.append(label)
    else:
        g = ""
        for f in ("build.gradle", "build.gradle.kts", "pom.xml"):
            g += read(os.path.join(d, f))
        bv = re.search(r"org\.springframework\.boot['\"]?\)?\s*version\s*['\"]([^'\"]+)", g) or \
            re.search(r"<artifactId>spring-boot-starter-parent</artifactId>\s*<version>([^<]+)", g)
        if bv or "spring-boot" in g:
            stack.append("Spring Boot " + (bv.group(1) if bv else ""))
        jv = re.search(r"languageVersion\.(?:of|set)\(\s*(?:JavaLanguageVersion\.of\()?\s*(\d+)", g) or \
            re.search(r"sourceCompatibility\s*=\s*['\"]?(?:JavaVersion\.VERSION_)?([\d_.]+)", g) or \
            re.search(r"<java\.version>([^<]+)", g)
        if jv:
            stack.append("Java " + jv.group(1).replace("_", "."))
        if "kotlin" in g:
            stack.append("Kotlin")
        for m in re.finditer(r"\b(implementation|api|compileOnly|runtimeOnly|testImplementation|annotationProcessor|"
                             r"developmentOnly|testRuntimeOnly|kapt)\s*\(?\s*['\"]([^'\"]+)['\"]", g):
            parts = m.group(2).split(":")
            deps.append({"name": ":".join(parts[:2]), "version": parts[2] if len(parts) > 2 else "(managed)",
                         "scope": m.group(1)})
        for m in re.finditer(r"<dependency>(.*?)</dependency>", g, re.S):
            b = m.group(1)
            gid = re.search(r"<groupId>([^<]+)", b)
            aid = re.search(r"<artifactId>([^<]+)", b)
            ver = re.search(r"<version>([^<]+)", b)
            sc = re.search(r"<scope>([^<]+)", b)
            if gid and aid:
                deps.append({"name": f"{gid.group(1)}:{aid.group(1)}", "version": ver.group(1) if ver else "(managed)",
                             "scope": sc.group(1) if sc else "compile"})
        names = " ".join(x["name"] for x in deps)
        for key, label in (("starter-web", "Spring MVC"), ("webflux", "WebFlux"), ("data-jpa", "JPA"),
                           ("spring-kafka", "Kafka"), ("openfeign", "OpenFeign"), ("security", "Spring Security"),
                           ("oauth2", "OAuth2"), ("actuator", "Actuator"), ("data-redis", "Redis"),
                           ("data-mongodb", "MongoDB"), ("flyway", "Flyway"), ("liquibase", "Liquibase"),
                           ("postgresql", "PostgreSQL"), ("ojdbc", "Oracle"), ("mysql", "MySQL"),
                           ("mssql", "SQL Server"), ("springdoc", "OpenAPI (springdoc)"), ("springfox", "Swagger (springfox)"),
                           ("lombok", "Lombok"), ("mapstruct", "MapStruct"), ("resilience4j", "Resilience4j"),
                           ("amqp", "RabbitMQ"), ("aws", "AWS SDK"), ("batch", "Spring Batch"), ("graphql", "GraphQL")):
            if key in names and label not in stack:
                stack.append(label)
        dm = re.search(r"^\s*description\s*=\s*['\"]([^'\"]+)", g, re.M) or re.search(r"<description>([^<]+)", g)
        if dm:
            facts["_description"] = dm.group(1).strip()
    return deps, stack, facts


def code_env_reads(d):
    out = []
    rx = re.compile(r"(?:System\.getenv|os\.Getenv|os\.LookupEnv|viper\.Get\w*|env\.get)\(\s*\"([A-Za-z_][\w.]*)\"|"
                    r"(?:process\.env|import\.meta\.env)\.([A-Z_][A-Z0-9_]*)")
    for path in walk(d, (".java", ".kt", ".go", ".js", ".jsx", ".ts", ".tsx")):
        text = read(path, 500_000)
        if not text:
            continue
        L = None
        for m in rx.finditer(text):
            L = L or Lines(text)
            out.append({"name": m.group(1) or m.group(2), "file": rel(d, path), "line": L.at(m.start())})
            if len(out) > 400:
                return out
    return out


def parse_ci(root):
    """Environments and deploy URLs from .gitlab-ci.yml (+ local includes)."""
    files = [os.path.join(root, ".gitlab-ci.yml")]
    gl = os.path.join(root, ".gitlab")
    if os.path.isdir(gl):
        files += [p for p in walk(gl, (".yml", ".yaml"), skip_tests=False)]
    main = read(files[0])
    for inc in re.findall(r"local:\s*['\"]?([^'\"\s]+)", main):
        files.append(os.path.join(root, inc.lstrip("/")))
    jobs, variables, envs = {}, {}, []
    for path in dict.fromkeys(files):
        text = read(path)
        if not text:
            continue
        for doc in parse_yaml(text):
            for k, v in doc.items():
                job, _, rest = k.partition(".")
                if job == "variables":
                    variables[rest] = v
                    continue
                if job in ("stages", "include", "default", "workflow", "image", "services", "cache", "before_script", "after_script"):
                    continue
                jobs.setdefault(job, {})[rest] = v
    def lookup(job, key, depth=0):
        j = jobs.get(job, {})
        if key in j:
            return j[key]
        if depth < 3:
            ext = [v for k, v in j.items() if k == "extends" or k.startswith("extends[")]
            for e in ext:
                r = lookup(e, key, depth + 1)
                if r:
                    return r
        return None
    for job in jobs:
        if job.startswith("."):
            continue
        name = lookup(job, "environment.name") or lookup(job, "environment")
        if not name:
            continue
        url = lookup(job, "environment.url") or ""
        jv = {k.split(".", 1)[1]: v for k, v in jobs[job].items() if k.startswith("variables.")}
        envs.append({"job": job, "name": name, "env": env_of_name(name) or name.split("/")[0],
                     "url": url, "when": jobs[job].get("when", ""), "variables": jv,
                     "file": rel(root, files[0])})
    return envs, variables


def build_environments(root, modules):
    """Collect config files, group into families, compute effective values per environment."""
    mod_dirs = sorted(((m["dir"], m["name"]) for m in modules), key=lambda x: -len(x[0]))
    families = {}
    files_seen = []
    for path in walk(root, None):
        r = rel(root, path)
        if not is_config_file(r):
            continue
        env, fam = detect_env(r)
        docs = load_config(path, r)
        if not docs:
            continue
        mod = next((n for dpath, n in mod_dirs if os.path.abspath(path).startswith(os.path.abspath(dpath) + os.sep)), "project")
        files_seen.append(r)
        F = families.setdefault(fam, {"family": fam, "module": mod, "files": [], "raw": {}})
        for doc in docs:
            denv = env
            prof = doc.get("spring.config.activate.on-profile") or doc.get("spring.profiles")
            if prof:
                denv = env_of_name(prof) or prof.split(",")[0].strip()
            F["files"].append({"path": r, "env": denv})
            F["raw"].setdefault(denv, {}).update(doc)
    out = []
    all_envs = set()
    for F in families.values():
        envs = list(F["raw"])
        all_envs.update(envs)
        base = F["raw"].get("default", {})
        keys = []
        for e in sorted(envs, key=env_rank):
            for k in F["raw"][e]:
                if k not in keys and not re.search(r"spring\.(config\.activate\.on-profile|profiles)$", k):
                    keys.append(k)
        eff = {}
        for e in envs:
            eff[e] = {}
            for k in keys:
                if k in F["raw"][e]:
                    eff[e][k] = {"v": mask_value(k, F["raw"][e][k]), "own": True}
                elif k in base and e != "default":
                    eff[e][k] = {"v": mask_value(k, base[k]), "own": False}
        out.append({"family": F["family"], "module": F["module"], "files": F["files"],
                    "envs": sorted(envs, key=env_rank), "keys": keys, "values": eff,
                    "tags": {k: classify_value(k, next((F["raw"][e][k] for e in envs if k in F["raw"][e]), "")) for k in keys}})
    out.sort(key=lambda F: (F["module"], -len(F["envs"]), F["family"]))
    return out, all_envs


def env_rank(e):
    return (ENV_ORDER.index(e) if e in ENV_ORDER else 50, e)


def env_facts(families, envs):
    facts = {e: [] for e in envs}
    for F in families:
        for e in F["envs"]:
            for k, cell in F["values"].get(e, {}).items():
                tag = F["tags"].get(k) or classify_value(k, cell["v"])
                if tag:
                    facts.setdefault(e, []).append({"module": F["module"], "key": k, "value": cell["v"],
                                                    "tag": tag, "own": cell["own"], "file": F["family"]})
    return facts


def placeholders(families):
    found = {}
    for F in families:
        for e, kv in F["values"].items():
            for k, cell in kv.items():
                for m in re.finditer(r"\$\{([^}:]+)(?::([^}]*))?\}", str(cell["v"])):
                    p = found.setdefault(m.group(1), {"name": m.group(1), "default": m.group(2), "used_by": set(), "envs": set()})
                    p["used_by"].add(k)
                    p["envs"].add(e)
    return [dict(v, used_by=sorted(v["used_by"]), envs=sorted(v["envs"], key=env_rank)) for v in found.values()]


def spring_default_cfg(d):
    cfg = {}
    res = os.path.join(d, "src", "main", "resources")
    for name in ("application.properties", "application.yml", "application.yaml", "bootstrap.yml"):
        p = os.path.join(res, name)
        if not os.path.exists(p):
            continue
        for doc in load_config(p, name):
            if not (doc.get("spring.config.activate.on-profile") or doc.get("spring.profiles")):
                cfg.update(doc)
    return cfg


def flow_text(e, nodes):
    lines = []
    for a, b, lbl in e["flow"]["edges"][:25]:
        lines.append(f"    {nodes[a]['label']} -> {nodes[b]['label']}" + (f" [{lbl}]" if lbl else ""))
    return "\n".join(lines)


def build_prompt(data):
    out = ["You are helping a developer understand a codebase. Using ONLY the facts below "
           "(extracted automatically from the source and config), explain in plain English:",
           "1. What this application does and who or what uses it.",
           "2. Its main business flows, step by step.",
           "3. Which other systems it talks to (databases, APIs, queues) and why.",
           "4. How the environments differ (review, test, prod) and where each one runs.",
           "If something is not covered by the facts, say it is unknown instead of guessing.", ""]
    for m in data["modules"]:
        out.append(f"## Module {m['name']} ({m['kind_label']})")
        if m.get("description"):
            out.append(f"Description: {m['description']}")
        if m.get("readme"):
            out.append(f"README: {m['readme']}")
        out.append("Stack: " + ", ".join(m["stack"]))
        for k, v in m["facts"].items():
            out.append(f"{k}: {v}")
        if m.get("commands"):
            out.append("Commands: " + "; ".join(f"{c['cmd']} = {c['what']}" for c in m["commands"][:25]))
        out.append("")
    out.append("## Entry points and their flows")
    for e in data["entries"][:80]:
        out.append(f"- {e['type']} {e['method']} {e['path']}  (handler {e.get('symbol') or ''}, {e['file']}:{e['line']})")
        ft = flow_text(e, data["nodes"])
        if ft:
            out.append(ft)
    out.append("")
    out.append("## Environments")
    for env, facts in data["env"]["facts"].items():
        if facts:
            out.append(f"{env}: " + "; ".join(f"{f['key']}={f['value']}" for f in facts[:25]))
    for c in data["env"]["ci"]:
        out.append(f"Deploy job {c['job']} -> environment {c['name']} at {c['url'] or '(no url)'}")
    for pl in data.get("pipelines", []):
        out.append("")
        out.append(f"## CI/CD pipeline ({', '.join(pl['files'])})")
        out.append("Stages in order: " + " -> ".join(s["name"] + (f" [{s['env']}]" if s["env"] else "") for s in pl["stages"]))
        for i in pl["includes"]:
            if i["type"] != "local":
                out.append(f"Includes {i['type']} {i['value']}" + (f" with inputs {i['inputs']}" if i["inputs"] else "")
                           + " (its jobs are defined outside this repository)")
        for j in pl["jobs"]:
            out.append(f"Job {j['name']} (stage {j['stage']}{', manual' if j['manual'] else ''}"
                       + (f", needs {', '.join(j['needs'])}" if j["needs"] else "") + ")")
        if pl["variables"]:
            out.append("Pipeline variables: " + ", ".join(f"{k}={mask_value(k, v)}" for k, v in pl["variables"].items()))
    for dk in data.get("docker", []):
        out.append(f"Container ({dk['file']}): base images {', '.join(x['image'] for x in dk['stages'])}; "
                   f"exposes {', '.join(dk['expose']) or '-'}; starts with {dk['cmd'] or dk['entrypoint'] or '-'}")
    return "\n".join(out)


def analyze(root):
    root = os.path.abspath(root)
    model = Model()
    T = 6
    phase(1, T, "Detect project type", "Looking for build.gradle / pom.xml, package.json (React/Next), go.mod and *.tf files.")
    found = find_modules(root)
    if not found:
        say(_c("31", "No Spring Boot, React, Go or Terraform project found here."))
        sys.exit(2)
    modules = []
    for kind, d in found:
        name = module_name(kind, d)
        label = {"spring": "Spring Boot / Java", "react": "React", "go": "Go", "terraform": "Terraform"}[kind]
        if kind == "react" and "next" in str(load_json(os.path.join(d, "package.json")).get("dependencies", {})):
            label = "Next.js (React)"
        modules.append({"name": name, "kind": kind, "kind_label": label, "dir": d, "rel": rel(root, d)})
        say(f"found {_c('1', label)} module {_c('36', name)} in {rel(root, d)}")

    phase(2, T, "Read configuration and environments",
          "Config files per environment (application-*.yml, .env.*, values-*.yaml, config/*) and .gitlab-ci.yml.")
    families, envs = build_environments(root, modules)
    ci, ci_vars = [], {}
    for d in dict.fromkeys([root] + [m["dir"] for m in modules]):
        c, v = parse_ci(d)
        ci += c
        ci_vars.update(v)
    for c in ci:
        envs.add(c["env"])
    name_of_dir = {os.path.abspath(m["dir"]): m["name"] for m in modules}
    pipelines, docker = [], []
    for d in dict.fromkeys([root] + [m["dir"] for m in modules]):
        pl = analyze_pipeline(d, root)
        if pl:
            pl["module"] = name_of_dir.get(os.path.abspath(d), "project")
            pipelines.append(pl)
            fam = pipeline_family(pl, pl["module"])
            if fam:
                families.append(fam)
            envs.update(pl["envs"])
            say(f"pipeline {pl['files'][0]}: {len(pl['stages'])} stages, {len(pl['jobs'])} jobs in this repo, "
                f"{sum(1 for i in pl['includes'] if i['type'] != 'local')} external include(s)")
        for dk in analyze_docker(d, root):
            if dk["file"] not in {x["file"] for x in docker}:
                dk["module"] = name_of_dir.get(os.path.abspath(d), "project")
                docker.append(dk)
    for d in dict.fromkeys([m["dir"] for m in modules] + [root]):
        fam = script_env_family(d, root, name_of_dir.get(os.path.abspath(d), "project"))
        if fam and fam["family"] not in {F["family"] for F in families}:
            families.append(fam)
            envs.update(fam["envs"])
    envs = sorted(envs, key=env_rank)
    say(f"{len(families)} config group(s), environments: {_c('1', ', '.join(envs) or 'none found')}")
    for c in ci:
        say(f"deploy job {c['job']} -> {c['env']}  {c['url']}")

    phase(3, T, "Find entry points", "REST endpoints, UI routes, listeners, scheduled jobs, Terraform stacks and modules.")
    analyzers = {}
    for m in modules:
        before = len(model.entries)
        if m["kind"] == "spring":
            a = SpringAnalyzer(m["dir"], root, m["name"], model, spring_default_cfg(m["dir"]))
            a.run()
        elif m["kind"] == "go":
            a = GoAnalyzer(m["dir"], root, m["name"], model).run()
        elif m["kind"] == "terraform":
            a = TerraformAnalyzer(m["dir"], root, m["name"], model).run()
            families += a.families
            envs = sorted(set(envs) | a.envs, key=env_rank)
        else:
            a = ReactAnalyzer(m["dir"], root, m["name"], model, load_json(os.path.join(m["dir"], "package.json"))).run()
        analyzers[m["name"]] = a
        say(f"{m['name']}: {len(model.entries) - before} entry point(s)")

    phase(4, T, "Trace flows", "Following each entry point through services, repositories and outbound calls.")
    model.flows()
    total_nodes = sum(len(e["flow"]["nodes"]) for e in model.entries)
    say(f"{len(model.nodes)} components, {len(model.edges)} calls, {total_nodes} flow steps")

    phase(5, T, "Collect dependencies and key facts", "Stack, versions, ports, context paths, env vars, useful URLs.")
    env_fact = env_facts(families, envs)
    for m in modules:
        if m["kind"] == "terraform":
            stack, facts = analyzers[m["name"]].stack_facts()
            deps = analyzers[m["name"]].deps
        else:
            deps, stack, facts = deps_and_stack(m["kind"], m["dir"])
        m["deps"], m["stack"] = deps, stack
        m["description"] = facts.pop("_description", "")
        m["readme"] = readme_summary(m["dir"])
        a = analyzers[m["name"]]
        if m["kind"] == "spring":
            cfg = spring_default_cfg(m["dir"])
            for k, lbl in (("spring.application.name", "Application name"), ("server.port", "Port (default)"),
                           ("server.servlet.context-path", "Context path (default)"),
                           ("spring.webflux.base-path", "Base path (default)")):
                if cfg.get(k):
                    facts[lbl] = cfg[k]
            facts["Database"] = a.db_label if a.db_label != "Database" else "-"
        if m["kind"] == "go" and a.port:
            facts["Port"] = a.port
        if m["kind"] == "go":
            facts["HTTP framework"] = ", ".join(sorted(a.frameworks)) or ", ".join(
                x for x in stack if x in ("gin", "echo", "chi", "gorilla/mux", "fiber")) or "net/http"
        if m["kind"] == "react":
            if a.base_urls:
                facts["API base URL"] = a.base_urls[0][0] + f"  ({a.base_urls[0][1]})"
        m["facts"] = facts
        m["commands"] = commands_for(m["kind"], m["dir"], root, a)
        m["env_reads"] = code_env_reads(m["dir"])
        m["counts"] = {t: sum(1 for e in model.entries if e["module"] == m["name"] and e["type"] == t)
                       for t in sorted({e["type"] for e in model.entries if e["module"] == m["name"]})}
        say(f"{m['name']}: {', '.join(stack) or '-'}")
    # useful URLs: deployed URL + context path + well-known tools
    useful = []
    for c in ci:
        if not c["url"]:
            continue
        for m in modules:
            if m["kind"] != "spring":
                continue
            ctx = ""
            for F in families:
                if F["module"] == m["name"]:
                    cell = F["values"].get(c["env"], F["values"].get("default", {})).get("server.servlet.context-path")
                    if cell:
                        ctx = cell["v"]
            base = c["url"].rstrip("/") + ctx
            useful.append({"env": c["env"], "label": f"{m['name']} base URL", "url": base})
            if "Actuator" in m["stack"]:
                useful.append({"env": c["env"], "label": "Health (actuator)", "url": base + "/actuator/health"})
            if any("springdoc" in s or "Swagger" in s for s in m["stack"]):
                useful.append({"env": c["env"], "label": "Swagger UI", "url": base + "/swagger-ui/index.html"})
                useful.append({"env": c["env"], "label": "OpenAPI JSON", "url": base + "/v3/api-docs"})

    data = {
        "tool": f"projmap {VERSION}", "generated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "root": root, "project": os.path.basename(root),
        "modules": [{k: v for k, v in m.items() if k != "dir"} for m in modules],
        "nodes": model.nodes,
        "edges": [[a, b, lbl] for (a, b), lbl in model.edges.items()],
        "entries": [{k: v for k, v in e.items()} for e in model.entries],
        "overview": model.overview(),
        "pipelines": pipelines, "docker": docker,
        "env": {"order": envs, "families": families, "facts": env_fact, "ci": ci, "ci_vars": ci_vars,
                "tf_required": [x for a in analyzers.values() if isinstance(a, TerraformAnalyzer) for x in a.required_inputs()],
                "placeholders": placeholders(families), "useful": useful},
    }
    data["prompt"] = build_prompt(data)
    return data


# ==========================================================================
# Output
# ==========================================================================

HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · project map</title>
<style>
:root{--bg:#f7f8fa;--panel:#fff;--ink:#1f2328;--muted:#5d6670;--line:#d9dee4;--soft:#eef1f4;--accent:#2563eb;--node:#fff;--code:#f3f5f7;--hl:#fff4c2}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--panel:#171b21;--ink:#e6e9ed;--muted:#9aa4ae;--line:#2c333c;--soft:#1f252d;--accent:#6ea0ff;--node:#1b2027;--code:#11151a;--hl:#3b3418}}
*{box-sizing:border-box}
body{margin:0;font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink)}
header{position:sticky;top:0;z-index:5;background:var(--panel);border-bottom:1px solid var(--line);padding:10px 20px 0}
header h1{font-size:18px;margin:0 0 2px}
header .meta{color:var(--muted);font-size:12px}
nav{display:flex;gap:4px;margin-top:8px;flex-wrap:wrap}
nav button{border:0;background:none;padding:8px 12px;font:inherit;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent}
nav button.on{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
main{padding:18px 20px 60px;max-width:1600px}
section{display:none}section.on{display:block}
h2{font-size:16px;margin:22px 0 8px}h2:first-child{margin-top:0}
h3{font-size:14px;margin:16px 0 6px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:14px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.chip{font-size:12px;padding:2px 8px;border-radius:999px;background:var(--soft);border:1px solid var(--line)}
.muted{color:var(--muted)}.small{font-size:12px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{font-weight:600;color:var(--muted);background:var(--soft);position:sticky;top:0}
tr.click{cursor:pointer}tr.click:hover td{background:var(--soft)}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
td.v{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;word-break:break-all;max-width:420px}
td.inh{color:var(--muted);font-style:italic}
.m{display:inline-block;min-width:58px;text-align:center;font:600 11px ui-monospace,Menlo,monospace;padding:2px 6px;border-radius:4px;color:#fff;background:#64748b}
.m.GET{background:#2563eb}.m.POST{background:#059669}.m.PUT{background:#d97706}.m.DELETE{background:#dc2626}.m.PATCH{background:#7c3aed}.m.PAGE{background:#4f46e5}.m.CONSUME{background:#db2777}.m.JOB{background:#475569}.m.ROOT{background:#7c3aed}.m.MODULE{background:#9333ea}
input[type=search],select{font:inherit;padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--ink)}
input[type=search]{min-width:260px}
.btn{font:inherit;font-size:12.5px;padding:5px 10px;border:1px solid var(--line);border-radius:7px;background:var(--panel);color:var(--ink);cursor:pointer}
.btn:hover{border-color:var(--accent)}
.toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px}
.split{display:grid;grid-template-columns:320px minmax(0,1fr);gap:14px;align-items:start}.split>div{min-width:0}
.list{max-height:calc(100vh - 210px);overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:10px}
.list .grp{padding:8px 10px 4px;font-weight:600;font-size:12px;color:var(--muted);border-top:1px solid var(--line);cursor:pointer}
.list .grp:hover{color:var(--accent)}
.list .it{padding:6px 10px;cursor:pointer;display:flex;gap:8px;align-items:center;font-size:13px}
.list .it:hover{background:var(--soft)}.list .it.on{background:var(--hl)}
.list .it .p{word-break:break-all}
.crumbs{font-size:13px;margin-bottom:8px}.crumbs a{color:var(--accent);cursor:pointer;text-decoration:none}.crumbs a:hover{text-decoration:underline}
.diagram{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:auto;position:relative;min-height:140px;max-height:calc(100vh - 260px)}
.diagram svg{display:block}
.zoom{position:sticky;top:8px;left:8px;float:left;display:flex;gap:4px;z-index:2;margin:8px}
.zoom .btn{padding:2px 8px}
.gfull{position:fixed!important;inset:0;z-index:1000;background:var(--bg,#f6f7f9);overflow:auto!important;max-height:none!important;height:100vh!important;width:100vw!important;margin:0!important;border-radius:0!important}
.gfull .zoom{position:fixed;top:10px;left:10px}
.gpan{cursor:grab}.gpan.drag{cursor:grabbing;user-select:none}
.legend{display:flex;flex-wrap:wrap;gap:10px;font-size:12px;color:var(--muted);margin:8px 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px;vertical-align:-1px}
svg.focus g.node{opacity:.16}svg.focus g.node.on{opacity:1}svg.focus path.edge{opacity:.05}svg.focus path.edge.on{opacity:1;stroke:var(--accent);stroke-width:1.8}svg.focus text.elbl{opacity:.1}svg.focus text.elbl.on{opacity:1}
.seg{display:inline-flex}.seg .btn{border-radius:0}.seg .btn:first-child{border-radius:7px 0 0 7px}.seg .btn:last-child{border-radius:0 7px 7px 0;margin-left:-1px}.btn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.tree{padding:10px 6px;font-size:13px;min-width:max-content}.tr{padding:4px 10px;cursor:pointer;border-radius:6px;white-space:nowrap}.tr:hover{background:var(--soft)}.tr.on{background:var(--hl)}.tr i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}
g.node{cursor:pointer}g.node:hover rect.box{stroke-width:2.2}
g.node.sel rect.box{stroke-width:3}
path.edge{fill:none;stroke:var(--muted);stroke-width:1.3;opacity:.7}
path.edge.hot{stroke:var(--accent);opacity:1;stroke-width:2}
text.elbl{font-size:10.5px;fill:var(--muted)}
aside{position:fixed;top:0;right:0;width:min(520px,100vw);height:100vh;background:var(--panel);border-left:1px solid var(--line);box-shadow:-8px 0 24px rgba(0,0,0,.12);transform:translateX(105%);transition:transform .18s;z-index:10;overflow:auto;padding:16px 18px 40px}
aside.on{transform:none}
aside .x{position:absolute;top:10px;right:12px}
aside pre{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:10px;overflow:auto;font-size:12px;line-height:1.4;max-height:360px}
.loc{display:flex;gap:8px;align-items:center;background:var(--soft);border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin:8px 0;word-break:break-all}
.kv{display:grid;grid-template-columns:fit-content(45%) minmax(0,1fr);gap:4px 16px;font-size:13px}.kv>div:nth-child(odd){min-width:110px}.kv>div{min-width:0;overflow-wrap:anywhere}.kv div:nth-child(odd){color:var(--muted)}
.links a{display:block;color:var(--accent);cursor:pointer;padding:2px 0;text-decoration:none;font-size:13px}.links a:hover{text-decoration:underline}
.tag{font-size:10.5px;padding:1px 6px;border-radius:4px;background:var(--soft);border:1px solid var(--line);color:var(--muted);margin-left:4px}
details.fam{background:var(--panel);border:1px solid var(--line);border-radius:10px;margin-bottom:10px}
details.fam summary{padding:10px 14px;cursor:pointer;font-weight:600}
details.fam .body{padding:0 14px 14px;overflow:auto;max-height:70vh}
textarea{width:100%;min-height:60vh;font:12.5px ui-monospace,Menlo,monospace;background:var(--code);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:12px}
.note{border-left:3px solid var(--accent);padding:6px 12px;background:var(--soft);border-radius:0 8px 8px 0;margin:8px 0;font-size:13px}
.empty{padding:30px;color:var(--muted);text-align:center}
.stages{display:flex;gap:0;overflow-x:auto;padding:4px 2px 10px;align-items:flex-start}
.stage{min-width:200px;max-width:240px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px;flex:0 0 auto}
.arrow{align-self:center;color:var(--muted);padding:0 6px;font-size:18px;flex:0 0 auto}
.stage h4{margin:0 0 2px;font-size:13px;word-break:break-all}
.job{border:1px solid var(--line);border-left:4px solid #2563eb;border-radius:8px;padding:6px 8px;margin-top:8px;cursor:pointer;font-size:12.5px;background:var(--node)}
.job:hover{border-color:var(--accent)}
.job.ext{border-style:dashed;border-left:4px dashed #9333ea;color:var(--muted)}
.job .mono{word-break:break-all}
.badge{font-size:10.5px;padding:1px 6px;border-radius:4px;background:#d97706;color:#fff;margin-left:4px}
.badge.env{background:#7c3aed}
@media (max-width:900px){.split{grid-template-columns:1fr}.list{max-height:300px}}
</style>
</head>
<body>
<header>
  <h1 id="title"></h1>
  <div class="meta" id="meta"></div>
  <nav id="tabs"></nav>
</header>
<main>
  <section id="t-overview"></section>
  <section id="t-endpoints"></section>
  <section id="t-flows"></section>
  <section id="t-envs"></section>
  <section id="t-pipeline"></section>
  <section id="t-deps"></section>
  <section id="t-prompt"></section>
</main>
<aside id="drawer"><button class="btn x" onclick="closeDrawer()">Close</button><div id="drawer-body"></div></aside>
<script id="data" type="application/json">__DATA__</script>
<script>
"use strict";
const D = JSON.parse(document.getElementById("data").textContent);
const $ = (s, el) => (el || document).querySelector(s);
const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const KIND = {
  entry:{c:"#7c3aed",t:"Entry point"}, controller:{c:"#2563eb",t:"Controller / handler"}, service:{c:"#059669",t:"Service"},
  repository:{c:"#d97706",t:"Repository / data access"}, db:{c:"#b45309",t:"Database table"}, http:{c:"#0891b2",t:"Outbound HTTP"},
  queue:{c:"#db2777",t:"Queue / topic"}, client:{c:"#0d9488",t:"Client / adapter"}, page:{c:"#4f46e5",t:"Page"},
  component:{c:"#64748b",t:"Component / class"}, function:{c:"#475569",t:"Function"}, entity:{c:"#a16207",t:"Entity"},
  config:{c:"#6b7280",t:"Configuration"}, class:{c:"#64748b",t:"Class"},
  stack:{c:"#7c3aed",t:"Terraform root stack"}, module:{c:"#9333ea",t:"Terraform module"}, network:{c:"#0284c7",t:"Network"},
  edge:{c:"#2563eb",t:"Traffic entry (LB, DNS, API GW, CDN)"}, compute:{c:"#059669",t:"Compute (containers, VMs, functions)"},
  storage:{c:"#ca8a04",t:"Storage"}, security:{c:"#dc2626",t:"Security / IAM / secrets"}, monitoring:{c:"#64748b",t:"Monitoring / logs"},
  helper:{c:"#94a3b8",t:"Helper (random, null…)"}, tfdata:{c:"#a3a3a3",t:"Data source (read-only lookup)"}, infra:{c:"#475569",t:"Other resource"}
};
const kc = k => (KIND[k] || KIND.component).c;
const base = p => String(p || "").split("/").pop();

// ---------- indexes ----------
D.entries.forEach((e, i) => { e.i = i; });
const EDGES = D.edges || [];
const OUT = {}, IN = {};
EDGES.forEach(([a, b, l]) => { (OUT[a] = OUT[a] || []).push([b, l]); (IN[b] = IN[b] || []).push([a, l]); });
const GROUP_OF = {};
D.overview.nodes.forEach(g => g.members.forEach(m => { GROUP_OF[m] = g.id; }));
const GROUP = Object.fromEntries(D.overview.nodes.map(g => [g.id, g]));
const ENTRIES_BY_NODE = {};
D.entries.forEach(e => e.flow.nodes.forEach(n => { (ENTRIES_BY_NODE[n] = ENTRIES_BY_NODE[n] || []).push(e.i); }));
const entriesOfGroup = gid => {
  const s = new Set();
  (GROUP[gid] ? GROUP[gid].members : []).forEach(m => (ENTRIES_BY_NODE[m] || []).forEach(i => s.add(i)));
  return [...s].sort((a, b) => a - b);
};
const handlerGroup = e => GROUP_OF[e.handler] || "(unresolved)";
const MULTI = D.modules.length > 1;
const gLabel = g => g ? (MULTI && g.module ? `${g.label} · ${g.module}` : g.label) : "(unresolved)";
const entryLabel = e => `${e.method} ${e.path}`;

// ---------- header + tabs ----------
$("#title").textContent = D.project;
$("#meta").innerHTML = `${esc(D.modules.map(m => m.name + " (" + m.kind_label + ")").join(" · "))} &nbsp;·&nbsp; generated ${esc(D.generated)} by ${esc(D.tool)} &nbsp;·&nbsp; <span class="mono">${esc(D.root)}</span>`;
const TABS = [["overview","Overview"],["endpoints","Entry points"],["flows","Flows"],["envs","Environments"],["pipeline","Pipeline"],["deps","Dependencies"],["prompt","Copilot prompt"]];
$("#tabs").innerHTML = TABS.map(([k, t]) => `<button data-t="${k}">${t}</button>`).join("");
$("#tabs").onclick = ev => { const t = ev.target.dataset.t; if (t) show(t); };
function show(t) {
  document.querySelectorAll("nav button").forEach(b => b.classList.toggle("on", b.dataset.t === t));
  document.querySelectorAll("main section").forEach(s => s.classList.toggle("on", s.id === "t-" + t));
  if (location.hash.slice(1) !== t && !location.hash.startsWith("#" + t + ":")) history.replaceState(null, "", "#" + t);
}

// ---------- diagram renderer ----------
const meas = document.createElement("canvas").getContext("2d");
function tw(t, font) { meas.font = font; return meas.measureText(t).width; }
function trunc(t, n) { t = String(t); return t.length > n ? t.slice(0, n - 1) + "…" : t; }

function drawGraph(host, nodes, edges, opts) {
  opts = opts || {};
  host.innerHTML = "";
  if (!nodes.length) { host.innerHTML = `<div class="empty">Nothing to draw.</div>`; return; }
  nodes = nodes.slice();
  let n0 = nodes.length;
  const idx = new Map(nodes.map((n, i) => [n.id, i]));
  const out = nodes.map(() => []), inn = nodes.map(() => []);
  const E = [];
  edges.forEach(([a, b, l]) => {
    if (!idx.has(a) || !idx.has(b) || a === b) return;
    const u = idx.get(a), v = idx.get(b);
    if (E.some(x => x.u === u && x.v === v)) return;
    E.push({u, v, l}); out[u].push(v); inn[v].push(u);
  });
  // back edges via DFS (roots first), then longest-path ranks
  const st = new Array(n0).fill(0), back = new Set(), order = [];
  const dfs = u => { st[u] = 1; out[u].forEach(v => { if (st[v] === 1) back.add(u + ">" + v); else if (!st[v]) dfs(v); }); st[u] = 2; order.push(u); };
  for (let i = 0; i < n0; i++) if (!inn[i].length && !st[i]) dfs(i);
  for (let i = 0; i < n0; i++) if (!st[i]) dfs(i);
  order.reverse();
  const rank = new Array(n0).fill(0);
  order.forEach(u => out[u].forEach(v => { if (!back.has(u + ">" + v)) rank[v] = Math.max(rank[v], rank[u] + 1); }));
  // a shared end box (called from several depths) gets a copy next to each short caller, so
  // no caller needs a long line across the diagram; copies are drawn dashed
  if (opts.split !== false) {
    const orig = n0;
    for (let v = 0; v < orig; v++) {
      if (out[v].length || inn[v].length < 2) continue;
      inn[v].filter(u => !back.has(u + ">" + v) && rank[v] - rank[u] > 1).forEach(u => {
        const c = nodes.length;
        nodes.push(Object.assign({}, nodes[v], {_copy: true}));
        out.push([]); inn.push([u]); rank[c] = rank[u] + 1; order.push(c);
        out[u] = out[u].map(x => x === v ? c : x);
        inn[v] = inn[v].filter(x => x !== u);
        E.forEach(e => { if (e.u === u && e.v === v) e.v = c; });
      });
    }
    n0 = nodes.length;
  }
  // long edges get a waypoint in every column they cross, so they run in their own lane
  // between the boxes instead of straight across them
  let total = n0;
  const isD = [], out2 = out.map(() => []), inn2 = inn.map(() => []);
  E.forEach(e => {
    const {u, v} = e;
    if (back.has(u + ">" + v) || rank[v] <= rank[u]) { e.chain = null; return; }
    const chain = [u];
    for (let r = rank[u] + 1; r < rank[v]; r++) { const d = total++; isD[d] = true; rank[d] = r; out2[d] = []; inn2[d] = []; chain.push(d); }
    chain.push(v);
    for (let k = 0; k + 1 < chain.length; k++) { out2[chain[k]].push(chain[k + 1]); inn2[chain[k + 1]].push(chain[k]); }
    e.chain = chain;
  });
  const layers = [];
  order.forEach(i => { (layers[rank[i]] = layers[rank[i]] || []).push(i); });
  for (let d = n0; d < total; d++) (layers[rank[d]] = layers[rank[d]] || []).push(d);
  for (let r = 0; r < layers.length; r++) layers[r] = layers[r] || [];
  const pos = [];
  layers.forEach(L => L.forEach((v, i) => { pos[v] = i; }));
  const bary = (v, adj) => adj[v].length ? adj[v].reduce((s, u) => s + pos[u], 0) / adj[v].length : pos[v];
  for (let it = 0; it < 10; it++) {
    for (let r = 1; r < layers.length; r++) { const k = new Map(layers[r].map(v => [v, bary(v, inn2)])); layers[r].sort((a, b) => k.get(a) - k.get(b)); layers[r].forEach((v, i) => { pos[v] = i; }); }
    for (let r = layers.length - 2; r >= 0; r--) { const k = new Map(layers[r].map(v => [v, bary(v, out2)])); layers[r].sort((a, b) => k.get(a) - k.get(b)); layers[r].forEach((v, i) => { pos[v] = i; }); }
  }
  const F1 = "600 13px system-ui,-apple-system,Segoe UI,Roboto,sans-serif", F2 = "11.5px system-ui,-apple-system,Segoe UI,Roboto,sans-serif";
  const H = 50, VG = 16, DH = 6, HG = 80, PAD = 24;
  const W = [], HH = [];
  for (let i = 0; i < total; i++) {
    if (i < n0) { const n = nodes[i]; W[i] = Math.min(340, Math.max(150, Math.max(tw(trunc(n.label, 40), F1), tw(trunc(n.sub || "", 46), F2)) + 34)); HH[i] = H; }
    else { W[i] = 0; HH[i] = DH; }
  }
  const colW = layers.map(L => Math.max(40, ...L.map(v => W[v])));
  const colH = layers.map(L => L.reduce((s, v) => s + HH[v], 0) + Math.max(0, L.length - 1) * VG);
  const maxH = Math.max(...colH);
  const X = [], Y = [];
  let x = PAD;
  layers.forEach((L, r) => {
    let y = PAD + (maxH - colH[r]) / 2;
    L.forEach(v => { X[v] = v < n0 ? x + (colW[r] - W[v]) / 2 : x; Y[v] = y; y += HH[v] + VG; });
    x += colW[r] + HG;
  });
  const width = x - HG + PAD, height = maxH + PAD * 2 + 30;
  let svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" data-w="${width}" data-h="${height}">
    <defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z" fill="currentColor" style="color:var(--muted)"/></marker></defs>
    <rect class="bg" x="0" y="0" width="${width}" height="${height}" fill="transparent"/>`;
  const curve = (x1, y1, x2, y2) => { const dx = Math.max(24, (x2 - x1) / 2); return `C${x1 + dx} ${y1},${x2 - dx} ${y2},${x2} ${y2}`; };
  E.forEach(e => {
    const {u, v} = e; let d, lx, ly;
    if (e.chain) {
      const pts = [[X[u] + W[u], Y[u] + H / 2]];
      e.chain.slice(1, -1).forEach(dm => { pts.push([X[dm], Y[dm] + DH / 2]); pts.push([X[dm] + colW[rank[dm]], Y[dm] + DH / 2]); });
      pts.push([X[v] - 2, Y[v] + H / 2]);
      d = `M${pts[0][0]} ${pts[0][1]}`;
      for (let k = 1; k < pts.length; k++) d += (k % 2 === 1) ? curve(pts[k - 1][0], pts[k - 1][1], pts[k][0], pts[k][1]) : `L${pts[k][0]} ${pts[k][1]}`;
      lx = (pts[0][0] + pts[1][0]) / 2; ly = (pts[0][1] + pts[1][1]) / 2 - 4;
    } else {
      const x1 = X[u] + W[u] / 2, y1 = Y[u] + H, x2 = X[v] + W[v] / 2, y2 = Y[v] + H + 2, dy = 40 + Math.abs(x1 - x2) / 6;
      d = `M${x1} ${y1}C${x1} ${y1 + dy},${x2} ${y2 + dy},${x2} ${y2}`; lx = (x1 + x2) / 2; ly = Math.max(y1, y2) + dy * 0.75;
    }
    svg += `<path class="edge" data-u="${u}" data-v="${v}" d="${d}" marker-end="url(#arr)"/>`;
    if (e.l && opts.edgeLabels !== false) svg += `<text class="elbl" data-u="${u}" data-v="${v}" x="${lx}" y="${ly}" text-anchor="middle">${esc(trunc(e.l, 18))}</text>`;
  });
  nodes.forEach((n, i) => {
    const c = kc(n.kind);
    svg += `<g class="node${n.id === opts.selected ? " sel" : ""}" data-i="${i}" transform="translate(${X[i]},${Y[i]})">
      <title>${esc((n.title || n.label) + (n._copy ? " (same box, repeated next to this caller)" : ""))}</title>
      <rect class="box" width="${W[i]}" height="${H}" rx="9" fill="var(--node)" stroke="${c}" stroke-width="1.4"${n._copy ? ' stroke-dasharray="5 3"' : ""}/>
      <rect width="6" height="${H}" rx="3" fill="${c}"/>
      <text x="16" y="21" style="font:${F1}" fill="var(--ink)">${esc(trunc(n.label, 40))}</text>
      <text x="16" y="38" style="font:${F2}" fill="var(--muted)">${esc(trunc(n.sub || "", 46))}</text></g>`;
  });
  svg += "</svg>";
  host.innerHTML = `<div class="zoom"><button class="btn" data-z="1.2" title="Zoom in">+</button><button class="btn" data-z="0.83" title="Zoom out">&minus;</button><button class="btn" data-z="0" title="Fit the whole diagram">fit</button><button class="btn" data-full="1" title="Full screen (Esc to close)">${host.classList.contains("gfull") ? "Exit full screen" : "&#x26F6; Full screen"}</button></div>` + svg;
  host.classList.add("gpan");
  const s = host.querySelector("svg");
  let scale = 1;
  const apply = () => { s.setAttribute("width", width * scale); s.setAttribute("height", height * scale); };
  const fitScale = () => Math.min(host.classList.contains("gfull") ? 1.5 : 1, (host.clientWidth - 20) / width, host.classList.contains("gfull") ? (host.clientHeight - 60) / height : 99);
  const setFull = on => {
    host.classList.toggle("gfull", on);
    document.body.style.overflow = on ? "hidden" : "";
    host.querySelector("[data-full]").innerHTML = on ? "Exit full screen" : "&#x26F6; Full screen";
    scale = on ? Math.max(0.3, fitScale()) : Math.max(0.8, Math.min(1, (host.clientWidth - 20) / width)); apply();
  };
  if (!window._gfullEsc) { window._gfullEsc = true; document.addEventListener("keydown", ev => { if (ev.key === "Escape") document.querySelectorAll(".gfull [data-full]").forEach(b => b.click()); }); }
  // drag empty space to move around a big diagram
  let drag = null;
  host.onmousedown = ev => { if (ev.target.closest("g.node,.zoom")) return; drag = {x: ev.clientX, y: ev.clientY, l: host.scrollLeft, t: host.scrollTop, moved: false}; };
  host.onmousemove = ev => { if (!drag) return; const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y; if (Math.abs(dx) + Math.abs(dy) > 4) { drag.moved = true; host.classList.add("drag"); } host.scrollLeft = drag.l - dx; host.scrollTop = drag.t - dy; };
  host.onmouseup = host.onmouseleave = () => { if (drag && drag.moved) host._noclick = true; drag = null; host.classList.remove("drag"); };
  host.querySelector(".zoom").onclick = ev => {
    if (ev.target.dataset.full) { setFull(!host.classList.contains("gfull")); return; }
    const z = parseFloat(ev.target.dataset.z); if (isNaN(z)) return;
    scale = z === 0 ? Math.max(0.2, fitScale()) : Math.max(0.2, Math.min(2.5, scale * z)); apply();
  };
  if (host.classList.contains("gfull")) { scale = Math.max(0.3, fitScale()); apply(); }
  else if (width > host.clientWidth - 20 && host.clientWidth > 200) { scale = Math.max(0.8, (host.clientWidth - 20) / width); apply(); }
  // focus: clicking a box keeps only its path (what leads to it and what it reaches)
  const reach = (start, adj) => { const seen = new Set([start]), q = [start]; while (q.length) { const c = q.shift(); adj[c].forEach(n => { if (!seen.has(n)) { seen.add(n); q.push(n); } }); } return seen; };
  const clearFocus = () => { s.classList.remove("focus"); s.querySelectorAll(".on").forEach(x => x.classList.remove("on")); };
  const focus = i => {
    const keep = new Set();
    nodes.forEach((n, j) => { if (n.id === nodes[i].id) { reach(j, out).forEach(x => keep.add(x)); reach(j, inn).forEach(x => keep.add(x)); } });
    s.classList.add("focus");
    s.querySelectorAll("g.node").forEach(g => g.classList.toggle("on", keep.has(+g.dataset.i)));
    s.querySelectorAll("path.edge,text.elbl").forEach(p => p.classList.toggle("on", keep.has(+p.dataset.u) && keep.has(+p.dataset.v)));
  };
  s.querySelector("rect.bg").onclick = () => { if (host._noclick) { host._noclick = false; return; } clearFocus(); };
  s.querySelectorAll("g.node").forEach(g => {
    const i = +g.dataset.i;
    g.onclick = () => { s.querySelectorAll("g.node.sel").forEach(x => x.classList.remove("sel")); g.classList.add("sel"); if (opts.focus !== false) focus(i); opts.onClick && opts.onClick(nodes[i]); };
    g.onmouseenter = () => s.querySelectorAll(`path.edge[data-u="${i}"],path.edge[data-v="${i}"]`).forEach(p => p.classList.add("hot"));
    g.onmouseleave = () => s.querySelectorAll("path.edge.hot").forEach(p => p.classList.remove("hot"));
  });
}
function drawTree(host, nodes, edges, roots, onClick) {
  const byId = new Map(nodes.map(n => [n.id, n]));
  const kids = {};
  edges.forEach(([a, b, l]) => { if (byId.has(a) && byId.has(b)) (kids[a] = kids[a] || []).push([b, l]); });
  const seen = new Set();
  let html = "";
  const rec = (id, depth, lbl) => {
    const n = byId.get(id);
    if (!n) return;
    const again = seen.has(id);
    seen.add(id);
    html += `<div class="tr" style="padding-left:${10 + depth * 24}px" data-id="${esc(id)}">${depth ? '<span class="muted">└─</span> ' : ""}<i style="background:${kc(n.kind)}"></i><b>${esc(n.label)}</b>${lbl ? ` <span class="tag">${esc(lbl)}</span>` : ""} <span class="muted small mono">${esc(n.sub || "")}</span>${again ? ' <span class="muted small">(already shown above)</span>' : ""}</div>`;
    if (!again && depth < 40) (kids[id] || []).forEach(([b, l]) => rec(b, depth + 1, l));
  };
  roots.forEach(r => rec(r, 0, ""));
  nodes.forEach(n => { if (!seen.has(n.id)) rec(n.id, 0, ""); });
  host.innerHTML = `<div class="tree">${html}</div>`;
  host.querySelectorAll(".tr").forEach(el => { el.onclick = () => { host.querySelectorAll(".tr.on").forEach(x => x.classList.remove("on")); el.classList.add("on"); onClick(byId.get(el.dataset.id)); }; });
}
let SHOW_HELPERS = false, FLOW_VIEW = "diagram";
function renderFlow(nodes, edges, roots, helperIds, onClick, opts) {
  const hidden = SHOW_HELPERS ? new Set() : new Set(helperIds);
  const ns = nodes.filter(n => !hidden.has(n.id));
  const es = edges.filter(([a, b]) => !hidden.has(a) && !hidden.has(b));
  const tools = $("#fl-tools");
  const names = helperIds.map(h => (D.nodes[h] || {}).label).filter(Boolean);
  tools.innerHTML = `<span class="seg"><button class="btn${FLOW_VIEW === "diagram" ? " on" : ""}" data-v="diagram">Diagram</button><button class="btn${FLOW_VIEW === "tree" ? " on" : ""}" data-v="tree">Tree</button></span>
    ${helperIds.length ? `<button class="btn" id="fl-help">${SHOW_HELPERS ? "Hide" : "Show"} ${helperIds.length} helper function${helperIds.length === 1 ? "" : "s"}</button>` : ""}
    <span class="muted small">${FLOW_VIEW === "diagram" ? "Click a box to highlight its path and see where it is coded; click empty space to clear." : "Each line is one step; indentation shows who calls whom. Click a line to see where it is coded."}</span>`;
  tools.querySelectorAll("[data-v]").forEach(b => { b.onclick = () => { FLOW_VIEW = b.dataset.v; renderFlow(nodes, edges, roots, helperIds, onClick, opts); }; });
  if ($("#fl-help")) $("#fl-help").onclick = () => { SHOW_HELPERS = !SHOW_HELPERS; renderFlow(nodes, edges, roots, helperIds, onClick, opts); };
  if (FLOW_VIEW === "tree") drawTree($("#fl-diagram"), ns, es, roots, onClick);
  else drawGraph($("#fl-diagram"), ns, es, Object.assign({onClick}, opts || {}));
  const note = $("#fl-hidden");
  if (note) note.innerHTML = hidden.size ? `<div class="note small">${hidden.size} small helper function${hidden.size === 1 ? " is" : "s are"} hidden to keep the flow readable: <span class="mono">${esc(names.slice(0, 12).join(", "))}${names.length > 12 ? ", …" : ""}</span>. They are small functions next to their caller, shared utility code (util, common, logging…) or functions called from many places, and none of them leads to a database, API, queue or other service. Use "Show helper functions" to see them.</div>` : "";
  return {nodes: ns, edges: es};
}
function legend(kinds) {
  return `<div class="legend">${[...new Set(kinds)].map(k => `<span><i style="background:${kc(k)}"></i>${esc((KIND[k] || KIND.component).t)}</span>`).join("")}</div>`;
}
const loc = n => n && n.file ? `${n.file}${n.line ? ":" + n.line : ""}` : "";

// ---------- drawer ----------
function openDrawer(html) { $("#drawer-body").innerHTML = html; $("#drawer").classList.add("on"); }
function closeDrawer() { $("#drawer").classList.remove("on"); }
document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });
function copy(text, btn) {
  const done = () => { if (btn) { const t = btn.textContent; btn.textContent = "Copied"; setTimeout(() => { btn.textContent = t; }, 1200); } };
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
  else fallbackCopy(text, done);
}
function fallbackCopy(text, done) { const t = document.createElement("textarea"); t.value = text; document.body.appendChild(t); t.select(); try { document.execCommand("copy"); } catch (e) {} t.remove(); done(); }
window.copyLoc = (btn) => copy(btn.dataset.c, btn);
const locBox = (file, line) => file ? `<div class="loc"><span class="mono" style="flex:1">${esc(file)}${line ? ":" + line : ""}</span><button class="btn" data-c="${esc(file + (line ? ":" + line : ""))}" onclick="copyLoc(this)">Copy path</button></div>` : `<div class="loc muted">Location not found in the source (library or generated code).</div>`;
const entryLinks = list => list.length ? `<div class="links">${list.slice(0, 60).map(i => { const e = D.entries[i]; return `<a onclick="openFlow(${i})"><span class="m ${esc(e.method)}">${esc(e.method)}</span> ${esc(e.path)}</a>`; }).join("")}${list.length > 60 ? `<div class="muted small">+${list.length - 60} more</div>` : ""}</div>` : `<div class="muted small">None.</div>`;

function showNode(id) {
  const n = D.nodes[id];
  if (!n) return;
  const calls = (OUT[id] || []).map(([b, l]) => `<a onclick="showNode('${esc(b)}')">${esc(D.nodes[b].label)}${l ? ` <span class="tag">${esc(l)}</span>` : ""}</a>`).join("");
  const callers = (IN[id] || []).map(([a]) => `<a onclick="showNode('${esc(a)}')">${esc(D.nodes[a].label)}</a>`).join("");
  const g = GROUP_OF[id];
  openDrawer(`
    <div class="small muted">${esc((KIND[n.kind] || KIND.component).t)}${n.module ? " · module " + esc(n.module) : ""}</div>
    <h2 style="margin:4px 0 6px;word-break:break-all">${esc(n.symbol || n.label)}</h2>
    <h3>Where it is coded</h3>${locBox(n.file, n.line)}
    ${n.detail ? `<div class="note">${esc(n.detail)}</div>` : ""}
    ${(n.extra || []).map(x => `<h3>${esc(x.title)}</h3><div style="overflow:auto"><table>${x.cols.some(c => c) ? `<thead><tr>${x.cols.map(c => `<th>${esc(c)}</th>`).join("")}</tr></thead>` : ""}<tbody>${x.rows.map(r => `<tr>${r.map((c, ci) => `<td class="${ci ? "v" : "mono small"}">${esc(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`).join("")}
    ${n.snippet ? `<h3>Code preview</h3><pre>${esc(n.snippet)}</pre>` : ""}
    <h3>${n.kind === "stack" || n.kind === "module" || /^tf/.test(n.id.split(":")[1] || "") ? "Uses (references)" : "Calls"}</h3><div class="links">${calls || '<span class="muted small">Nothing traced from here.</span>'}</div>
    <h3>${/:tf:/.test(n.id) ? "Used by" : "Called by"}</h3><div class="links">${callers || '<span class="muted small">Entry point or not traced.</span>'}</div>
    <h3>Endpoints and routes that reach it</h3>${entryLinks(ENTRIES_BY_NODE[id] || [])}
    ${g ? `<h3>Part of</h3><div class="links"><a onclick="openGroup('${esc(g)}')">${esc(GROUP[g].label)} — show its combined flow</a></div>` : ""}`);
}
window.showNode = showNode;

function showGroup(gid) {
  const g = GROUP[gid]; if (!g) return;
  const members = g.members.map(m => D.nodes[m]).sort((a, b) => (a.line || 0) - (b.line || 0));
  const files = [...new Set(members.map(m => m.file).filter(Boolean))];
  openDrawer(`
    <div class="small muted">${esc((KIND[g.kind] || KIND.component).t)}${g.module ? " · module " + esc(g.module) : ""}</div>
    <h2 style="margin:4px 0 6px">${esc(g.label)}</h2>
    <h3>Where it is coded</h3>${files.length ? files.map(f => { const first = members.find(m => m.file === f); return locBox(f, first && first.line); }).join("") : locBox(null)}
    <h3>Members (${members.length})</h3><div class="links">${members.map(m => `<a onclick="showNode('${esc(m.id)}')">${esc(m.label)} <span class="muted small mono">${esc(loc(m) ? ":" + (m.line || "") : "")}</span></a>`).join("")}</div>
    <h3>Endpoints and routes that pass through it</h3>${entryLinks(entriesOfGroup(gid))}
    <p><button class="btn" onclick="openGroup('${esc(gid)}')">Show combined flow</button></p>`);
}
window.showGroup = showGroup;

// ---------- overview ----------
function renderOverview() {
  const el = $("#t-overview");
  const mods = D.modules.map(m => {
    const CN = {REST: "endpoints", ROUTE: "routes", STACK: "root stacks", MODULE: "modules", "API GATEWAY": "API gateway routes", "LB RULE": "load balancer rules", KAFKA: "Kafka listeners", SCHEDULED: "scheduled jobs"};
    const counts = Object.entries(m.counts || {}).map(([k, v]) => `<span class="chip">${v} ${esc(CN[k] || k.toLowerCase())}</span>`).join("");
    const facts = Object.entries(m.facts || {}).filter(([k, v]) => v).map(([k, v]) => `<div>${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("");
    return `<div class="card"><div class="small muted">${esc(m.kind_label)} · ${esc(m.rel === "." ? "project root" : m.rel)}</div>
      <h2 style="margin:4px 0">${esc(m.name)}</h2>
      ${m.description ? `<p style="margin:6px 0">${esc(m.description)}</p>` : ""}
      ${m.readme ? `<p class="muted" style="margin:6px 0">${esc(m.readme)}</p>` : ""}
      ${!m.description && !m.readme ? `<p class="muted small">No description or README found. Use the Copilot prompt tab for a summary.</p>` : ""}
      <div class="chips">${(m.stack || []).map(s => `<span class="chip">${esc(s)}</span>`).join("")}</div>
      <div class="chips">${counts}</div>
      ${facts ? `<div class="kv" style="margin-top:8px">${facts}</div>` : ""}
</div>`;
  }).join("");
  const envs = D.env.order.filter(e => e !== "default");
  const cmds = D.modules.filter(m => (m.commands || []).length).map(m => `<details${MULTI ? "" : " open"} class="fam"><summary>How to run it${MULTI ? " · " + esc(m.name) : ""} <span class="muted small">(${m.commands.length} commands)</span></summary><div class="body">
      <p class="muted small" style="margin:0 0 6px">Commands you type in a terminal at the project folder. <b>What it does</b> is a plain-words explanation, <b>Runs</b> is the real command behind the shortcut, <b>Defined in</b> is the file and line where you find it.</p>
      <table><thead><tr><th>Command</th><th style="min-width:260px">What it does</th><th style="min-width:280px">Runs</th><th>Defined in</th></tr></thead><tbody>
      ${m.commands.map(c => `<tr><td class="mono small" style="white-space:nowrap">${esc(c.cmd)}</td><td class="small">${esc(c.what)}</td><td class="v">${esc(c.runs || "–")}</td><td class="mono small" style="white-space:nowrap">${esc(c.source)}</td></tr>`).join("")}</tbody></table></div></details>`).join("");
  el.innerHTML = `<div class="grid">${mods}</div>${cmds}
    ${(D.pipelines || []).map(p => `<div class="note">Pipeline <span class="mono">${esc(p.files[0])}</span>: ${p.stages.length} stages (${esc(p.stages.map(x => x.name).join(" › "))}), ${p.jobs.length} jobs in this repo${p.includes.some(i => i.type !== "local") ? ", more from " + esc(p.includes.filter(i => i.type !== "local").map(i => i.value.split("/").pop()).join(", ")) : ""}. <a onclick="show('pipeline')" style="color:var(--accent);cursor:pointer">Open the Pipeline tab</a></div>`).join("")}
    ${envs.length ? `<div class="note">Environments found: <b>${envs.map(esc).join(", ")}</b>. See the Environments tab for URLs, context paths and differences.</div>` : ""}
    <h2>Architecture</h2>
    <p class="muted small" style="margin:0 0 6px">How to read it: each box is a whole class (Spring), package (Go), page or module (React), Terraform stack/module, or an outside system; an arrow means "code here calls that". Names in {braces} are outside services, named after the variable that holds their URL (real values per environment are in the Environments tab). "N entry points" says how many endpoints/routes live in that box. Clicking a box highlights everything connected to it and dims the rest. Click a box that has entry points (controller, page, Terraform stack) to open its flow; click any other box to see where it is coded.</p>
    <div class="toolbar"><input type="search" id="ov-q" placeholder="Show only boxes matching… (and their neighbours)">
      ${MULTI ? `<select id="ov-m"><option value="">All modules</option>${D.modules.map(m => `<option>${esc(m.name)}</option>`).join("")}</select>` : ""}
      <span class="muted small" id="ov-n"></span></div>
    ${legend(D.overview.nodes.map(n => n.kind))}
    <div class="diagram" id="ov-diagram"></div>`;
  $("#ov-q").oninput = drawOverview;
  if ($("#ov-m")) $("#ov-m").onchange = drawOverview;
  drawOverview();
}
function drawOverview() {
  const q = ($("#ov-q").value || "").toLowerCase(), mod = $("#ov-m") ? $("#ov-m").value : "";
  let keep = new Set(D.overview.nodes.filter(g => (!mod || g.module === mod) && (!q || g.label.toLowerCase().includes(q) || (g.file || "").toLowerCase().includes(q))).map(g => g.id));
  if (q) { D.overview.edges.forEach(([a, b]) => { if (keep.has(a) && (!mod || GROUP[b].module === mod)) keep.add(b); }); D.overview.edges.forEach(([a, b]) => { if (keep.has(b) && GROUP[a] && (!mod || GROUP[a].module === mod) && D.overview.nodes.find(g => g.id === b && (g.label.toLowerCase().includes(q)))) keep.add(a); }); }
  const tooMany = !q && !mod && keep.size > 150;
  $("#ov-n").textContent = tooMany ? `${keep.size} boxes: showing the first 150. Type a name above to focus.` : `${keep.size} boxes`;
  if (tooMany) keep = new Set([...keep].slice(0, 150));
  const nodes = D.overview.nodes.filter(g => keep.has(g.id)).map(g => {
    const n = entriesOfGroup(g.id).filter(i => handlerGroup(D.entries[i]) === g.id).length;
    return {id: g.id, label: g.label, kind: g.kind, sub: (MULTI && g.module ? g.module + " · " : "") + (n ? `${n} entry point${n > 1 ? "s" : ""} · ${base(g.file)}` : (g.file ? base(g.file) : (KIND[g.kind] || KIND.component).t)), title: g.file || g.label};
  });
  const edges = D.overview.edges.filter(([a, b]) => keep.has(a) && keep.has(b)).map(([a, b, n]) => [a, b, n > 1 ? `${n} calls` : ""]);
  drawGraph($("#ov-diagram"), nodes, edges, {edgeLabels: false, onClick: n => {
    const hasEntries = D.entries.some(e => handlerGroup(e) === n.id);
    if (hasEntries) openGroup(n.id); else showGroup(n.id);
  }});
}

// ---------- endpoints ----------
function renderEndpoints() {
  const el = $("#t-endpoints");
  const types = [...new Set(D.entries.map(e => e.type))];
  el.innerHTML = `<div class="toolbar"><input type="search" id="ep-q" placeholder="Filter by path, method, handler, file…">
    <select id="ep-t"><option value="">All types</option>${types.map(t => `<option>${esc(t)}</option>`).join("")}</select>
    <select id="ep-m"><option value="">All modules</option>${D.modules.map(m => `<option>${esc(m.name)}</option>`).join("")}</select>
    <button class="btn" id="ep-copy">Copy as Markdown</button><span class="muted small" id="ep-n"></span></div>
    <div class="note small">Paths are as declared in the code. For Spring Boot the deployed URL also has the context path per environment (see Environments). For Terraform, each root stack (where you run plan/apply) and each reusable module is an entry point.</div>
    <div class="card" style="padding:0;overflow:auto"><table><thead><tr><th>Type</th><th>Method</th><th>Path</th><th>Handler</th><th>File</th><th title="Boxes in the flow diagram: everything this entry point reaches. Helper functions (hidden in the diagram by default) are counted separately.">Flow size</th><th>Module</th></tr></thead><tbody id="ep-body"></tbody></table></div>`;
  const draw = () => {
    const q = $("#ep-q").value.toLowerCase(), t = $("#ep-t").value, m = $("#ep-m").value;
    const rows = D.entries.filter(e => (!t || e.type === t) && (!m || e.module === m) &&
      (!q || [e.method, e.path, e.symbol, e.file, e.type].join(" ").toLowerCase().includes(q)));
    $("#ep-n").textContent = `${rows.length} of ${D.entries.length}`;
    $("#ep-body").innerHTML = rows.map(e => `<tr class="click" onclick="openFlow(${e.i})"><td>${esc(e.type)}</td><td><span class="m ${esc(e.method)}">${esc(e.method)}</span></td>
      <td class="mono">${esc(e.path)}</td><td class="mono">${esc(e.symbol || "")}</td><td class="mono small">${esc(e.file)}:${e.line}</td><td title="${e.flow.nodes.length} boxes in the flow">${e.flow.nodes.length - (e.flow.helpers || []).length}${(e.flow.helpers || []).length ? `<span class="muted small"> + ${e.flow.helpers.length} helper${e.flow.helpers.length === 1 ? "" : "s"}</span>` : ""}</td><td class="small">${esc(e.module)}</td></tr>`).join("") ||
      `<tr><td colspan="7" class="empty">No entry points match.</td></tr>`;
    el._rows = rows;
  };
  ["ep-q", "ep-t", "ep-m"].forEach(id => { $("#" + id).oninput = draw; });
  $("#ep-copy").onclick = ev => copy("| Type | Method | Path | Handler | File |\n|---|---|---|---|---|\n" + el._rows.map(e => `| ${e.type} | ${e.method} | \`${e.path}\` | ${e.symbol || ""} | ${e.file}:${e.line} |`).join("\n"), ev.target);
  draw();
}

// ---------- flows ----------
let FLOW_STATE = {};
function renderFlowsShell() {
  $("#t-flows").innerHTML = `<div class="split">
    <div><div class="toolbar" style="margin-bottom:6px"><input type="search" id="fl-q" placeholder="Filter…" style="min-width:0;width:100%"></div><div class="list" id="fl-list"></div></div>
    <div><div class="crumbs" id="fl-crumbs"></div><div id="fl-head"></div><div class="toolbar" id="fl-tools"></div><div class="diagram" id="fl-diagram"><div class="empty">Pick an endpoint or route on the left, or click a box in the Overview.</div></div><div id="fl-hidden"></div><div id="fl-info"></div></div></div>`;
  $("#fl-q").oninput = renderFlowList;
  renderFlowList();
}
function renderFlowList() {
  const q = ($("#fl-q").value || "").toLowerCase();
  const groups = {};
  D.entries.forEach(e => {
    if (q && ![e.method, e.path, e.symbol, e.file].join(" ").toLowerCase().includes(q)) return;
    (groups[handlerGroup(e)] = groups[handlerGroup(e)] || []).push(e);
  });
  $("#fl-list").innerHTML = Object.entries(groups).map(([g, es]) => `<div class="grp" onclick="openGroup('${esc(g)}')" title="Show combined flow">${esc(gLabel(GROUP[g]))} <span class="muted">(${es.length})</span></div>` +
    es.map(e => `<div class="it${FLOW_STATE.entry === e.i ? " on" : ""}" onclick="openFlow(${e.i})"><span class="m ${esc(e.method)}">${esc(e.method)}</span><span class="p mono">${esc(e.path)}</span></div>`).join("")).join("") || `<div class="empty">No matches.</div>`;
}
function flowNodes(ids) {
  return ids.map(id => { const n = D.nodes[id]; const where = n.file ? `${base(n.file)}${n.line ? ":" + n.line : ""}` : ""; return {id, label: n.label, kind: n.kind, sub: [where, n.hint].filter(Boolean).join(" · ") || (KIND[n.kind] || KIND.component).t, title: (loc(n) || n.label) + (n.hint ? "\n" + n.hint : "")}; });
}
let TRAIL = [];
const ENTRY_OF_HANDLER = {};
D.entries.forEach(e => { if (e.handler && (e.type === "STACK" || e.type === "MODULE")) ENTRY_OF_HANDLER[e.handler] = e.i; });
function drill(i) { TRAIL.push(FLOW_STATE.entry); openFlow(i, true); }
window.drill = drill;
function openFlow(i, keepTrail) {
  if (!keepTrail) TRAIL = [];
  const e = D.entries[i];
  FLOW_STATE = {entry: i, group: handlerGroup(e)};
  show("flows"); closeDrawer();
  history.replaceState(null, "", "#flows:" + i);
  renderFlowList();
  const g = GROUP[handlerGroup(e)];
  const trailHtml = TRAIL.map((t, k) => `<a onclick="TRAIL=TRAIL.slice(0,${k});openFlow(${t},true)">${esc(D.entries[t].path)}</a> › `).join("");
  $("#fl-crumbs").innerHTML = `<a onclick="show('overview')">Overview</a> › ` + (TRAIL.length ? trailHtml : (g && !ENTRY_OF_HANDLER[e.handler] && ENTRY_OF_HANDLER[e.handler] !== 0 ? `<a onclick="openGroup('${esc(g.id)}')">${esc(gLabel(g))}</a> › ` : "")) + `<b>${esc(entryLabel(e))}</b>`;
  const info = Object.entries(e.info || {}).map(([k, v]) => `<div>${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("");
  $("#fl-head").innerHTML = `<div class="card" style="margin-bottom:10px"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <span class="m ${esc(e.method)}">${esc(e.method)}</span><b class="mono" style="font-size:15px">${esc(e.path)}</b><span class="tag">${esc(e.type)}</span><span class="tag">${esc(e.module)}</span>
      <span style="flex:1"></span><button class="btn" id="fl-mm">Copy as Mermaid</button><button class="btn" id="fl-tx">Copy as text</button></div>
      <div class="kv" style="margin-top:8px"><div>Declared in</div><div class="mono">${esc(e.file)}:${e.line}</div><div>Handler</div><div class="mono">${esc(e.symbol || "")}</div>${info}</div></div>`;
  const synth = !(e.type === "STACK" || e.type === "MODULE");
  const nodes = (synth ? [{id: "__entry", label: entryLabel(e), kind: "entry", sub: `${e.type} · ${base(e.file)}:${e.line}`, title: `${e.file}:${e.line}`}] : []).concat(flowNodes(e.flow.nodes));
  const edges = (e.handler && synth ? [["__entry", e.handler, ""]] : []).concat(e.flow.edges);
  const shown = renderFlow(nodes, edges, [synth ? "__entry" : e.handler], e.flow.helpers || [], n => {
    if (n.id === "__entry") return showEntry(i);
    const sub = ENTRY_OF_HANDLER[n.id];
    if (sub !== undefined && sub !== i) return drill(sub);
    showNode(n.id);
  }, {selected: synth ? null : e.handler});
  if (!synth) $("#fl-info").dataset.tf = "1";
  $("#fl-info").innerHTML = legend(nodes.map(n => n.kind)) + (!synth ? `<div class="note small">Purple boxes ending in a folder name (like <span class="mono">modules/app</span>) are module code: click one to open what that module creates. Click any other box to see where it is defined and its settings.</div>` : "") + (e.type === "ROUTE" && !e.flow.nodes.some(n => D.nodes[n].kind === "http") ? `<div class="note small">This page makes no API calls of its own: no fetch/axios call was found in it or in the files it imports. Click a box to see its code.</div>` :
      e.flow.nodes.length <= 1 ? `<div class="note small">Only the handler was found. It may call code the scanner can't follow (reflection, generated clients, dynamic wiring). Click it to open its code.</div>` : "");
  $("#fl-mm").onclick = ev => { const v = currentFlow(); copy(mermaid(v.nodes, v.edges), ev.target); };
  $("#fl-tx").onclick = ev => { const v = currentFlow(); copy(entryLabel(e) + "\n" + v.edges.map(([a, b, l]) => `  ${v.nodes.find(n => n.id === a).label} -> ${v.nodes.find(n => n.id === b).label}${l ? " [" + l + "]" : ""}`).join("\n"), ev.target); };
  window.currentFlow = () => { const hidden = SHOW_HELPERS ? new Set() : new Set(e.flow.helpers || []); return {nodes: nodes.filter(n => !hidden.has(n.id)), edges: edges.filter(([a, b]) => !hidden.has(a) && !hidden.has(b))}; };
}
window.openFlow = openFlow;
function showEntry(i) {
  const e = D.entries[i];
  openDrawer(`<div class="small muted">Entry point · ${esc(e.type)}</div><h2 style="margin:4px 0 6px" class="mono">${esc(entryLabel(e))}</h2>
    <h3>Where it is declared</h3>${locBox(e.file, e.line)}
    <div class="kv">${Object.entries(e.info || {}).map(([k, v]) => `<div>${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("")}</div>
    ${e.handler && D.nodes[e.handler] ? `<h3>Handler</h3><div class="links"><a onclick="showNode('${esc(e.handler)}')">${esc(D.nodes[e.handler].label)}</a></div>` : ""}`);
}
function openGroup(gid) {
  const g = GROUP[gid];
  if (!g) return;
  FLOW_STATE = {group: gid};
  show("flows");
  history.replaceState(null, "", "#flows:g:" + encodeURIComponent(gid));
  renderFlowList();
  const own = D.entries.filter(e => handlerGroup(e) === gid).map(e => e.i);
  const list = own.length ? own : entriesOfGroup(gid);
  $("#fl-crumbs").innerHTML = `<a onclick="show('overview')">Overview</a> › <b>${esc(gLabel(g))}</b> <span class="muted">(combined flow of ${list.length} entry point${list.length === 1 ? "" : "s"})</span>`;
  $("#fl-head").innerHTML = `<div class="card" style="margin-bottom:10px"><b>${esc(g.label)}</b> <span class="tag">${esc((KIND[g.kind] || KIND.component).t)}</span>
    <span class="muted small"> Purple boxes are entry points: click one to open its own flow. Click any other box to see where it is coded.</span>
    <div style="margin-top:6px"><button class="btn" onclick="showGroup('${esc(gid)}')">Where is ${esc(g.label)} coded?</button></div></div>`;
  const ids = new Set(), edges = [];
  const nodes = [];
  list.forEach(i => {
    const e = D.entries[i];
    if (!(e.type === "STACK" || e.type === "MODULE")) {
      nodes.push({id: "__e" + i, label: entryLabel(e), kind: "entry", sub: `${e.type} · ${base(e.file)}:${e.line}`, title: `${e.file}:${e.line}`});
      if (e.handler) edges.push(["__e" + i, e.handler, ""]);
    }
    e.flow.nodes.forEach(n => ids.add(n));
    e.flow.edges.forEach(x => edges.push(x));
  });
  const all = nodes.concat(flowNodes([...ids]));
  const helperCount = {};
  list.forEach(i => (D.entries[i].flow.helpers || []).forEach(h => { helperCount[h] = (helperCount[h] || 0) + 1; }));
  const helpers = Object.keys(helperCount).filter(h => list.every(i => !D.entries[i].flow.nodes.includes(h) || (D.entries[i].flow.helpers || []).includes(h)));
  const roots = nodes.length ? nodes.map(n => n.id) : list.map(i => D.entries[i].handler).filter(Boolean);
  const shown = renderFlow(all, edges, roots, helpers,
    n => n.id.startsWith("__e") ? openFlow(+n.id.slice(3)) : (ENTRY_OF_HANDLER[n.id] !== undefined ? openFlow(ENTRY_OF_HANDLER[n.id]) : showNode(n.id)),
    {edgeLabels: list.length < 6, selected: null});
  window.currentFlow = () => shown;
  // highlight members of this group
  $("#fl-diagram").querySelectorAll("g.node").forEach(gn => { const n = shown.nodes[+gn.dataset.i]; if (n && g.members.includes(n.id)) gn.classList.add("sel"); });
  $("#fl-info").innerHTML = legend(all.map(n => n.kind));
}
window.openGroup = openGroup;
function mermaid(nodes, edges) {
  const id = new Map(nodes.map((n, i) => [n.id, "n" + i]));
  const q = s => String(s).replace(/"/g, "'");
  return "flowchart LR\n" + nodes.map(n => `  ${id.get(n.id)}["${q(n.label)}<br/><small>${q(n.sub || "")}</small>"]`).join("\n") + "\n" +
    edges.filter(([a, b]) => id.has(a) && id.has(b)).map(([a, b, l]) => `  ${id.get(a)} -->${l ? "|" + q(l) + "|" : ""} ${id.get(b)}`).join("\n");
}

// ---------- environments ----------
const ENV_ORDER = ["default", "local", "dev", "review", "int", "test", "qa", "sit", "uat", "stage", "preprod", "perf", "sandbox", "prod"];
const envRank = e => { const i = ENV_ORDER.indexOf(e); return i < 0 ? 50 : i; };
function renderEnvs() {
  const el = $("#t-envs");
  const E = D.env, envs = E.order;
  const PIPE = D.pipelines || [];
  if (!E.families.length && !E.ci.length && !PIPE.length && !(E.tf_required || []).length) { el.innerHTML = `<div class="empty">No configuration files, pipeline or deploy environments found.</div>`; return; }
  const cell = c => c ? `<td class="v${c.own ? "" : " inh"}" title="${c.own ? "set in this environment" : "inherited from default"}">${esc(c.v)}</td>` : `<td class="muted">–</td>`;
  // key facts table
  const rows = {};
  envs.forEach(env => (E.facts[env] || []).forEach(f => {
    const k = f.module + "|" + f.key;
    rows[k] = rows[k] || {module: f.module, key: f.key, tag: f.tag, vals: {}};
    rows[k].vals[env] = {v: f.value, own: f.own};
  }));
  const factRows = Object.values(rows).sort((a, b) => (a.module + a.tag + a.key).localeCompare(b.module + b.tag + b.key));
  const pipeEnv = PIPE.filter(p => Object.keys(p.envs).length).map(p => `<h3>From the pipeline (${esc(p.files[0])})</h3>
    <p class="muted small" style="margin:0 0 6px">Environments found from stage and job names. Jobs marked "from include" are defined outside this repository${p.includes.some(i => i.type !== "local") ? " (" + esc(p.includes.filter(i => i.type !== "local").map(i => i.value.split("/").pop()).join(", ")) + ")" : ""}. See the Pipeline tab for details.</p>
    <table><thead><tr><th>Environment</th><th>Stages</th><th>Jobs in this repo</th><th>Jobs from include</th><th>Manual?</th><th>URLs and hosts</th></tr></thead><tbody>
    ${Object.entries(p.envs).sort((a, b) => envRank(a[0]) - envRank(b[0])).map(([env, v]) => `<tr><td><b>${esc(env)}</b></td><td class="mono small">${esc(v.stages.join(", ") || "–")}</td><td class="mono small">${esc(v.jobs.join(", ") || "–")}</td><td class="mono small">${esc(v.external_jobs.join(", ") || "–")}</td><td>${v.manual ? "manual" : "–"}</td><td class="v">${esc([...new Set(v.urls)].join("  ") || "–")}</td></tr>`).join("")}</tbody></table>`).join("");
  const ci = E.ci.length ? `<table><thead><tr><th>Environment</th><th>Deploy job</th><th>URL</th><th>When</th><th>GitLab name</th></tr></thead><tbody>
    ${E.ci.map(c => `<tr><td><b>${esc(c.env)}</b></td><td class="mono">${esc(c.job)}</td><td class="v">${esc(c.url || "–")}</td><td>${esc(c.when || "auto")}</td><td class="mono small">${esc(c.name)}</td></tr>`).join("")}</tbody></table>` : `<p class="muted small">No environment: blocks found in .gitlab-ci.yml.</p>`;
  const useful = E.useful.length ? `<h3>URLs to try</h3><p class="muted small" style="margin:0 0 6px">Built from the deploy URL plus the context path of that environment. Variables like $CI_COMMIT_REF_SLUG are your branch name.</p>
    <table><thead><tr><th>Environment</th><th>What</th><th>URL</th></tr></thead><tbody>${E.useful.map(u => `<tr><td>${esc(u.env)}</td><td>${esc(u.label)}</td><td class="v">${esc(u.url)}</td></tr>`).join("")}</tbody></table>` : "";
  const ph = E.placeholders.length ? `<table><thead><tr><th>Variable</th><th>Default</th><th>Used by config key</th><th>Environments</th></tr></thead><tbody>
    ${E.placeholders.map(p => `<tr><td class="mono"><b>${esc(p.name)}</b></td><td class="v">${esc(p.default == null ? "– (required)" : p.default)}</td><td class="mono small">${esc(p.used_by.join(", "))}</td><td class="small">${esc(p.envs.join(", "))}</td></tr>`).join("")}</tbody></table>` : `<p class="muted small">No \${...} placeholders found.</p>`;
  const reads = D.modules.flatMap(m => (m.env_reads || []).map(r => ({...r, module: m.name})));
  const readsT = reads.length ? `<table><thead><tr><th>Variable</th><th>Read in</th><th>Module</th></tr></thead><tbody>${reads.map(r => `<tr><td class="mono">${esc(r.name)}</td><td class="mono small">${esc(r.file)}:${r.line}</td><td class="small">${esc(r.module)}</td></tr>`).join("")}</tbody></table>` : `<p class="muted small">None found.</p>`;
  const fams = E.families.map((F, fi) => `<details class="fam"${fi < 2 ? " open" : ""}><summary>${esc(F.module)} · <span class="mono">${esc(F.family)}</span> <span class="muted small">(${F.keys.length} keys · ${F.envs.map(esc).join(", ")})</span></summary><div class="body">
      <div class="small muted" style="margin-bottom:6px">Files: ${[...new Map(F.files.map(f => [f.path + f.env, f])).values()].map(f => `<span class="mono">${esc(f.path)}</span> → <b>${esc(f.env)}</b>`).join(" · ")}</div>
      <table data-fam="${fi}"><thead><tr><th>Key</th>${F.envs.map(e => `<th>${esc(e)}</th>`).join("")}</tr></thead><tbody>
      ${F.keys.map(k => { const vals = F.envs.map(e => (F.values[e] || {})[k]); const diff = new Set(vals.map(v => v ? v.v : "")).size > 1;
        return `<tr data-k="${esc(k.toLowerCase())}" data-diff="${diff ? 1 : 0}"><td class="mono small">${esc(k)}${F.tags[k] ? `<span class="tag">${esc(F.tags[k])}</span>` : ""}</td>${vals.map(cell).join("")}</tr>`; }).join("")}
      </tbody></table></div></details>`).join("");
  el.innerHTML = `
    <div class="chips">${envs.map(e => `<span class="chip"><b>${esc(e)}</b></span>`).join("")}</div>
    <div class="note small">Italic grey values are inherited from the default file (application.yml, .env …); normal values are set in that environment's own file. Secrets are hidden.</div>
    <h2>Where each environment runs</h2><div class="card">${E.ci.length || !pipeEnv ? ci : ""}${pipeEnv}${useful}</div>
    <h2>Key values by environment</h2><p class="muted small" style="margin:0 0 6px">URLs, hosts, context paths, ports and topics found in the configuration.</p>
    <div class="card" style="padding:0;overflow:auto">${factRows.length ? `<table><thead><tr><th>Module</th><th>Key</th>${envs.map(e => `<th>${esc(e)}</th>`).join("")}</tr></thead><tbody>
      ${factRows.map(r => `<tr><td class="small">${esc(r.module)}</td><td class="mono small">${esc(r.key)}<span class="tag">${esc(r.tag)}</span></td>${envs.map(e => cell(r.vals[e])).join("")}</tr>`).join("")}</tbody></table>` : `<div class="empty">No URLs or hosts found.</div>`}</div>
    <h2>Environment variables the project needs</h2><div class="card">
      ${(E.tf_required || []).length ? `<h3 style="margin-top:0">Terraform inputs with no default</h3><p class="muted small" style="margin:0 0 6px">These must be given a value. When no .tfvars file sets one, it usually comes from a CI variable named TF_VAR_&lt;name&gt; or a -var flag.</p>
        <table><thead><tr><th>Stack</th><th>Variable</th><th>Set in</th><th>Declared</th><th>Description</th></tr></thead><tbody>${E.tf_required.map(r => `<tr><td class="mono small">${esc(r.stack)}</td><td class="mono"><b>${esc(r.name)}</b>${r.sensitive ? '<span class="tag">sensitive</span>' : ""}</td><td class="v${r.set_in.length ? "" : " inh"}">${r.set_in.length ? esc(r.set_in.join(", ")) : "not in any .tfvars: expect TF_VAR_" + esc(r.name)}</td><td class="mono small">${esc(r.declared)}</td><td class="small">${esc(r.description)}</td></tr>`).join("")}</tbody></table>` : ""}
      <h3${(E.tf_required || []).length ? "" : ' style="margin-top:0"'}>From \${...} placeholders in config</h3>${ph}<h3>Read directly in code</h3>${readsT}
      ${Object.keys(E.ci_vars).length ? `<h3>Global CI variables (.gitlab-ci.yml)</h3><div class="kv">${Object.entries(E.ci_vars).map(([k, v]) => `<div class="mono">${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("")}</div>` : ""}</div>
    <h2>All configuration</h2>
    <div class="toolbar"><input type="search" id="env-q" placeholder="Filter keys…"><label class="small"><input type="checkbox" id="env-diff"> only keys that differ between environments</label></div>
    ${fams}`;
  const filt = () => {
    const q = $("#env-q").value.toLowerCase(), d = $("#env-diff").checked;
    el.querySelectorAll("table[data-fam] tbody tr").forEach(tr => { tr.style.display = (!q || tr.dataset.k.includes(q)) && (!d || tr.dataset.diff === "1") ? "" : "none"; });
  };
  $("#env-q").oninput = filt; $("#env-diff").onchange = filt;
}

// ---------- pipeline ----------
function renderPipeline() {
  const el = $("#t-pipeline"), P = D.pipelines || [], K = D.docker || [];
  if (!P.length && !K.length) { el.innerHTML = `<div class="empty">No .gitlab-ci.yml or Dockerfile found.</div>`; return; }
  const shortInc = i => i.value.split("/").pop();
  el.innerHTML = P.map((p, pi) => {
    const remote = p.includes.filter(i => i.type !== "local");
    const inc = p.includes.length ? `<table><thead><tr><th>Type</th><th>Source</th><th>Inputs / details</th><th>Where</th></tr></thead><tbody>${p.includes.map(i => `<tr><td>${esc(i.type)}</td><td class="v">${esc(i.value)}</td><td class="small mono">${esc(Object.entries(Object.assign({}, i.inputs, i.extra)).map(([k, v]) => k + " = " + v).join("\n") || "–").replace(/\n/g, "<br>")}</td><td class="mono small">${esc(i.file)}</td></tr>`).join("")}</tbody></table>` : `<p class="muted small">No includes.</p>`;
    const extByStage = {};
    p.jobs.forEach(j => j.needs.concat(j.dependencies).forEach(n => { if (p.external_needs[n]) { (extByStage[j.stage] = extByStage[j.stage] || new Set()).add(n); } }));
    const cols = p.stages.map(st => {
      const jobs = p.jobs.map((j, ji) => [j, ji]).filter(([j]) => j.stage === st.name);
      const ext = [...(extByStage[st.name] || [])];
      return `<div class="stage"><h4>${esc(st.name)}${st.env ? `<span class="badge env">${esc(st.env)}</span>` : ""}</h4>
        <div class="muted small">${jobs.length} job${jobs.length === 1 ? "" : "s"} here${st.external ? " · jobs come from an include" : ""}</div>
        ${jobs.map(([j, ji]) => `<div class="job" onclick="showJob(${pi},${ji})"><div class="mono"><b>${esc(j.name)}</b>${j.manual ? '<span class="badge">manual</span>' : ""}</div><div class="muted small">${esc(base(j.file))}:${j.line}${j.needs.length ? " · needs " + esc(j.needs.join(", ")) : ""}</div></div>`).join("")}
        ${ext.map(n => `<div class="job ext" title="Defined outside this repository: click for what is known" onclick="showExtJob(${pi},'${esc(n).replace(/'/g, "\\'")}')"><div class="mono">${esc(n)}</div><div class="small">from include${remote.length ? ": " + esc(remote.map(shortInc).join(", ")) : ""}</div></div>`).join("")}
        ${!jobs.length && !ext.length && st.external ? `<div class="job ext" onclick="showIncludes(${pi},'${esc(st.name)}')" title="Click for details"><div class="small">Jobs defined in ${esc(remote.map(shortInc).join(", "))}</div></div>` : ""}</div>`;
    }).join(`<div class="arrow">›</div>`);
    const vars = Object.keys(p.variables).length ? `<div class="kv">${Object.entries(p.variables).map(([k, v]) => `<div class="mono">${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("")}</div>` : `<p class="muted small">None.</p>`;
    return `<h2>${esc(p.files[0])}${MULTI ? ` <span class="muted small">${esc(p.module)}</span>` : ""}</h2>
      <div class="note small">${p.stages.length} stages run left to right. ${p.jobs.length} job${p.jobs.length === 1 ? " is" : "s are"} defined in this repository (${esc(p.files.join(", "))}).
      ${remote.length ? `The other jobs come from ${remote.length === 1 ? "an include" : remote.length + " includes"} (${esc(remote.map(i => i.type + " " + shortInc(i)).join(", "))}), so their scripts are not in this repo: dashed boxes show what this repo knows about them.` : ""} Click a job for its script, rules, variables and where it is defined.</div>
      <div class="legend" style="margin:6px 0 2px"><span><i style="background:#2563eb"></i>Solid box: job defined in this repository (click for script, rules, variables)</span><span><i style="background:transparent;border:2px dashed #9333ea;width:8px;height:8px"></i>Dashed box: job defined in an include or CI/CD component, outside this repository (click for what is known about it)</span></div>
      <div class="stages">${cols}</div>
      <h3>Includes</h3><div class="card" style="padding:0;overflow:auto">${inc}</div>
      <h3>Pipeline variables</h3><div class="card">${vars}</div>`;
  }).join("") + (K.length ? `<h2>Container image (Dockerfile)</h2>` + K.map(k => `<div class="card"><div class="small muted">${esc(k.module)}</div>${locBox(k.file, k.stages[0] && k.stages[0].line)}
    <div class="kv"><div>Build stages</div><div class="mono">${k.stages.map(s => esc(s.image) + (s.name ? " (as " + esc(s.name) + ")" : "") + " · line " + s.line).join("<br>")}</div>
    <div>Ports (EXPOSE)</div><div class="mono">${esc(k.expose.join(", ") || "–")}</div>
    <div>Starts with</div><div class="mono">${esc(k.entrypoint || "")} ${esc(k.cmd || "") || "–"}</div>
    <div>Work dir</div><div class="mono">${esc(k.workdir || "–")}</div>
    <div>ENV</div><div class="mono">${k.env.map(x => esc(x.name + "=" + x.value)).join("<br>") || "–"}</div>
    <div>Build args</div><div class="mono">${k.args.map(x => esc(x.name + (x.value ? "=" + x.value : ""))).join("<br>") || "–"}</div></div></div>`).join("") : "");
}
function showJob(pi, ji) {
  const p = D.pipelines[pi], j = p.jobs[ji];
  const row = (k, v) => v ? `<div>${esc(k)}</div><div class="mono">${v}</div>` : "";
  openDrawer(`<div class="small muted">CI job · stage ${esc(j.stage)}${j.env ? " · environment " + esc(j.env) : ""}</div>
    <h2 style="margin:4px 0 6px" class="mono">${esc(j.name)}</h2>
    <h3>Where it is defined</h3>${locBox(j.file, j.line)}
    <div class="kv">${row("Runs", j.manual ? "manually (someone clicks play)" : esc(j.when || "automatically"))}
    ${row("Image", esc(j.image))}${row("Extends", esc(j.extends.join(", ")))}
    ${row("Needs", j.needs.map(n => esc(n) + (p.external_needs[n] ? " <span class='tag'>defined outside this repo</span>" : "")).join("<br>"))}
    ${row("Environment", esc([j.environment.name, j.environment.url].filter(Boolean).join(" · ")))}
    ${row("Trigger", esc(j.trigger))}${row("Artifacts", esc(j.artifacts.join(", ")))}${row("Runner tags", esc(j.tags.join(", ")))}
    ${row("Only / except", esc(j.only.concat(j.except.map(x => "not " + x)).join(", ")))}</div>
    ${j.rules.length ? `<h3>Rules (when it runs)</h3><table><thead><tr><th>if / changes</th><th>then</th></tr></thead><tbody>${j.rules.map(r => `<tr><td class="v">${esc(r.if || r.changes || r.exists || "always")}</td><td>${esc(r.when || "run")}</td></tr>`).join("")}</tbody></table>` : ""}
    ${Object.keys(j.variables).length ? `<h3>Variables</h3><div class="kv">${Object.entries(j.variables).map(([k, v]) => `<div class="mono">${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("")}</div>` : ""}
    ${j.script.length ? `<h3>Script</h3><pre>${esc(j.script.join("\n"))}</pre>` : `<p class="muted small">No script in this repo (it may come from an included template).</p>`}`);
}
window.showJob = showJob;
function compInfo(i) {
  const v = i.value.replace(/^\$CI_SERVER_FQDN\//, "").replace(/^\$CI_SERVER_HOST\//, "");
  const m = v.match(/^(.*)\/([^/@]+)@(.+)$/);
  if (i.type === "component" && m) return `Component <b>${esc(m[2])}</b>, version <b>${esc(m[3])}</b>, from the GitLab project <span class="mono">${esc(m[1])}</span>. Its jobs are usually in <span class="mono">templates/${esc(m[2])}.yml</span> (or <span class="mono">templates/${esc(m[2])}/template.yml</span>) in that project, at the tag or branch <span class="mono">${esc(m[3])}</span>.`;
  if (i.type === "project") return `File(s) <span class="mono">${esc(Object.values(i.extra).join(", ") || "?")}</span> from the GitLab project <span class="mono">${esc(i.value)}</span>.`;
  if (i.type === "remote") return `A YAML file downloaded from <span class="mono">${esc(i.value)}</span>.`;
  if (i.type === "template") return `GitLab's built-in template <span class="mono">${esc(i.value)}</span>.`;
  return esc(i.value);
}
function includeBlock(p) {
  const remote = p.includes.filter(i => i.type !== "local");
  return remote.map(i => `<div class="card" style="margin:8px 0"><div class="small">${compInfo(i)}</div>
    ${Object.keys(i.inputs).length ? `<h3>Inputs this repo passes to it</h3><div class="kv">${Object.entries(i.inputs).map(([k, v]) => `<div class="mono">${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("")}</div>` : ""}
    <div class="small muted" style="margin-top:6px">Declared in ${esc(i.file)}:${i.line}</div></div>`).join("");
}
function showExtJob(pi, name) {
  const p = D.pipelines[pi], needers = p.external_needs[name] || [];
  const stages = [...new Set(p.jobs.filter(j => needers.includes(j.name)).map(j => j.stage))];
  openDrawer(`<div class="small muted">CI job defined outside this repository</div>
    <h2 style="margin:4px 0 6px" class="mono">${esc(name)}</h2>
    <div class="note small">This job runs in your pipeline, but its script is not in this repository: it comes from an include (below). This repository only knows its name, because your own jobs list it under <span class="mono">needs</span>. To see what it really does, open the include's source, or open the job's log in any pipeline run in GitLab.</div>
    <h3>Needed by (jobs in this repo that wait for it)</h3><div class="links">${needers.map(n => { const ji = p.jobs.findIndex(j => j.name === n); return `<a onclick="showJob(${pi},${ji})">${esc(n)}</a>`; }).join("") || '<span class="muted small">None.</span>'}</div>
    ${stages.length ? `<p class="small">Probably runs in or before stage <b>${esc(stages.join(", "))}</b>.</p>` : ""}
    <h3>Where it comes from</h3>${includeBlock(p) || '<p class="muted small">No remote include found; it may come from a project setting or a parent pipeline.</p>'}`);
}
window.showExtJob = showExtJob;
function showIncludes(pi, stage) {
  const p = D.pipelines[pi];
  openDrawer(`<div class="small muted">Stage with no jobs in this repository</div>
    <h2 style="margin:4px 0 6px" class="mono">${esc(stage)}</h2>
    <div class="note small">Your <span class="mono">.gitlab-ci.yml</span> lists this stage, but none of its jobs are defined in this repository. They come from the include below. Open its source, or a pipeline run in GitLab, to see the job names and scripts.</div>
    <h3>Where the jobs come from</h3>${includeBlock(p)}`);
}
window.showIncludes = showIncludes;

// ---------- dependencies ----------
function renderDeps() {
  $("#t-deps").innerHTML = `<div class="toolbar"><input type="search" id="dp-q" placeholder="Filter dependencies…"></div>` + D.modules.map((m, mi) => `
    <h2>${esc(m.name)} <span class="muted small">${esc(m.kind_label)} · ${(m.deps || []).length} declared</span></h2>
    <div class="card" style="padding:0;overflow:auto"><table data-dp="${mi}"><thead><tr><th>Name</th><th>Version</th><th>Scope</th></tr></thead><tbody>
    ${(m.deps || []).map(d => `<tr data-k="${esc((d.name + " " + d.version).toLowerCase())}"><td class="mono">${esc(d.name)}</td><td class="mono">${esc(d.version)}</td><td class="small">${esc(d.scope)}</td></tr>`).join("") || `<tr><td colspan="3" class="muted">None found.</td></tr>`}</tbody></table></div>`).join("");
  $("#dp-q").oninput = () => { const q = $("#dp-q").value.toLowerCase(); document.querySelectorAll("table[data-dp] tbody tr").forEach(tr => { tr.style.display = !q || (tr.dataset.k || "").includes(q) ? "" : "none"; }); };
}

// ---------- prompt ----------
function renderPrompt() {
  $("#t-prompt").innerHTML = `<div class="note">The scanner extracts facts but can't explain the business purpose. Paste this prompt into Copilot (or any assistant) for a plain-English summary built only from these facts, so it can't guess.</div>
    <div class="toolbar"><button class="btn" id="pr-copy">Copy prompt</button><span class="muted small">${D.prompt.length.toLocaleString()} characters</span></div>
    <textarea readonly id="pr-text"></textarea>`;
  $("#pr-text").value = D.prompt;
  $("#pr-copy").onclick = ev => copy(D.prompt, ev.target);
}

renderOverview(); renderEndpoints(); renderFlowsShell(); renderEnvs(); renderPipeline(); renderDeps(); renderPrompt();
const h = location.hash.slice(1);
if (h.startsWith("flows:g:")) openGroup(decodeURIComponent(h.slice(8)));
else if (h.startsWith("flows:")) openFlow(+h.slice(6));
else show(TABS.some(t => t[0] === h) ? h : "overview");

</script>
</body>
</html>
'''


def render_html(data):
    tpl = HTML_TEMPLATE
    if tpl is None:
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "template.html")
        tpl = read(here)
    payload = json.dumps(data, ensure_ascii=False, default=list).replace("</", "<\\/")
    title = re.sub(r"[<>&\"]", "", data["project"])
    return tpl.replace("__TITLE__", title).replace("__DATA__", payload)


def main():
    global USE_COLOR
    sys.setrecursionlimit(20000)
    ap = argparse.ArgumentParser(description="Map a Spring Boot / React / Go project into one offline HTML page.")
    ap.add_argument("project", nargs="?", default=".", help="project folder (default: current folder)")
    ap.add_argument("-o", "--output", help="HTML file to write (default: projmap-<project>.html in the current folder)")
    ap.add_argument("--json", help="also write the raw data as JSON")
    ap.add_argument("--open", action="store_true", help="open the page in your browser when done")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()
    if args.no_color:
        USE_COLOR = False
    if os.name == "nt":
        os.system("")
    root = os.path.abspath(args.project)
    if not os.path.isdir(root):
        print(f"Not a folder: {root}")
        sys.exit(2)
    print(_c("1;36", f"projmap {VERSION}  |  {root}"))
    data = analyze(root)
    phase(6, 6, "Write the report", "One self-contained HTML page; works offline, nothing is uploaded.")
    safe = re.sub(r"[^\w.-]", "_", data["project"])
    out = args.output or f"projmap-{safe}.html"
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render_html(data))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, default=list)
        say(f"JSON: {os.path.abspath(args.json)}")
    say(_c("32", f"Report: {os.path.abspath(out)}"))
    say("Open it in your browser. Start on Overview, click a box to drill into its flow.")
    if args.open:
        webbrowser.open("file://" + os.path.abspath(out))


if __name__ == "__main__":
    main()
