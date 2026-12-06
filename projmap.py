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
import hashlib
import json
import shutil
import subprocess
import tempfile
import os
import re
import sys
import webbrowser

VERSION = "1.10"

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


PATH_ALIAS = []   # (temporary copy, real folder): files read from a temporary copy are shown with their real path


def rel(root, path):
    for tmp, real in PATH_ALIAS:
        if path == tmp or path.startswith(tmp + os.sep):
            path = real + path[len(tmp):]
            break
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

# ==========================================================================
# Exact mode: ask each ecosystem's own compiler/parser instead of reading text patterns.
# The helper programs below are embedded in this file. They never start the application or touch a
# cloud account. Only two steps download anything: terraform init -backend=false (providers and modules,
# in a temporary copy of the repo) and building HashiCorp's HCL parser once (the hcl library, via GOPROXY).
# ==========================================================================
GO_HELPER = r'''// projmap Go helper: reads a Go module with the Go compiler's own parser and type checker
// (standard library only) and prints exact facts as JSON: every function and, for every call,
// the exact function it reaches, where it is, and whether it runs in a goroutine, only under a
// condition, inside a loop or deferred. It only reads files; it never builds or runs the project.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"go/ast"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"time"
)

type Func struct {
	Pkg  string `json:"pkg"`
	Path string `json:"path"`
	Recv string `json:"recv"`
	Name string `json:"name"`
	File string `json:"file"`
	Line int    `json:"line"`
}

type Call struct {
	From  string   `json:"from"`
	To    []string `json:"to"`
	Kind  string   `json:"kind"` // direct | interface
	Line  int      `json:"line"`
	Col   int      `json:"col"`
	ELine int      `json:"eline"` // where the call finishes: calls complete (and so happen) in this order
	ECol  int      `json:"ecol"`
	Par   string   `json:"par,omitempty"`
	Cond  bool     `json:"cond,omitempty"`
	Loop  bool     `json:"loop,omitempty"`
	Defer bool     `json:"defer,omitempty"`
	Text  string   `json:"text"`
	// interface calls: implementations that exist in the module; To keeps only those whose values
	// are actually put into an interface somewhere (unused ones cannot be reached)
	AllImpls int `json:"all_impls,omitempty"`
}

type Out struct {
	Tool     string          `json:"tool"`
	Module   string          `json:"module"`
	Packages int             `json:"packages"`
	Funcs    map[string]Func `json:"funcs"`
	Calls    []Call          `json:"calls"`
	Notes    []string        `json:"notes"`
	TypeErrs int             `json:"type_errors"`
	Seconds  float64         `json:"seconds"`
}

type listPkg struct {
	ImportPath string
	Name       string
	Dir        string
	GoFiles    []string
	CgoFiles   []string
	Export     string
	Standard   bool
	Module     *struct {
		Path string
		Main bool
	}
	Error *struct{ Err string }
}

var (
	root    string
	fset    = token.NewFileSet()
	out     = Out{Funcs: map[string]Func{}}
	exports = map[string]string{}
	srcPkgs = map[string]*listPkg{}
	checked = map[string]*types.Package{}
	gcImp   types.ImporterFrom
)

func note(f string, a ...interface{}) { out.Notes = append(out.Notes, fmt.Sprintf(f, a...)) }

func goList() []*listPkg {
	cmd := exec.Command("go", "list", "-e", "-json", "-deps", "-export", "./...")
	cmd.Dir = root
	// never download anything (modules or a newer Go): use only what is already on this machine
	cmd.Env = append(os.Environ(), "GOPROXY=off", "GOTOOLCHAIN=local", "GOFLAGS=-mod=readonly")
	if _, err := os.Stat(filepath.Join(root, "vendor")); err == nil {
		cmd.Env = append(os.Environ(), "GOPROXY=off", "GOTOOLCHAIN=local", "GOFLAGS=-mod=vendor")
	}
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	data, err := cmd.Output()
	if err != nil && len(data) == 0 {
		note("go list failed: %s", firstLine(stderr.String()))
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	var res []*listPkg
	for {
		var p listPkg
		if err := dec.Decode(&p); err == io.EOF {
			break
		} else if err != nil {
			break
		}
		res = append(res, &p)
	}
	return res
}

func firstLine(s string) string {
	s = strings.TrimSpace(s)
	if i := strings.Index(s, "\n"); i > 0 {
		return s[:i]
	}
	return s
}

// importer: export data from `go list -export` first (exact types for every dependency), then
// the module's own packages from source, then an empty stand-in so checking can carry on.
type imp struct{}

func (imp) Import(path string) (*types.Package, error) { return imp{}.ImportFrom(path, "", 0) }
func (imp) ImportFrom(path, dir string, mode types.ImportMode) (*types.Package, error) {
	if path == "unsafe" {
		return types.Unsafe, nil
	}
	if p, ok := checked[path]; ok {
		return p, nil
	}
	if e, ok := exports[path]; ok && e != "" {
		p, err := gcImp.ImportFrom(path, dir, mode)
		if err == nil {
			checked[path] = p
			return p, nil
		}
	}
	if lp, ok := srcPkgs[path]; ok {
		if p := checkPkg(lp, false); p != nil {
			return p, nil
		}
	}
	name := path[strings.LastIndex(path, "/")+1:]
	p := types.NewPackage(path, strings.ReplaceAll(name, "-", "_"))
	p.MarkComplete()
	checked[path] = p
	return p, nil
}

type pkgData struct {
	lp    *listPkg
	files []*ast.File
	info  *types.Info
	pkg   *types.Package
}

var done = map[string]*pkgData{}
var inProgress = map[string]bool{}

func checkPkg(lp *listPkg, record bool) *types.Package {
	if d, ok := done[lp.ImportPath]; ok {
		return d.pkg
	}
	if inProgress[lp.ImportPath] {
		return nil
	}
	inProgress[lp.ImportPath] = true
	var files []*ast.File
	for _, f := range append(append([]string{}, lp.GoFiles...), lp.CgoFiles...) {
		af, err := parser.ParseFile(fset, filepath.Join(lp.Dir, f), nil, parser.ParseComments)
		if err == nil {
			files = append(files, af)
		}
	}
	info := &types.Info{
		Types:      map[ast.Expr]types.TypeAndValue{},
		Defs:       map[*ast.Ident]types.Object{},
		Uses:       map[*ast.Ident]types.Object{},
		Selections: map[*ast.SelectorExpr]*types.Selection{},
	}
	conf := types.Config{Importer: imp{}, Error: func(err error) { out.TypeErrs++ }, FakeImportC: true}
	pkg, _ := conf.Check(lp.ImportPath, fset, files, info)
	checked[lp.ImportPath] = pkg
	done[lp.ImportPath] = &pkgData{lp, files, info, pkg}
	return pkg
}

func rel(p string) string {
	r, err := filepath.Rel(root, p)
	if err != nil {
		return p
	}
	return filepath.ToSlash(r)
}

func funcID(fn *types.Func) string {
	if fn == nil || fn.Pkg() == nil {
		return ""
	}
	recv := ""
	if sig, ok := fn.Type().(*types.Signature); ok && sig.Recv() != nil {
		recv = typeName(sig.Recv().Type())
	}
	return fn.Pkg().Path() + "|" + recv + "|" + fn.Name()
}

func typeName(t types.Type) string {
	if p, ok := t.(*types.Pointer); ok {
		t = p.Elem()
	}
	switch n := t.(type) {
	case *types.Named:
		return n.Obj().Name()
	}
	return ""
}

func inModule(path string) bool {
	_, ok := srcPkgs[path]
	return ok
}

// all module types that have every method of the interface: the implementations a call through
// the interface can reach
var namedTypes []*types.Named

// usedAsIface: module types whose values are put into an interface somewhere in the module
// (assigned, passed, returned, stored or converted). A call through an interface can only reach
// those: the same idea as Rapid Type Analysis in golang.org/x/tools/go/callgraph/rta.
var usedAsIface = map[*types.TypeName]bool{}

func markFlow(info *types.Info, e ast.Expr, target types.Type) {
	if e == nil || target == nil {
		return
	}
	if _, ok := target.Underlying().(*types.Interface); !ok {
		return
	}
	tv, ok := info.Types[e]
	if !ok || tv.Type == nil {
		return
	}
	t := tv.Type
	if p, ok := t.(*types.Pointer); ok {
		t = p.Elem()
	}
	if n, ok := t.(*types.Named); ok {
		if _, isIface := n.Underlying().(*types.Interface); !isIface {
			usedAsIface[n.Obj()] = true
		}
	}
}

func collectFlows(d *pkgData) {
	info := d.info
	typeOf := func(e ast.Expr) types.Type {
		if tv, ok := info.Types[e]; ok {
			return tv.Type
		}
		if id, ok := e.(*ast.Ident); ok {
			if o := info.ObjectOf(id); o != nil {
				return o.Type()
			}
		}
		return nil
	}
	for _, f := range d.files {
		var sigs []*types.Signature
		var visit func(n ast.Node) bool
		visit = func(n ast.Node) bool {
			switch x := n.(type) {
			case *ast.FuncDecl:
				if o, ok := info.Defs[x.Name].(*types.Func); ok && x.Body != nil {
					sigs = append(sigs, o.Type().(*types.Signature))
					ast.Inspect(x.Body, visit)
					sigs = sigs[:len(sigs)-1]
				}
				return false
			case *ast.FuncLit:
				if s, ok := typeOf(x).(*types.Signature); ok {
					sigs = append(sigs, s)
					ast.Inspect(x.Body, visit)
					sigs = sigs[:len(sigs)-1]
				}
				return false
			case *ast.AssignStmt:
				if len(x.Lhs) == len(x.Rhs) {
					for i := range x.Lhs {
						markFlow(info, x.Rhs[i], typeOf(x.Lhs[i]))
					}
				}
			case *ast.ValueSpec:
				for i, v := range x.Values {
					if i < len(x.Names) {
						markFlow(info, v, typeOf(x.Names[i]))
					}
				}
			case *ast.ReturnStmt:
				if len(sigs) > 0 {
					res := sigs[len(sigs)-1].Results()
					if res.Len() == len(x.Results) {
						for i, r := range x.Results {
							markFlow(info, r, res.At(i).Type())
						}
					}
				}
			case *ast.SendStmt:
				if ch, ok := typeOf(x.Chan).(*types.Chan); ok {
					markFlow(info, x.Value, ch.Elem())
				}
			case *ast.CallExpr:
				ft := typeOf(x.Fun)
				if tv, ok := info.Types[x.Fun]; ok && tv.IsType() {
					if len(x.Args) == 1 {
						markFlow(info, x.Args[0], tv.Type) // explicit conversion I(x)
					}
					return true
				}
				if s, ok := ft.(*types.Signature); ok {
					ps := s.Params()
					for i, a := range x.Args {
						var pt types.Type
						if s.Variadic() && i >= ps.Len()-1 {
							if sl, ok := ps.At(ps.Len() - 1).Type().(*types.Slice); ok {
								pt = sl.Elem()
							}
						} else if i < ps.Len() {
							pt = ps.At(i).Type()
						}
						markFlow(info, a, pt)
					}
				} else {
					// builtins such as append: elements flow into the slice's element type
					if id, ok := x.Fun.(*ast.Ident); ok && id.Name == "append" && len(x.Args) > 1 {
						if sl, ok := typeOf(x.Args[0]).(*types.Slice); ok {
							for _, a := range x.Args[1:] {
								markFlow(info, a, sl.Elem())
							}
						}
					}
				}
			case *ast.CompositeLit:
				t := typeOf(x)
				if t == nil {
					return true
				}
				switch u := t.Underlying().(type) {
				case *types.Struct:
					for i, el := range x.Elts {
						if kv, ok := el.(*ast.KeyValueExpr); ok {
							if k, ok := kv.Key.(*ast.Ident); ok {
								for j := 0; j < u.NumFields(); j++ {
									if u.Field(j).Name() == k.Name {
										markFlow(info, kv.Value, u.Field(j).Type())
									}
								}
							}
						} else if i < u.NumFields() {
							markFlow(info, el, u.Field(i).Type())
						}
					}
				case *types.Slice, *types.Array, *types.Map:
					var elem types.Type
					switch v := u.(type) {
					case *types.Slice:
						elem = v.Elem()
					case *types.Array:
						elem = v.Elem()
					case *types.Map:
						elem = v.Elem()
					}
					for _, el := range x.Elts {
						if kv, ok := el.(*ast.KeyValueExpr); ok {
							el = kv.Value
						}
						markFlow(info, el, elem)
					}
				}
			}
			return true
		}
		for _, decl := range f.Decls {
			ast.Inspect(decl, visit)
		}
	}
}

// implsOf returns (implementations a call can reach, number of implementations before narrowing)
func implsOf(iface *types.Interface, method string) ([]string, int) {
	all, used := implsAll(iface, method, false), implsAll(iface, method, true)
	if len(used) == 0 {
		return all, len(all)
	}
	return used, len(all)
}

func implsAll(iface *types.Interface, method string, onlyUsed bool) []string {
	var res []string
	for _, n := range namedTypes {
		if _, isIface := n.Underlying().(*types.Interface); isIface {
			continue
		}
		if onlyUsed && !usedAsIface[n.Obj()] {
			continue
		}
		ok := types.Implements(n, iface) || types.Implements(types.NewPointer(n), iface)
		if !ok {
			ok = hasAllMethods(n, iface)
		}
		if !ok {
			continue
		}
		obj, _, _ := types.LookupFieldOrMethod(types.NewPointer(n), true, n.Obj().Pkg(), method)
		if fn, isFn := obj.(*types.Func); isFn {
			if id := funcID(fn); id != "" {
				res = append(res, id)
			}
		}
	}
	sort.Strings(res)
	return res
}

func hasAllMethods(n *types.Named, iface *types.Interface) bool {
	ms := types.NewMethodSet(types.NewPointer(n))
	for i := 0; i < iface.NumMethods(); i++ {
		m := iface.Method(i)
		sel := ms.Lookup(n.Obj().Pkg(), m.Name())
		if sel == nil {
			// look by name only (the interface may come from another copy of the package)
			found := false
			for j := 0; j < ms.Len(); j++ {
				if ms.At(j).Obj().Name() == m.Name() {
					found = true
					break
				}
			}
			if !found {
				return false
			}
		}
	}
	return iface.NumMethods() > 0
}

type walker struct {
	d      *pkgData
	from   string
	stack  []ast.Node
	waits  []token.Pos // positions of .Wait() calls in this function
	src    []byte
	parent map[ast.Node]ast.Node
}

func (w *walker) groupFor(pos token.Pos) string {
	for _, wp := range w.waits {
		if wp > pos {
			return fmt.Sprintf("wait@%d", fset.Position(wp).Line)
		}
	}
	return ""
}

func run() {
	start := time.Now()
	pkgs := goList()
	for _, p := range pkgs {
		if p.Export != "" {
			exports[p.ImportPath] = p.Export
		}
		if p.Module != nil && p.Module.Main && !p.Standard && p.Dir != "" {
			srcPkgs[p.ImportPath] = p
			out.Module = p.Module.Path
		}
	}
	lookup := func(path string) (io.ReadCloser, error) {
		if e, ok := exports[path]; ok {
			return os.Open(e)
		}
		return nil, fmt.Errorf("no export data for %s", path)
	}
	gcImp = importer.ForCompiler(fset, "gc", lookup).(types.ImporterFrom)
	if len(srcPkgs) == 0 {
		// no go.mod or go list unavailable: read every folder as a package, imports stay unknown
		note("module information not available; reading folders directly")
		filepath.Walk(root, func(p string, info os.FileInfo, err error) error {
			if err != nil {
				return nil
			}
			if info.IsDir() {
				b := info.Name()
				if b == "vendor" || b == "testdata" || strings.HasPrefix(b, ".") && p != root {
					return filepath.SkipDir
				}
				var gofiles []string
				ents, _ := os.ReadDir(p)
				for _, e := range ents {
					if strings.HasSuffix(e.Name(), ".go") && !strings.HasSuffix(e.Name(), "_test.go") {
						gofiles = append(gofiles, e.Name())
					}
				}
				if len(gofiles) > 0 {
					ip := "local/" + rel(p)
					srcPkgs[ip] = &listPkg{ImportPath: ip, Dir: p, GoFiles: gofiles}
				}
			}
			return nil
		})
	}
	// the module's own packages are always checked from source (exact positions, every call)
	for path := range exports {
		if _, own := srcPkgs[path]; own {
			delete(exports, path)
		}
	}
	paths := make([]string, 0, len(srcPkgs))
	for p := range srcPkgs {
		paths = append(paths, p)
	}
	sort.Strings(paths)
	for _, p := range paths {
		checkPkg(srcPkgs[p], true)
	}
	out.Packages = len(paths)
	for _, p := range paths {
		if d := done[p]; d != nil && d.info != nil {
			collectFlows(d)
		}
	}
	for _, p := range paths {
		d := done[p]
		if d == nil || d.pkg == nil {
			continue
		}
		sc := d.pkg.Scope()
		for _, nm := range sc.Names() {
			if tn, ok := sc.Lookup(nm).(*types.TypeName); ok {
				if n, ok := tn.Type().(*types.Named); ok {
					namedTypes = append(namedTypes, n)
				}
			}
		}
	}
	for _, p := range paths {
		d := done[p]
		if d == nil {
			continue
		}
		for _, f := range d.files {
			fname := fset.Position(f.Pos()).Filename
			src, _ := os.ReadFile(fname)
			for _, decl := range f.Decls {
				fd, ok := decl.(*ast.FuncDecl)
				if !ok || fd.Body == nil {
					continue
				}
				obj, _ := d.info.Defs[fd.Name].(*types.Func)
				if obj == nil {
					continue
				}
				id := funcID(obj)
				recv := ""
				if fd.Recv != nil && len(fd.Recv.List) > 0 {
					recv = typeName(d.info.Types[fd.Recv.List[0].Type].Type)
				}
				out.Funcs[id] = Func{Pkg: d.pkg.Name(), Path: d.pkg.Path(), Recv: recv, Name: fd.Name.Name,
					File: rel(fname), Line: fset.Position(fd.Pos()).Line}
				w := &walker{d: d, from: id, src: src}
				ast.Inspect(fd.Body, func(n ast.Node) bool {
					if ce, ok := n.(*ast.CallExpr); ok {
						if se, ok := ce.Fun.(*ast.SelectorExpr); ok && se.Sel.Name == "Wait" {
							w.waits = append(w.waits, ce.Pos())
						}
					}
					return true
				})
				w.walk(fd.Body, ctx{})
			}
		}
	}
	out.Seconds = time.Since(start).Seconds()
}

type ctx struct {
	par   string
	cond  bool
	loop  bool
	defer_ bool
}

func (w *walker) walk(n ast.Node, c ctx) {
	if n == nil {
		return
	}
	switch x := n.(type) {
	case *ast.GoStmt:
		g := w.groupFor(x.Pos())
		if g == "" {
			g = fmt.Sprintf("go@%d", fset.Position(x.Pos()).Line)
		}
		c2 := c
		c2.par = g
		w.walk(x.Call, c2)
		return
	case *ast.DeferStmt:
		c2 := c
		c2.defer_ = true
		w.walk(x.Call, c2)
		return
	case *ast.IfStmt:
		w.walk(x.Init, c)
		w.walk(x.Cond, c)
		c2 := c
		c2.cond = true
		w.walk(x.Body, c2)
		w.walk(x.Else, c2)
		return
	case *ast.SwitchStmt:
		w.walk(x.Init, c)
		w.walk(x.Tag, c)
		c2 := c
		c2.cond = true
		w.walk(x.Body, c2)
		return
	case *ast.TypeSwitchStmt:
		w.walk(x.Init, c)
		w.walk(x.Assign, c)
		c2 := c
		c2.cond = true
		w.walk(x.Body, c2)
		return
	case *ast.SelectStmt:
		c2 := c
		c2.cond = true
		w.walk(x.Body, c2)
		return
	case *ast.ForStmt:
		w.walk(x.Init, c)
		w.walk(x.Cond, c)
		c2 := c
		c2.loop = true
		w.walk(x.Post, c2)
		w.walk(x.Body, c2)
		return
	case *ast.RangeStmt:
		w.walk(x.X, c)
		c2 := c
		c2.loop = true
		w.walk(x.Body, c2)
		return
	case *ast.CallExpr:
		// errgroup.Go(func...), or any .Go(func) on a group: the function runs in parallel
		if se, ok := x.Fun.(*ast.SelectorExpr); ok && se.Sel.Name == "Go" && len(x.Args) == 1 {
			if _, isLit := x.Args[0].(*ast.FuncLit); isLit {
				g := w.groupFor(x.Pos())
				if g == "" {
					g = fmt.Sprintf("go@%d", fset.Position(x.Pos()).Line)
				}
				c2 := c
				c2.par = g
				w.walk(x.Fun, c)
				w.walk(x.Args[0], c2)
				return
			}
		}
		w.record(x, c)
		w.walk(x.Fun, c)
		for _, a := range x.Args {
			w.walk(a, c)
		}
		return
	}
	// generic traversal of children
	ast.Inspect(n, func(ch ast.Node) bool {
		if ch == n {
			return true
		}
		if ch != nil {
			w.walk(ch, c)
		}
		return false
	})
}

func (w *walker) record(ce *ast.CallExpr, c ctx) {
	info := w.d.info
	var obj types.Object
	var isIface bool
	var recvIface *types.Interface
	fun := ce.Fun
	for {
		if p, ok := fun.(*ast.ParenExpr); ok {
			fun = p.X
		} else {
			break
		}
	}
	switch f := fun.(type) {
	case *ast.Ident:
		obj = info.Uses[f]
	case *ast.SelectorExpr:
		if sel, ok := info.Selections[f]; ok {
			obj = sel.Obj()
			rt := sel.Recv()
			if p, ok := rt.(*types.Pointer); ok {
				rt = p.Elem()
			}
			if it, ok := rt.Underlying().(*types.Interface); ok {
				isIface = true
				recvIface = it
			}
		} else {
			obj = info.Uses[f.Sel]
		}
	case *ast.IndexExpr: // generic function call f[T](...)
		if id, ok := f.X.(*ast.Ident); ok {
			obj = info.Uses[id]
		}
	}
	fn, ok := obj.(*types.Func)
	if !ok || fn.Pkg() == nil || !inModule(fn.Pkg().Path()) {
		return
	}
	pos := fset.Position(ce.Pos())
	text := ""
	if s, e := fset.Position(ce.Pos()).Offset, fset.Position(ce.End()).Offset; e > s && e <= len(w.src) {
		text = string(w.src[s:e])
		if len(text) > 120 {
			text = text[:120]
		}
	}
	call := Call{From: w.from, Kind: "direct", Line: pos.Line, Col: pos.Column, ELine: fset.Position(ce.End()).Line, ECol: fset.Position(ce.End()).Column, Par: c.par, Cond: c.cond,
		Loop: c.loop, Defer: c.defer_, Text: text}
	if isIface {
		call.Kind = "interface"
		call.To, call.AllImpls = implsOf(recvIface, fn.Name())
		if len(call.To) == 0 {
			call.To = []string{funcID(fn)}
		}
	} else {
		call.To = []string{funcID(fn)}
	}
	out.Calls = append(out.Calls, call)
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: go_helper <module dir>")
		os.Exit(2)
	}
	root, _ = filepath.Abs(os.Args[1])
	out.Tool = "go/types " + runtime.Version()
	run()
	enc := json.NewEncoder(os.Stdout)
	enc.Encode(out)
}
'''
JAVA_HELPER = r'''// projmap Java helper: reads a Spring Boot (or any Java) project with the Java compiler's own
// parser and type checker (javac, part of every JDK) and prints exact facts as JSON: classes,
// annotations with their real values (constants resolved), and for every call the exact method
// it reaches, where it is, and whether it runs in parallel, only under a condition or in a loop.
// It only reads files: nothing is compiled into the project, started or downloaded.
// Run: java JavaHelper.java <project dir> [classpath file]
import com.sun.source.tree.*;
import com.sun.source.util.*;

import javax.lang.model.element.*;
import javax.lang.model.type.*;
import javax.tools.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.stream.*;

public class JavaHelper {
    static Path root;
    static Trees trees;
    static SourcePositions sp;
    static Set<String> localTypes = new HashSet<>();
    static Map<String, List<String>> implsOf = new HashMap<>();
    static StringBuilder calls = new StringBuilder();
    static StringBuilder classes = new StringBuilder();
    static int nCalls = 0, nClasses = 0, nMethods = 0, errors = 0;

    public static void main(String[] args) throws Exception {
        long t0 = System.currentTimeMillis();
        root = Paths.get(args[0]).toAbsolutePath().normalize();
        String cp = "";
        if (args.length > 1 && !args[1].isEmpty()) cp = new String(Files.readAllBytes(Paths.get(args[1])), StandardCharsets.UTF_8).trim();
        List<File> files;
        try (Stream<Path> s = Files.walk(root)) {
            files = s.filter(p -> p.toString().endsWith(".java"))
                    .filter(p -> { String r = root.relativize(p).toString().replace('\\', '/');
                        return !r.contains("/test/") && !r.startsWith("test/") && !r.contains("/node_modules/")
                                && !r.contains("/.git/") && !r.contains("/.gradle/"); })
                    .map(Path::toFile).collect(Collectors.toList());
        }
        JavaCompiler jc = ToolProvider.getSystemJavaCompiler();
        if (jc == null) { System.out.println("{\"error\":\"no java compiler (a JRE, not a JDK)\"}"); return; }
        DiagnosticCollector<JavaFileObject> diags = new DiagnosticCollector<>();
        StandardJavaFileManager fm = jc.getStandardFileManager(diags, null, StandardCharsets.UTF_8);
        List<String> opts = new ArrayList<>(Arrays.asList("-proc:none", "-implicit:none", "-Xlint:none", "-nowarn", "-Xmaxerrs", "100000"));
        if (!cp.isEmpty()) { opts.add("-cp"); opts.add(cp); }
        JavacTask task = (JavacTask) jc.getTask(null, fm, diags, opts, null, fm.getJavaFileObjectsFromFiles(files));
        trees = Trees.instance(task);
        sp = trees.getSourcePositions();
        List<CompilationUnitTree> units = new ArrayList<>();
        for (CompilationUnitTree u : task.parse()) units.add(u);
        try { task.analyze(); } catch (Throwable e) { /* keep what was attributed */ }
        for (Diagnostic<?> d : diags.getDiagnostics()) if (d.getKind() == Diagnostic.Kind.ERROR) errors++;
        // pass 1: local types and who implements what
        for (CompilationUnitTree u : units) {
            new TreePathScanner<Void, Void>() {
                @Override public Void visitClass(ClassTree ct, Void v) {
                    Element e = trees.getElement(getCurrentPath());
                    if (e instanceof TypeElement) localTypes.add(((TypeElement) e).getQualifiedName().toString());
                    return super.visitClass(ct, v);
                }
            }.scan(u, null);
        }
        for (CompilationUnitTree u : units) {
            new TreePathScanner<Void, Void>() {
                @Override public Void visitClass(ClassTree ct, Void v) {
                    Element e = trees.getElement(getCurrentPath());
                    if (e instanceof TypeElement) {
                        TypeElement te = (TypeElement) e;
                        for (String s : allSupers(te, new HashSet<>()))
                            if (te.getKind() != ElementKind.INTERFACE && !te.getModifiers().contains(Modifier.ABSTRACT))
                                implsOf.computeIfAbsent(s, k -> new ArrayList<>()).add(te.getQualifiedName().toString());
                    }
                    return super.visitClass(ct, v);
                }
            }.scan(u, null);
        }
        // pass 2: classes, methods and calls
        for (CompilationUnitTree u : units) scanUnit(u);
        StringBuilder out = new StringBuilder();
        out.append("{\"tool\":").append(q("javac " + System.getProperty("java.version")))
           .append(",\"files\":").append(files.size()).append(",\"classpath\":").append(!cp.isEmpty())
           .append(",\"errors\":").append(errors).append(",\"seconds\":").append((System.currentTimeMillis() - t0) / 1000.0)
           .append(",\"classes\":{").append(classes).append("},\"calls\":[").append(calls).append("]}");
        PrintStream ps = new PrintStream(new FileOutputStream(FileDescriptor.out), true, "UTF-8");
        ps.println(out);
    }

    static Set<String> allSupers(TypeElement te, Set<String> seen) {
        Set<String> res = new LinkedHashSet<>();
        List<TypeMirror> sups = new ArrayList<>(te.getInterfaces());
        sups.add(te.getSuperclass());
        for (TypeMirror tm : sups) {
            if (!(tm instanceof DeclaredType)) continue;
            Element se = ((DeclaredType) tm).asElement();
            if (!(se instanceof TypeElement)) continue;
            String n = ((TypeElement) se).getQualifiedName().toString();
            if (!seen.add(n)) continue;
            res.add(n);
            res.addAll(allSupers((TypeElement) se, seen));
        }
        return res;
    }

    static String q(String s) {
        if (s == null) return "null";
        StringBuilder b = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            if (c == '"' || c == '\\') b.append('\\').append(c);
            else if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        return b.append('"').toString();
    }

    static String annsJson(Element e, List<? extends AnnotationTree> treesList, CompilationUnitTree u) {
        // annotation values: real values from the compiler (constants resolved) when the annotation
        // type is known, otherwise the source text of each argument
        StringBuilder b = new StringBuilder("{");
        boolean first = true;
        Set<String> done = new HashSet<>();
        if (e != null) {
            for (AnnotationMirror am : e.getAnnotationMirrors()) {
                Element ae = am.getAnnotationType().asElement();
                String name = ae.getSimpleName().toString();
                if (am.getAnnotationType().getKind() == TypeKind.ERROR) continue;
                done.add(name);
                if (!first) b.append(',');
                first = false;
                b.append(q(name)).append(":{");
                boolean f2 = true;
                for (Map.Entry<? extends ExecutableElement, ? extends AnnotationValue> en : am.getElementValues().entrySet()) {
                    if (!f2) b.append(',');
                    f2 = false;
                    b.append(q(en.getKey().getSimpleName().toString())).append(':').append(valJson(en.getValue().getValue()));
                }
                b.append('}');
            }
        }
        for (AnnotationTree at : treesList) {
            String name = at.getAnnotationType().toString();
            name = name.substring(name.lastIndexOf('.') + 1);
            if (done.contains(name)) continue;
            if (!first) b.append(',');
            first = false;
            // the annotation type is unknown (library not on the classpath), but its arguments can
            // still be worked out: literals, and constants defined in the project
            b.append(q(name)).append(":{\"_src\":").append(q(at.toString()));
            for (ExpressionTree arg : at.getArguments()) {
                String an = "value";
                ExpressionTree ex = arg;
                if (arg instanceof AssignmentTree) {
                    an = ((AssignmentTree) arg).getVariable().toString();
                    ex = ((AssignmentTree) arg).getExpression();
                }
                Object val = evalConst(u, ex);
                if (val != null) b.append(',').append(q(an)).append(':').append(valJson(val));
            }
            b.append('}');
        }
        return b.append('}').toString();
    }

    static Object evalConst(CompilationUnitTree u, ExpressionTree ex) {
        if (ex instanceof ParenthesizedTree) return evalConst(u, ((ParenthesizedTree) ex).getExpression());
        if (ex instanceof LiteralTree) return ((LiteralTree) ex).getValue();
        if (ex instanceof NewArrayTree) {
            List<Object> l = new ArrayList<>();
            if (((NewArrayTree) ex).getInitializers() != null)
                for (ExpressionTree e : ((NewArrayTree) ex).getInitializers()) { Object v = evalConst(u, e); if (v != null) l.add(v); }
            return l;
        }
        if (ex instanceof BinaryTree && ex.getKind() == Tree.Kind.PLUS) {
            Object a = evalConst(u, ((BinaryTree) ex).getLeftOperand()), c = evalConst(u, ((BinaryTree) ex).getRightOperand());
            return a != null && c != null ? String.valueOf(a) + c : null;
        }
        if (ex instanceof IdentifierTree || ex instanceof MemberSelectTree) {
            try {
                Element e = trees.getElement(TreePath.getPath(u, ex));
                if (e instanceof VariableElement) {
                    Object cv = ((VariableElement) e).getConstantValue();
                    if (cv != null) return cv;
                    if (e.getKind() == ElementKind.ENUM_CONSTANT) return e.getSimpleName().toString();
                }
            } catch (Throwable t) { /* unknown */ }
            if (ex instanceof MemberSelectTree) return ((MemberSelectTree) ex).getIdentifier().toString();
        }
        return null;
    }

    static String valJson(Object v) {
        if (v instanceof List) {
            StringBuilder b = new StringBuilder("[");
            boolean f = true;
            for (Object o : (List<?>) v) {
                if (!f) b.append(',');
                f = false;
                b.append(valJson(o instanceof AnnotationValue ? ((AnnotationValue) o).getValue() : o));
            }
            return b.append(']').toString();
        }
        if (v instanceof VariableElement) return q(((VariableElement) v).getSimpleName().toString());   // enum constant
        if (v instanceof TypeMirror) return q(v.toString());
        if (v instanceof AnnotationMirror) return q(v.toString());
        return q(String.valueOf(v));
    }

    static int line(CompilationUnitTree u, Tree t) { return (int) u.getLineMap().getLineNumber(sp.getStartPosition(u, t)); }
    static int col(CompilationUnitTree u, Tree t) { return (int) u.getLineMap().getColumnNumber(sp.getStartPosition(u, t)); }
    static int eline(CompilationUnitTree u, Tree t) { return (int) u.getLineMap().getLineNumber(sp.getEndPosition(u, t)); }
    static int ecol(CompilationUnitTree u, Tree t) { return (int) u.getLineMap().getColumnNumber(sp.getEndPosition(u, t)); }

    static String typeName(TypeMirror tm) {
        if (tm instanceof DeclaredType) {
            Element e = ((DeclaredType) tm).asElement();
            if (e instanceof TypeElement) return ((TypeElement) e).getQualifiedName().toString();
        }
        return null;
    }

    static final Set<String> ASYNC = new HashSet<>(Arrays.asList("supplyAsync", "runAsync", "submit", "execute",
            "invokeAll", "invokeAny", "schedule", "zip", "merge", "when", "fromCallable"));
    static final Set<String> WAITS = new HashSet<>(Arrays.asList("allOf", "anyOf", "join", "invokeAll", "block", "awaitTermination"));
    static final Set<String> STREAM_LOOPS = new HashSet<>(Arrays.asList("forEach", "map", "flatMap", "filter", "peek",
            "anyMatch", "allMatch", "noneMatch", "forEachOrdered", "mapToInt", "mapToLong", "mapToObj", "reduce", "collect"));

    static void scanUnit(CompilationUnitTree u) {
        String rel = root.relativize(Paths.get(u.getSourceFile().toUri())).toString().replace('\\', '/');
        new TreePathScanner<Void, Void>() {
            Deque<String> cls = new ArrayDeque<>();
            String method = null;
            List<long[]> waitPos = new ArrayList<>();

            @Override public Void visitClass(ClassTree ct, Void v) {
                Element e = trees.getElement(getCurrentPath());
                if (!(e instanceof TypeElement)) return super.visitClass(ct, v);
                TypeElement te = (TypeElement) e;
                String fqn = te.getQualifiedName().toString();
                if (nClasses++ > 0) classes.append(',');
                StringBuilder sup = new StringBuilder();
                for (String s : allSupers(te, new HashSet<>())) { if (sup.length() > 0) sup.append(','); sup.append(q(s)); }
                StringBuilder fields = new StringBuilder();
                StringBuilder meths = new StringBuilder();
                for (Tree m : ct.getMembers()) {
                    TreePath mp = new TreePath(getCurrentPath(), m);
                    if (m instanceof VariableTree) {
                        VariableTree vt = (VariableTree) m;
                        Element fe = trees.getElement(mp);
                        String tn = fe != null ? typeName(fe.asType()) : null;
                        if (fields.length() > 0) fields.append(',');
                        fields.append(q(vt.getName().toString())).append(":{\"type\":").append(q(tn != null ? tn : vt.getType().toString()))
                              .append(",\"anns\":").append(annsJson(fe, vt.getModifiers().getAnnotations(), u)).append('}');
                    } else if (m instanceof MethodTree) {
                        MethodTree mt = (MethodTree) m;
                        Element me = trees.getElement(mp);
                        if (meths.length() > 0) meths.append(',');
                        nMethods++;
                        meths.append("{\"name\":").append(q(mt.getName().toString())).append(",\"line\":").append(line(u, mt))
                             .append(",\"anns\":").append(annsJson(me, mt.getModifiers().getAnnotations(), u)).append('}');
                    }
                }
                classes.append(q(fqn)).append(":{\"name\":").append(q(te.getSimpleName().toString()))
                       .append(",\"file\":").append(q(rel)).append(",\"line\":").append(line(u, ct))
                       .append(",\"kind\":").append(q(te.getKind().toString().toLowerCase()))
                       .append(",\"supers\":[").append(sup).append("],\"anns\":").append(annsJson(te, ct.getModifiers().getAnnotations(), u))
                       .append(",\"fields\":{").append(fields).append("},\"methods\":[").append(meths).append("]}");
                cls.push(fqn);
                Void r = super.visitClass(ct, v);
                cls.pop();
                return r;
            }

            @Override public Void visitMethod(MethodTree mt, Void v) {
                String prev = method;
                List<long[]> prevW = waitPos;
                method = cls.peek() + "#" + mt.getName();
                waitPos = new ArrayList<>();
                if (mt.getBody() != null) {
                    new TreeScanner<Void, Void>() {
                        @Override public Void visitMethodInvocation(MethodInvocationTree mi, Void x) {
                            String n = name(mi);
                            if (WAITS.contains(n)) waitPos.add(new long[]{sp.getStartPosition(u, mi), line(u, mi)});
                            return super.visitMethodInvocation(mi, x);
                        }
                    }.scan(mt.getBody(), null);
                }
                Void r = super.visitMethod(mt, v);
                method = prev;
                waitPos = prevW;
                return r;
            }

            String name(MethodInvocationTree mi) {
                ExpressionTree s = mi.getMethodSelect();
                if (s instanceof MemberSelectTree) return ((MemberSelectTree) s).getIdentifier().toString();
                if (s instanceof IdentifierTree) return ((IdentifierTree) s).getName().toString();
                return "";
            }

            @Override public Void visitMethodInvocation(MethodInvocationTree mi, Void v) {
                record(mi, mi.getMethodSelect());
                return super.visitMethodInvocation(mi, v);
            }

            @Override public Void visitMemberReference(MemberReferenceTree mr, Void v) {
                record(mr, mr.getQualifierExpression());
                return super.visitMemberReference(mr, v);
            }

            void record(ExpressionTree call, ExpressionTree sel) {
                if (method == null) return;
                Element el = trees.getElement(getCurrentPath());
                ExecutableElement ee = el instanceof ExecutableElement ? (ExecutableElement) el : null;
                if (ee != null && ee.getKind() == ElementKind.CONSTRUCTOR) return;
                Element owner = ee != null ? ee.getEnclosingElement() : null;
                String ownerName = owner instanceof TypeElement ? ((TypeElement) owner).getQualifiedName().toString() : null;
                // inherited methods (repository.save() from JpaRepository): use the receiver's own type
                String recvName = null;
                ExpressionTree recv = null;
                if (call instanceof MethodInvocationTree && sel instanceof MemberSelectTree) recv = ((MemberSelectTree) sel).getExpression();
                if (call instanceof MemberReferenceTree) recv = sel;
                if (recv != null) {
                    TypeMirror rt = trees.getTypeMirror(new TreePath(getCurrentPath(), recv));
                    if (rt != null) recvName = typeName(rt);
                }
                String target = ownerName != null && localTypes.contains(ownerName) ? ownerName
                        : (recvName != null && localTypes.contains(recvName) ? recvName : null);
                if (target == null) return;
                // a method the compiler could not find (it comes from a library missing from the
                // classpath, e.g. JpaRepository.save): the receiver's type is still exact
                String mname = ee != null ? ee.getSimpleName().toString()
                        : (call instanceof MethodInvocationTree && sel instanceof MemberSelectTree ? ((MemberSelectTree) sel).getIdentifier().toString()
                        : call instanceof MemberReferenceTree ? ((MemberReferenceTree) call).getName().toString() : null);
                if (mname == null) return;
                List<String> tos = new ArrayList<>();
                String kind = "direct";
                List<String> impls = implsOf.get(target);
                boolean isIface = false;
                Element te = owner;
                if (target.equals(recvName) && recvName != null && !recvName.equals(ownerName)) te = null;
                TypeElement tt = te instanceof TypeElement ? (TypeElement) te : null;
                if (tt == null || !((TypeElement) tt).getQualifiedName().toString().equals(target)) tt = null;
                if (tt != null) isIface = tt.getKind() == ElementKind.INTERFACE;
                else isIface = impls != null && !impls.isEmpty();
                if (isIface && impls != null && !impls.isEmpty() && (ee == null || !ee.getModifiers().contains(Modifier.STATIC))) {
                    kind = "interface";
                    for (String i : impls) tos.add(i + "#" + mname);
                } else tos.add(target + "#" + mname);
                // context: parallel / condition / loop / lambda in a stream
                String par = null;
                boolean cond = false, loop = false;
                Tree child = null;
                for (TreePath p = getCurrentPath(); p != null; p = p.getParentPath()) {
                    Tree t = p.getLeaf();
                    if (t instanceof MethodTree || t instanceof ClassTree) break;
                    if (t instanceof IfTree && child != null && child != ((IfTree) t).getCondition()) cond = true;
                    if (t instanceof ConditionalExpressionTree && child != null && child != ((ConditionalExpressionTree) t).getCondition()) cond = true;
                    if (t instanceof CaseTree || t instanceof CatchTree) cond = true;
                    if (t instanceof ForLoopTree || t instanceof EnhancedForLoopTree || t instanceof WhileLoopTree || t instanceof DoWhileLoopTree) {
                        if (child != null && (t instanceof EnhancedForLoopTree ? child == ((EnhancedForLoopTree) t).getStatement()
                                : t instanceof ForLoopTree ? child == ((ForLoopTree) t).getStatement()
                                : t instanceof WhileLoopTree ? child == ((WhileLoopTree) t).getStatement()
                                : true)) loop = true;
                    }
                    if (t instanceof LambdaExpressionTree || t instanceof MemberReferenceTree) {
                        Tree parent = p.getParentPath() != null ? p.getParentPath().getLeaf() : null;
                        if (parent instanceof MethodInvocationTree) {
                            String pn = name((MethodInvocationTree) parent);
                            if (ASYNC.contains(pn) && par == null) {
                                long pos = sp.getStartPosition(u, parent);
                                String g = null;
                                for (long[] w : waitPos) if (w[0] > pos) { g = "wait@" + w[1]; break; }
                                par = g != null ? g : "async@" + line(u, parent);
                            }
                            if (STREAM_LOOPS.contains(pn)) loop = true;
                            if ("parallelStream".equals(pn)) par = "par@" + line(u, parent);
                        }
                    }
                    if (t instanceof MethodInvocationTree && t != call) {
                        ExpressionTree ms = ((MethodInvocationTree) t).getMethodSelect();
                        if (ms.toString().contains("parallelStream()") && par == null) par = "par@" + line(u, t);
                    }
                    child = t;
                }
                // @Async on the target: runs on another thread, the caller does not wait
                if (ee != null && ee.getAnnotationMirrors().stream().anyMatch(a -> a.getAnnotationType().toString().endsWith(".Async"))) {
                    if (par == null) par = "async@" + line(u, call);
                }
                if (nCalls++ > 0) calls.append(',');
                calls.append("{\"from\":").append(q(method)).append(",\"to\":[");
                for (int i = 0; i < tos.size(); i++) { if (i > 0) calls.append(','); calls.append(q(tos.get(i))); }
                String txt = call.toString().replace('\n', ' ');
                if (txt.length() > 120) txt = txt.substring(0, 120);
                calls.append("],\"kind\":").append(q(kind)).append(",\"line\":").append(line(u, call)).append(",\"col\":").append(col(u, call))
                     .append(",\"eline\":").append(eline(u, call)).append(",\"ecol\":").append(ecol(u, call))
                     .append(",\"par\":").append(q(par)).append(",\"cond\":").append(cond).append(",\"loop\":").append(loop)
                     .append(",\"text\":").append(q(txt)).append('}');
            }
        }.scan(u, null);
    }
}
'''
TS_HELPER = r'''// projmap React helper: reads a React / Next.js project with the TypeScript compiler's own parser
// (it understands .js, .jsx, .ts and .tsx) and prints exact facts as JSON: imports (static,
// dynamic, lazy, require), every <Route> and route object with the components it renders, and
// every call to imported code with where it is and whether it runs in parallel (Promise.all),
// only under a condition, in a loop, in an effect or in an event handler.
// It only reads files. Run: node ts_helper.js <project dir> [folders to look for typescript in...]
"use strict";
const fs = require("fs");
const path = require("path");

const root = path.resolve(process.argv[2] || ".");
const extra = process.argv.slice(3);

function findTs() {
  // typescript.js files projmap already found on this machine come first
  for (const f of extra) {
    if (/typescript\.js$/.test(f) && fs.existsSync(f)) {
      try { return { ts: require(f), from: f }; } catch (e) { /* next */ }
    }
  }
  const tries = [root, ...extra.filter(f => !/\.js$/.test(f))];
  let d = root;
  for (let i = 0; i < 6; i++) { d = path.dirname(d); tries.push(d); }
  for (const t of tries) {
    try { return { ts: require(require.resolve("typescript", { paths: [t] })), from: t }; } catch (e) { /* next */ }
    try { const p = path.join(t, "typescript"); if (fs.existsSync(path.join(p, "lib", "typescript.js"))) return { ts: require(path.join(p, "lib", "typescript.js")), from: p }; } catch (e) { /* next */ }
    try { const p = path.join(t, "node_modules", "typescript", "lib", "typescript.js"); if (fs.existsSync(p)) return { ts: require(p), from: p }; } catch (e) { /* next */ }
  }
  return null;
}

const found = findTs();
if (!found) { console.log(JSON.stringify({ error: "the TypeScript package was not found (project node_modules, global npm or VS Code)" })); process.exit(0); }
const ts = found.ts;

const SKIP = new Set(["node_modules", "build", "dist", "coverage", ".next", "out", ".git", "storybook-static", "cypress", "__tests__", "__mocks__", ".turbo", ".cache"]);
const files = [];
(function walk(d) {
  let ents = [];
  try { ents = fs.readdirSync(d, { withFileTypes: true }); } catch (e) { return; }
  for (const e of ents) {
    const p = path.join(d, e.name);
    if (e.isDirectory()) { if (!SKIP.has(e.name) && !e.name.startsWith(".")) walk(p); }
    else if (/\.(jsx?|tsx?|mjs)$/.test(e.name) && !/\.(test|spec|stories|cy|d)\.[jt]sx?$/.test(e.name)) files.push(p);
  }
})(root);

const rel = p => path.relative(root, p).split(path.sep).join("/");
const out = { tool: "typescript " + ts.version, from: rel(found.from) || found.from, files: {} };

const PAR = new Set(["all", "allSettled", "race", "any"]);
const LOOPS = new Set(["map", "forEach", "flatMap", "filter", "reduce", "some", "every", "find"]);

for (const file of files) {
  let text;
  try { text = fs.readFileSync(file, "utf8"); } catch (e) { continue; }
  if (text.length > 1500000) continue;
  const kind = /\.tsx$/.test(file) ? ts.ScriptKind.TSX : /\.ts$/.test(file) ? ts.ScriptKind.TS : ts.ScriptKind.JSX;
  const sf = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, kind);
  const pos = n => { const s = sf.getLineAndCharacterOfPosition(n.getStart(sf)); return [s.line + 1, s.character + 1]; };
  const end = n => { const s = sf.getLineAndCharacterOfPosition(n.getEnd()); return [s.line + 1, s.character + 1]; };
  const F = { imports: [], routes: [], calls: [], jsx: [], consts: {} };
  out.files[rel(file)] = F;

  const strOf = e => {
    if (!e) return null;
    if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) return e.text;
    if (ts.isIdentifier(e) && F.consts[e.text] !== undefined) return F.consts[e.text];
    if (ts.isPropertyAccessExpression(e)) { const k = e.getText(sf); if (F.consts[k] !== undefined) return F.consts[k]; }
    if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) {
      const a = strOf(e.left), b = strOf(e.right);
      return a !== null && b !== null ? a + b : null;
    }
    if (ts.isTemplateExpression(e)) {
      let s = e.head.text;
      for (const sp of e.templateSpans) { const v = strOf(sp.expression); if (v === null) return null; s += v + sp.literal.text; }
      return s;
    }
    if (ts.isParenthesizedExpression(e) || ts.isAsExpression && ts.isAsExpression(e)) return strOf(e.expression);
    return null;
  };

  // constants (for paths written as ROUTES.HOME or const HOME = "/")
  const collectConsts = (n, prefix) => {
    if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
      const v = strOf(n.initializer);
      if (v !== null) F.consts[n.name.text] = v;
      let init = n.initializer;
      while (init && (ts.isAsExpression && ts.isAsExpression(init) || ts.isParenthesizedExpression(init))) init = init.expression;
      if (init && ts.isObjectLiteralExpression(init)) objConsts(init, n.name.text);
    }
    ts.forEachChild(n, c => collectConsts(c));
  };
  const objConsts = (obj, prefix) => {
    for (const p of obj.properties) {
      if (!ts.isPropertyAssignment(p)) continue;
      const k = prefix + "." + p.name.getText(sf).replace(/["']/g, "");
      const v = strOf(p.initializer);
      if (v !== null) F.consts[k] = v;
      if (ts.isObjectLiteralExpression(p.initializer)) objConsts(p.initializer, k);
    }
  };
  collectConsts(sf);

  // imports
  const imported = new Map();   // local name -> {spec, imported}
  const addImp = (local, spec, imp, n, how) => { imported.set(local, { spec, imp }); F.imports.push({ local, spec, imported: imp, line: pos(n)[0], how }); };
  const findDynamicImport = n => {
    let spec = null;
    const look = x => {
      if (spec) return;
      if (ts.isCallExpression(x) && x.expression.kind === ts.SyntaxKind.ImportKeyword && x.arguments[0]) spec = strOf(x.arguments[0]);
      else if (ts.isCallExpression(x) && ts.isIdentifier(x.expression) && x.expression.text === "require" && x.arguments[0]) spec = strOf(x.arguments[0]);
      ts.forEachChild(x, look);
    };
    look(n);
    return spec;
  };
  const visitTop = n => {
    if (ts.isImportDeclaration(n) && n.moduleSpecifier) {
      const spec = strOf(n.moduleSpecifier);
      const c = n.importClause;
      if (c) {
        if (c.name) addImp(c.name.text, spec, "default", n, "import");
        if (c.namedBindings) {
          if (ts.isNamespaceImport(c.namedBindings)) addImp(c.namedBindings.name.text, spec, "*", n, "import");
          else for (const el of c.namedBindings.elements) addImp(el.name.text, spec, (el.propertyName || el.name).text, n, "import");
        }
      }
    }
    if (ts.isVariableStatement(n)) {
      for (const d of n.declarationList.declarations) {
        if (!d.initializer) continue;
        // const X = lazy(() => import("./X")) / Loadable({loader: ...}) / dynamic(...) / require("./X")
        const spec = findDynamicImport(d.initializer);
        if (spec && ts.isIdentifier(d.name)) addImp(d.name.text, spec, "default", d, "dynamic");
        if (spec && ts.isObjectBindingPattern(d.name)) for (const el of d.name.elements) addImp(el.name.getText(sf), spec, (el.propertyName || el.name).getText(sf), d, "require");
      }
    }
    if (ts.isExportDeclaration(n) && n.moduleSpecifier) F.imports.push({ local: "", spec: strOf(n.moduleSpecifier), imported: "*", line: pos(n)[0], how: "reexport" });
    ts.forEachChild(n, c => { if (ts.isVariableStatement(c) || ts.isImportDeclaration(c)) visitTop(c); });
  };
  ts.forEachChild(sf, visitTop);

  const tagName = n => n.tagName.getText(sf);
  // component names inside a route's element/render/component value, outermost first
  const compsIn = e => {
    const names = [];
    const look = x => {
      if (!x) return;
      if (ts.isJsxElement(x)) names.push(tagName(x.openingElement));
      else if (ts.isJsxSelfClosingElement(x)) names.push(tagName(x));
      else if (ts.isIdentifier(x) && /^[A-Z]/.test(x.text) && !names.includes(x.text)) names.push(x.text);
      else if (ts.isIdentifier(x) && /^[a-z]/.test(x.text) && funcs.has(x.text)) { look(funcs.get(x.text)); return; }
      else if (ts.isPropertyAccessExpression(x) && x.expression.kind === ts.SyntaxKind.ThisKeyword && funcs.has(x.name.text)) { look(funcs.get(x.name.text)); return; }
      ts.forEachChild(x, look);
    };
    look(e);
    return names.filter(nm => !/^(Route|Routes|Switch|Navigate|Redirect|Fragment|React\.Fragment|Outlet)$/.test(nm));
  };
  // local functions and class methods by name (render={this.renderX} / render={renderX})
  const funcs = new Map();
  const collectFuncs = n => {
    if (ts.isFunctionDeclaration(n) && n.name) funcs.set(n.name.text, n.body || n);
    if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer && (ts.isArrowFunction(n.initializer) || ts.isFunctionExpression(n.initializer))) funcs.set(n.name.text, n.initializer);
    if ((ts.isMethodDeclaration(n) || ts.isPropertyDeclaration(n)) && n.name && ts.isIdentifier(n.name)) funcs.set(n.name.text, n.body || n.initializer || n);
    ts.forEachChild(n, collectFuncs);
  };
  collectFuncs(sf);

  const attr = (opening, name) => {
    for (const a of opening.attributes.properties) if (ts.isJsxAttribute(a) && a.name.getText(sf) === name) return a;
    return null;
  };
  const attrExpr = a => !a ? null : !a.initializer ? true : ts.isJsxExpression(a.initializer) ? a.initializer.expression : a.initializer;

  // JSX <Route> trees
  const jsxRoutes = (n, parents) => {
    let opening = null, children = [];
    if (ts.isJsxElement(n)) { opening = n.openingElement; children = n.children; }
    else if (ts.isJsxSelfClosingElement(n)) opening = n;
    if (opening && /(^|\.)Route$/.test(tagName(opening))) {
      const pA = attr(opening, "path");
      const pe = attrExpr(pA);
      let paths = [];
      if (pe && pe !== true) {
        if (ts.isArrayLiteralExpression(pe)) paths = pe.elements.map(strOf).filter(x => x !== null);
        else { const v = strOf(pe); if (v !== null) paths = [v]; }
      }
      const index = !!attr(opening, "index") && attrExpr(attr(opening, "index")) !== false;
      let comps = [], via = "";
      for (const k of ["element", "component", "Component", "render", "children"]) {
        const a = attr(opening, k);
        if (a) { comps = compsIn(attrExpr(a)); via = k; if (comps.length) break; }
      }
      if (!comps.length && children.length) { comps = []; for (const c of children) if (!(ts.isJsxElement(c) && /(^|\.)Route$/.test(tagName(c.openingElement))) && !(ts.isJsxSelfClosingElement(c) && /(^|\.)Route$/.test(tagName(c)))) comps.push(...compsIn(c)); via = comps.length ? "children" : ""; }
      const redirect = (() => { const nav = []; const look = x => { if (ts.isJsxSelfClosingElement(x) && /Navigate|Redirect/.test(tagName(x))) { const t = strOf(attrExpr(attr(x, "to"))); if (t) nav.push(t); } ts.forEachChild(x, look); }; look(opening); for (const c of children) look(c); return nav[0] || null; })();
      const ps = paths.length ? paths : [null];
      for (const p of ps) F.routes.push({ path: p, index, parents: parents.slice(), comps, via, redirect, line: pos(opening)[0], kind: "jsx" });
      const np = paths.length ? parents.concat([paths[0]]) : parents;
      for (const c of children) jsxRoutes(c, np);
      return;
    }
    ts.forEachChild(n, c => jsxRoutes(c, parents));
  };
  jsxRoutes(sf, []);

  // route objects: { path: "/x", element: <X/>, children: [...] } (createBrowserRouter, useRoutes, arrays)
  const propOf = (obj, name) => obj.properties.find(p => (ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p)) && p.name && p.name.getText(sf).replace(/["']/g, "") === name);
  const objRoutes = (n, parents) => {
    if (ts.isObjectLiteralExpression(n)) {
      const pp = propOf(n, "path"), ip = propOf(n, "index");
      const keys = ["element", "Component", "component", "lazy", "children", "render"];
      if ((pp || ip) && keys.some(k => propOf(n, k))) {
        const p = pp && ts.isPropertyAssignment(pp) ? strOf(pp.initializer) : null;
        let comps = [], lazy = null;
        for (const k of ["element", "Component", "component", "render"]) {
          const pr = propOf(n, k);
          if (pr) { comps = compsIn(ts.isPropertyAssignment(pr) ? pr.initializer : pr.name); if (comps.length) break; }
        }
        const lp = propOf(n, "lazy");
        if (lp && ts.isPropertyAssignment(lp)) lazy = findDynamicImport(lp.initializer);
        F.routes.push({ path: p, index: !!ip, parents: parents.slice(), comps, via: "object", lazy, redirect: null, line: pos(n)[0], kind: "object" });
        const ch = propOf(n, "children");
        if (ch && ts.isPropertyAssignment(ch)) objRoutes(ch.initializer, p !== null ? parents.concat([p]) : parents);
        return;
      }
    }
    ts.forEachChild(n, c => objRoutes(c, parents));
  };
  objRoutes(sf, []);

  // calls to imported code and rendered components, with their context
  const walk = (n, ctx) => {
    let c = ctx;
    if (ts.isIfStatement(n)) {
      walk(n.expression, ctx);
      walk(n.thenStatement, Object.assign({}, ctx, { cond: true }));
      if (n.elseStatement) walk(n.elseStatement, Object.assign({}, ctx, { cond: true }));
      return;
    }
    if (ts.isConditionalExpression(n)) {
      walk(n.condition, ctx);
      walk(n.whenTrue, Object.assign({}, ctx, { cond: true }));
      walk(n.whenFalse, Object.assign({}, ctx, { cond: true }));
      return;
    }
    if (ts.isBinaryExpression(n) && [ts.SyntaxKind.AmpersandAmpersandToken, ts.SyntaxKind.BarBarToken, ts.SyntaxKind.QuestionQuestionToken].includes(n.operatorToken.kind)) {
      walk(n.left, ctx);
      walk(n.right, Object.assign({}, ctx, { cond: true }));
      return;
    }
    if (ts.isSwitchStatement(n) || ts.isCatchClause(n)) c = Object.assign({}, ctx, { cond: true });
    if (ts.isForStatement(n) || ts.isForOfStatement(n) || ts.isForInStatement(n) || ts.isWhileStatement(n) || ts.isDoStatement(n)) c = Object.assign({}, ctx, { loop: true });
    if (ts.isJsxAttribute(n) && /^on[A-Z]/.test(n.name.getText(sf))) c = Object.assign({}, ctx, { handler: n.name.getText(sf) });
    if ((ts.isVariableDeclaration(n) || ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n) || ts.isPropertyDeclaration(n)) && n.name && /^(handle|on)[A-Z]/.test(n.name.getText(sf))) c = Object.assign({}, ctx, { handler: n.name.getText(sf) });
    if (ts.isCallExpression(n)) {
      const callee = n.expression;
      const cname = ts.isIdentifier(callee) ? callee.text : ts.isPropertyAccessExpression(callee) ? callee.name.text : "";
      if (cname === "useEffect" || cname === "useLayoutEffect") { for (const a of n.arguments) walk(a, Object.assign({}, ctx, { effect: true })); walk(callee, ctx); return; }
      if (ts.isPropertyAccessExpression(callee) && ts.isIdentifier(callee.expression) && callee.expression.text === "Promise" && PAR.has(callee.name.text)) {
        for (const a of n.arguments) walk(a, Object.assign({}, ctx, { par: "all@" + pos(n)[0] }));
        return;
      }
      if (ts.isPropertyAccessExpression(callee) && LOOPS.has(callee.name.text)) {
        walk(callee.expression, ctx);
        for (const a of n.arguments) walk(a, Object.assign({}, ctx, { loop: true }));
        return;
      }
      // the call itself: f(), ns.f(), obj.method() where f / ns / obj was imported
      let local = null, member = null;
      if (ts.isIdentifier(callee)) local = callee.text;
      else if (ts.isPropertyAccessExpression(callee)) {
        let base = callee.expression;
        while (ts.isPropertyAccessExpression(base)) base = base.expression;
        if (ts.isIdentifier(base)) { local = base.text; member = callee.name.text; }
      }
      if (local && imported.has(local)) {
        const s = pos(n), e = end(n);
        F.calls.push({ local, member, line: s[0], col: s[1], eline: e[0], ecol: e[1], par: ctx.par || null, cond: !!ctx.cond, loop: !!ctx.loop, effect: !!ctx.effect, handler: ctx.handler || null, text: n.getText(sf).slice(0, 100) });
      }
    }
    if (ts.isJsxOpeningElement(n) || ts.isJsxSelfClosingElement(n)) {
      const t = tagName(n).split(".")[0];
      if (imported.has(t)) { const s = pos(n), e = end(n); F.jsx.push({ local: t, line: s[0], col: s[1], eline: e[0], ecol: e[1], cond: !!ctx.cond, loop: !!ctx.loop }); }
    }
    ts.forEachChild(n, x => walk(x, c));
  };
  walk(sf, {});
}
console.log(JSON.stringify(out));
'''
TF_HELPER = r'''// projmap Terraform helper: reads .tf files with HashiCorp's own HCL parser (github.com/hashicorp/hcl/v2,
// the parser Terraform itself uses) and prints every block with the references in it as JSON.
// It only reads files. Usage: tfhcl <root> <folder> [<folder>...]
package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"runtime/debug"
	"sort"
	"strings"

	"github.com/hashicorp/hcl/v2"
	"github.com/hashicorp/hcl/v2/hclsyntax"
)

type Block struct {
	Type   string   `json:"type"`
	Labels []string `json:"labels"`
	Line   int      `json:"line"`
	End    int      `json:"end"`
	Refs   []string `json:"refs"`
}

type File struct {
	Error  string  `json:"error,omitempty"`
	Blocks []Block `json:"blocks"`
}

type Out struct {
	Tool  string           `json:"tool"`
	Files map[string]*File `json:"files"`
}

// address a traversal refers to, in the same form projmap uses: var.x, local.x, module.x,
// data.type.name, type.name. Iterators (each, count, self, path, terraform, for-loop names) are left out.
func address(t hcl.Traversal) string {
	root := t.RootName()
	attr := func(i int) string {
		if i < len(t) {
			if a, ok := t[i].(hcl.TraverseAttr); ok {
				return a.Name
			}
		}
		return ""
	}
	switch root {
	case "var", "local", "module":
		if n := attr(1); n != "" {
			return root + "." + n
		}
	case "data":
		if a, b := attr(1), attr(2); a != "" && b != "" {
			return "data." + a + "." + b
		}
	case "each", "count", "self", "path", "terraform":
		return ""
	default:
		if strings.Contains(root, "_") && root == strings.ToLower(root) {
			if n := attr(1); n != "" {
				return root + "." + n
			}
		}
	}
	return ""
}

func refsOf(b *hclsyntax.Body, seen map[string]bool) {
	for _, a := range b.Attributes {
		for _, t := range a.Expr.Variables() {
			if ad := address(t); ad != "" {
				seen[ad] = true
			}
		}
	}
	for _, nb := range b.Blocks {
		refsOf(nb.Body, seen)
	}
}

func main() {
	if len(os.Args) < 3 {
		os.Stderr.WriteString("usage: tfhcl <root> <folder>...\n")
		os.Exit(2)
	}
	root := os.Args[1]
	out := Out{Tool: "hashicorp/hcl/v2", Files: map[string]*File{}}
	if bi, ok := debug.ReadBuildInfo(); ok {
		for _, d := range bi.Deps {
			if d.Path == "github.com/hashicorp/hcl/v2" {
				out.Tool += " " + d.Version
			}
		}
	}
	for _, dir := range os.Args[2:] {
		ents, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, e := range ents {
			if e.IsDir() || !strings.HasSuffix(e.Name(), ".tf") {
				continue
			}
			p := filepath.Join(dir, e.Name())
			r, err := filepath.Rel(root, p)
			if err != nil {
				r = p
			}
			r = filepath.ToSlash(r)
			fo := &File{Blocks: []Block{}}
			out.Files[r] = fo
			src, err := os.ReadFile(p)
			if err != nil {
				fo.Error = err.Error()
				continue
			}
			f, diags := hclsyntax.ParseConfig(src, p, hcl.Pos{Line: 1, Column: 1, Byte: 0})
			if diags.HasErrors() {
				fo.Error = diags.Error()
			}
			if f == nil {
				continue
			}
			body, ok := f.Body.(*hclsyntax.Body)
			if !ok {
				continue
			}
			for _, b := range body.Blocks {
				seen := map[string]bool{}
				refsOf(b.Body, seen)
				refs := make([]string, 0, len(seen))
				for k := range seen {
					refs = append(refs, k)
				}
				sort.Strings(refs)
				rg := b.Range()
				fo.Blocks = append(fo.Blocks, Block{Type: b.Type, Labels: b.Labels, Line: rg.Start.Line, End: rg.End.Line, Refs: refs})
			}
		}
	}
	enc := json.NewEncoder(os.Stdout)
	enc.Encode(out)
}
'''
EXACT = {"enabled": True, "report": []}


def helper_source(name):
    files = {"go": ("go_helper.go", GO_HELPER), "java": ("JavaHelper.java", JAVA_HELPER), "ts": ("ts_helper.js", TS_HELPER),
             "tf": ("tf_helper.go", TF_HELPER)}
    fname, embedded = files[name]
    if embedded:
        return embedded
    return read(os.path.join(os.path.dirname(os.path.abspath(__file__)), "helpers", fname))


def run_helper(cmd, cwd, timeout, env=None):
    """Run a helper; returns (parsed JSON or None, short reason when it failed)."""
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           env=env, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None, f"{cmd[0]} is not installed"
    except subprocess.TimeoutExpired:
        return None, f"took longer than {timeout}s"
    out = (r.stdout or "").strip()
    start = out.find("{")
    if start < 0:
        err = (r.stderr or "").strip().splitlines()
        return None, (err[-1] if err else f"exit code {r.returncode}")[:200]
    try:
        return json.loads(out[start:]), ""
    except ValueError:
        return None, "unreadable output"


def exact_note(module, eco, ok, detail, level=None):
    """level: "exact" (the ecosystem's own compiler/parser answered), "checked" (projmap's own reader with a
    self-check, no official tool confirmed everything) or "patterns" (text patterns only)."""
    level = level or ("exact" if ok else "patterns")
    EXACT["report"].append({"module": module, "ecosystem": eco, "exact": ok, "level": level, "detail": detail})
    say(_c("32" if ok else "33", level + ": " + detail))


def go_exact(root, module):
    if not EXACT["enabled"]:
        exact_note(module, "Go", False, "exact mode turned off (--no-exact)")
        return None
    go = shutil.which("go")
    if not go:
        exact_note(module, "Go", False, "Go is not installed on this machine, so calls were found by reading patterns")
        return None
    tmp = tempfile.mkdtemp(prefix="projmap-go-")
    try:
        with open(os.path.join(tmp, "main.go"), "w", encoding="utf-8") as fh:
            fh.write(helper_source("go"))
        with open(os.path.join(tmp, "go.mod"), "w", encoding="utf-8") as fh:
            fh.write("module projmaphelper\n\ngo 1.18\n")
        say("Reading the Go code with the Go type checker (first run can take a minute)...")
        env = dict(os.environ, GOTOOLCHAIN="local", GOFLAGS="-mod=mod", GOWORK="off")
        data, why = run_helper([go, "run", ".", os.path.abspath(root)], tmp, 900, env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not data or not data.get("funcs"):
        exact_note(module, "Go", False, "the Go type checker could not read this module" + (f" ({why})" if why else ""))
        return None
    calls = data.get("calls") or []
    iface = [c for c in calls if c.get("kind") == "interface"]
    narrowed = [c for c in iface if c.get("all_impls", 0) > len(c.get("to") or [])]
    extra = ""
    if iface:
        extra = (f"; {len(iface)} calls go through an interface: each one points to the implementations whose values"
                 f" the code actually puts into an interface" + (f" ({len(narrowed)} narrowed that way, unused"
                 " implementations left out)" if narrowed else ""))
    exact_note(module, "Go", True, f"{data['tool']} resolved {len(calls)} calls between "
               f"{len(data['funcs'])} functions in {data['packages']} packages" + extra)
    return data


GRADLE_INIT = """allprojects {
  afterEvaluate { p ->
    p.tasks.register("projmapClasspath") {
      doLast {
        def ss = p.extensions.findByName("sourceSets")
        if (ss != null && ss.findByName("main") != null) {
          println("PROJMAP_CP=" + ss.main.compileClasspath.files.join(File.pathSeparator))
        }
      }
    }
    p.tasks.register("projmapRuntime") {
      if (p.tasks.findByName("classes") != null) { dependsOn("classes") }
      doLast {
        def ss = p.extensions.findByName("sourceSets")
        if (ss != null && ss.findByName("main") != null) {
          println("PROJMAP_RT=" + p.projectDir + "|" + ss.main.runtimeClasspath.files.join(File.pathSeparator))
        }
      }
    }
  }
}
"""


def tool_cmd(path):
    """On Windows .bat/.cmd scripts must go through cmd.exe."""
    if os.name == "nt" and path.lower().endswith((".bat", ".cmd")):
        return ["cmd", "/c", path]
    return [path]


def java_classpath(root):
    """The project's compile classpath from Gradle or Maven, offline (only jars already downloaded).
    Without it the Java compiler still reads the project's own code exactly; only library types
    (and so annotation values written as library constants) stay unknown."""
    tmp = tempfile.mkdtemp(prefix="projmap-cp-")
    try:
        if any(os.path.isfile(os.path.join(root, f)) for f in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")):
            gw = os.path.join(root, "gradlew.bat" if os.name == "nt" else "gradlew")
            exe = gw if os.path.isfile(gw) else shutil.which("gradle")
            if not exe:
                return "", "Gradle not found"
            init = os.path.join(tmp, "projmap.init.gradle")
            with open(init, "w", encoding="utf-8") as fh:
                fh.write(GRADLE_INIT)
            say("Asking Gradle (offline) for the project's classpath...")
            try:
                r = subprocess.run(tool_cmd(exe) + ["-q", "--offline", "-I", init, "projmapClasspath"], cwd=root,
                                   capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
            except (OSError, subprocess.TimeoutExpired) as e:
                return "", f"Gradle did not answer ({e.__class__.__name__})"
            cps = [l.split("=", 1)[1] for l in (r.stdout or "").splitlines() if l.startswith("PROJMAP_CP=")]
            if not cps:
                lines = [l for l in (r.stderr or "").splitlines() if l.strip() and not l.startswith(("Picked up", "OpenJDK"))]
                wrong = next((i for i, l in enumerate(lines) if "What went wrong" in l), None)
                err = lines[wrong + 1:] if wrong is not None else lines
                return "", "Gradle could not give the classpath offline" + (f": {err[0][:120].rstrip(':')}" if err else "")
            return os.pathsep.join(cps), ""
        if os.path.isfile(os.path.join(root, "pom.xml")):
            mw = os.path.join(root, "mvnw.cmd" if os.name == "nt" else "mvnw")
            exe = mw if os.path.isfile(mw) else shutil.which("mvn")
            if not exe:
                return "", "Maven not found"
            outf = os.path.join(tmp, "cp.txt")
            say("Asking Maven (offline) for the project's classpath...")
            try:
                r = subprocess.run(tool_cmd(exe) + ["-q", "-o", "dependency:build-classpath", "-Dmdep.outputFile=" + outf,
                                                    "-Dmdep.appendOutput=true", "-Dmdep.includeScope=compile"],
                                   cwd=root, capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace")
            except (OSError, subprocess.TimeoutExpired) as e:
                return "", f"Maven did not answer ({e.__class__.__name__})"
            txt = read(outf).strip().replace("\n", os.pathsep) if os.path.isfile(outf) else ""
            if not txt:
                return "", "Maven could not give the classpath offline"
            return txt, ""
        return "", "no Gradle or Maven build file"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def java_exact(root, module):
    if not EXACT["enabled"]:
        exact_note(module, "Java", False, "exact mode turned off (--no-exact)")
        return None
    java = shutil.which("java")
    if not java:
        exact_note(module, "Java", False, "Java is not installed on this machine, so calls were found by reading patterns")
        return None
    cp, cp_why = java_classpath(root)
    tmp = tempfile.mkdtemp(prefix="projmap-java-")
    try:
        hp = os.path.join(tmp, "JavaHelper.java")
        with open(hp, "w", encoding="utf-8") as fh:
            fh.write(helper_source("java"))
        cpf = os.path.join(tmp, "cp.txt")
        with open(cpf, "w", encoding="utf-8") as fh:
            fh.write(cp)
        say("Reading the Java code with the Java compiler (javac)...")
        data, why = run_helper([java, hp, os.path.abspath(root), cpf], tmp, 900)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not data or "classes" not in data:
        why = (data or {}).get("error") or why
        exact_note(module, "Java", False, "the Java compiler could not read this project" + (f" ({why})" if why else "")
                   + " (it needs a JDK, not only a JRE)")
        return None
    detail = f"{data['tool']} resolved {len(data['calls'])} calls in {len(data['classes'])} classes"
    detail += "; library classpath from the build tool" if data.get("classpath") else \
        f"; without the library classpath ({cp_why}), so only the project's own code is typed"
    exact_note(module, "Spring Boot", True, detail)
    return data


def java_runtime(root, app_dir):
    """Compiled classes + runtime classpath of the module that holds the Spring Boot application, from the
    build tool, offline. Compiling writes the usual build output (build/ or target/), like an IDE build."""
    tmp = tempfile.mkdtemp(prefix="projmap-rt-")
    try:
        if any(os.path.isfile(os.path.join(root, f)) for f in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")):
            gw = os.path.join(root, "gradlew.bat" if os.name == "nt" else "gradlew")
            exe = gw if os.path.isfile(gw) else shutil.which("gradle")
            if not exe:
                return "", "Gradle not found"
            init = os.path.join(tmp, "projmap.init.gradle")
            with open(init, "w", encoding="utf-8") as fh:
                fh.write(GRADLE_INIT)
            say("Asking Gradle (offline) to compile and give the runtime classpath...")
            try:
                r = subprocess.run(tool_cmd(exe) + ["-q", "--offline", "-I", init, "projmapRuntime"], cwd=root,
                                   capture_output=True, text=True, timeout=900, encoding="utf-8", errors="replace")
            except (OSError, subprocess.TimeoutExpired) as e:
                return "", f"Gradle did not answer ({e.__class__.__name__})"
            found = [l.split("=", 1)[1].split("|", 1) for l in (r.stdout or "").splitlines() if l.startswith("PROJMAP_RT=")]
            if not found:
                lines = [l for l in (r.stderr or "").splitlines() if l.strip() and not l.startswith(("Picked up", "OpenJDK"))]
                wrong = next((i for i, l in enumerate(lines) if "What went wrong" in l), None)
                err = lines[wrong + 1:] if wrong is not None else lines
                return "", "Gradle could not compile offline" + (f": {err[0][:160].rstrip(':')}" if err else "")
            app = os.path.abspath(app_dir)
            best = max(found, key=lambda x: len(x[0]) if app.startswith(os.path.abspath(x[0])) else -1)
            return best[1], ""
        if os.path.isfile(os.path.join(root, "pom.xml")):
            mw = os.path.join(root, "mvnw.cmd" if os.name == "nt" else "mvnw")
            exe = mw if os.path.isfile(mw) else shutil.which("mvn")
            if not exe:
                return "", "Maven not found"
            outf = os.path.join(tmp, "rt.txt")
            mod = rel(root, app_dir)
            sel = ["-pl", mod, "-am"] if mod not in (".", "") else []
            say("Asking Maven (offline) to compile and give the runtime classpath...")
            try:
                r = subprocess.run(tool_cmd(exe) + ["-q", "-o"] + sel + ["compile", "dependency:build-classpath",
                                   "-Dmdep.outputFile=" + outf, "-Dmdep.includeScope=runtime"],
                                   cwd=root, capture_output=True, text=True, timeout=900, encoding="utf-8", errors="replace")
            except (OSError, subprocess.TimeoutExpired) as e:
                return "", f"Maven did not answer ({e.__class__.__name__})"
            txt = read(outf).strip() if os.path.isfile(outf) else ""
            if not txt:
                err = [l for l in (r.stdout or "").splitlines() + (r.stderr or "").splitlines() if "ERROR" in l]
                return "", "Maven could not compile offline" + (f": {err[0][:160]}" if err else "")
            classes = os.path.join(app_dir, "target", "classes")
            return classes + os.pathsep + txt.replace("\n", os.pathsep), ""
        return "", "no Gradle or Maven build file"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


AOT_SAFE_ARGS = [  # keep build-time processing offline: no config server, vault or service registry lookups
    "--spring.cloud.config.enabled=false", "--spring.cloud.config.import-check.enabled=false",
    "--spring.cloud.vault.enabled=false", "--spring.cloud.consul.enabled=false",
    "--spring.cloud.kubernetes.enabled=false", "--eureka.client.enabled=false",
    "--spring.cloud.aws.secretsmanager.enabled=false", "--spring.cloud.aws.parameterstore.enabled=false",
]


def parse_aot_sources(src_dir):
    """Bean definitions from the code Spring's AOT processor generates: *__BeanFactoryRegistrations.java
    registers every bean by name, *__BeanDefinitions.java says its type and whether it is @Primary."""
    defs, regs = {}, []
    for dp, _, files in os.walk(src_dir):
        for f in files:
            if not f.endswith(".java"):
                continue
            txt = read(os.path.join(dp, f)) or ""
            pkg = (re.search(r"^\s*package\s+([\w.]+)\s*;", txt, re.M) or [None, ""])[1]
            imports = {m.group(1).rsplit(".", 1)[-1]: m.group(1) for m in re.finditer(r"^\s*import\s+([\w.]+)\s*;", txt, re.M)}

            def fq(n, imports=imports, pkg=pkg):
                if "." in n and n[0].islower():
                    return n   # already fully qualified
                head = n.split(".")[0]
                return imports.get(head, (pkg + "." if pkg else "") + head) + n[len(head):]
            if "__BeanDefinitions" in f:
                cls_fq = (pkg + "." if pkg else "") + f[:-5]
                for m in re.finditer(r"public\s+static\s+BeanDefinition\s+get(\w+)BeanDefinition\s*\(\s*\)\s*\{", txt):
                    body = txt[m.end():match_close(txt, m.end() - 1)]
                    t = re.search(r"new\s+RootBeanDefinition\s*\(\s*([\w.]+)\.class", body)
                    g = re.search(r"forClassWithGenerics\s*\(\s*[\w.]+\.class\s*,\s*([\w.]+)\.class", body)
                    # factory beans (repositories, Feign clients...) name the real type as a generic argument or
                    # as a "factoryBeanObjectType" attribute: every type mentioned counts
                    mentions = {fq(x) for x in re.findall(r"([\w.]+)\.class\b", body)} | \
                        set(re.findall(r'"((?:[a-z_]\w*\.)+[A-Z]\w*)"', body))
                    defs[(cls_fq, m.group(1))] = {"type": fq(t.group(1)) if t else "", "target": fq(g.group(1)) if g else "",
                                                  "mentions": sorted(mentions), "primary": "setPrimary(true)" in body}
            for m in re.finditer(r'registerBeanDefinition\(\s*"([^"]+)"\s*,\s*([\w.]+?__BeanDefinitions)((?:\.\w+)*)\.get(\w+)BeanDefinition\(\)', txt):
                regs.append((m.group(1), fq(m.group(2)), m.group(4)))
    beans = {}
    for name, cls_fq, getter in regs:
        d = defs.get((cls_fq, getter)) or next((v for (c, gname), v in defs.items() if gname == getter and c.endswith(cls_fq.rsplit(".", 1)[-1])), {})
        beans[name] = {"type": d.get("type", ""), "target": d.get("target", ""), "mentions": d.get("mentions", []),
                       "primary": bool(d.get("primary"))}
    return beans


def spring_aot(root, module, app_dir, main_fqn, profiles):
    """Spring's own answer to "which beans exist", per profile, without starting the application:
    Spring's ahead-of-time processor (the step Spring Boot uses to build native images) prepares the
    application context and evaluates every @Conditional and @Profile, but creates no bean instances,
    so nothing connects to a database, a queue or any other service and no credentials are needed."""
    java = shutil.which("java")
    if not EXACT["enabled"] or not java:
        return None, "Java not installed" if EXACT["enabled"] else "exact mode turned off"
    cp, why = java_runtime(root, app_dir)
    if not cp:
        return None, why
    jars = [os.path.basename(x) for x in cp.split(os.pathsep)]
    boot = next((j for j in jars if re.match(r"spring-boot-\d", j)), "")
    mv = re.match(r"spring-boot-(\d+)", boot)
    if boot and mv and int(mv.group(1)) < 3:
        return None, f"Spring's build-time processor needs Spring Boot 3 or later (this project uses {boot[12:-4]})"
    result = {"tool": "Spring AOT " + (boot[12:-4] if boot else ""), "main": main_fqn, "profiles": {}, "errors": {}}
    for prof in profiles:
        tmp = tempfile.mkdtemp(prefix="projmap-aot-")
        try:
            outs = [os.path.join(tmp, x) for x in ("src", "res", "cls")]
            args = [java, "-cp", cp, "org.springframework.boot.SpringApplicationAotProcessor", main_fqn] + outs + \
                   ["projmap", "app"] + (["--spring.profiles.active=" + prof] if prof != "default" else []) + AOT_SAFE_ARGS
            say(f"Asking Spring which beans exist for profile '{prof}' (build-time processing, nothing is started)...")
            try:
                r = subprocess.run(args, cwd=app_dir, capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace",
                                   env=dict(os.environ, SPRING_MAIN_BANNER_MODE="off"))
                code = r.returncode
            except (OSError, subprocess.TimeoutExpired) as e:
                result["errors"][prof] = str(e)[:200]
                continue
            beans = parse_aot_sources(outs[0])
            if code != 0 or not beans:
                lines = [l.strip() for l in ((r.stderr or "") + "\n" + (r.stdout or "")).splitlines() if l.strip()]
                cause = [l for l in lines if re.search(r"(Exception|Error)[:\s]", l) and not l.startswith("at ")]
                result["errors"][prof] = (cause[-1] if cause else (lines[-1] if lines else f"exit {code}"))[:240]
                continue
            result["profiles"][prof] = beans
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if not result["profiles"]:
        return None, "Spring's build-time processor failed: " + "; ".join(f"{p}: {e}" for p, e in list(result["errors"].items())[:2])
    return result, ""


def _find_files(base, name_tail, max_depth, limit=3):
    """Files whose path ends with name_tail under base, looking at most max_depth folders down."""
    found = []
    base = os.path.abspath(base)
    if not os.path.isdir(base):
        return found
    start = base.rstrip(os.sep).count(os.sep)
    for d, dirs, files in os.walk(base):
        depth = d.count(os.sep) - start
        cand = os.path.join(d, *name_tail.split("/"))
        if os.path.isfile(cand):
            found.append(cand)
            if len(found) >= limit:
                break
            dirs[:] = []
            continue
        if depth >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [x for x in dirs if not x.startswith(".") and x not in ("src", "test", "tests", "docs", "locales", "lib", "jbr", "license")]
    return found


def typescript_places(root):
    """Every typescript.js already on this machine: the project's node_modules (also nested copies
    that tools like ESLint bring in), a global npm install, VS Code (also its newer versioned
    folders) and JetBrains IDEs (IntelliJ IDEA Ultimate, WebStorm). Nothing is installed."""
    tail = "typescript/lib/typescript.js"
    hits = []
    if os.environ.get("PROJMAP_TYPESCRIPT"):
        hits.append(os.environ["PROJMAP_TYPESCRIPT"])
    nm = os.path.join(root, "node_modules")
    hits += _find_files(nm, tail, 0, 1)                       # node_modules/typescript
    hits += _find_files(nm, "node_modules/" + tail, 2, 2)     # node_modules/<pkg>/node_modules/typescript
    npm = shutil.which("npm")
    if npm:
        try:
            r = subprocess.run(tool_cmd(npm) + ["root", "-g"], capture_output=True, text=True, timeout=30)
            if r.stdout.strip():
                hits += _find_files(r.stdout.strip(), tail, 0, 1)
        except (OSError, subprocess.TimeoutExpired):
            pass
    bases = []
    code = shutil.which("code")
    if code:
        bases.append(os.path.dirname(os.path.dirname(os.path.realpath(code))))
    for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        b = os.environ.get(env, "")
        if b:
            bases += [os.path.join(b, "Programs", "Microsoft VS Code"), os.path.join(b, "Microsoft VS Code"),
                      os.path.join(b, "Programs", "cursor")]
    bases += ["/Applications/Visual Studio Code.app/Contents/Resources/app", "/usr/share/code", "/usr/lib/code",
              "/opt/visual-studio-code", os.path.expanduser("~/.vscode-server/bin")]
    for b in bases:
        # resources/app/extensions/node_modules/typescript, also under a <version>/ folder
        hits += _find_files(b, "extensions/node_modules/" + tail, 4, 1)
    jb = []
    for env in ("LOCALAPPDATA", "ProgramFiles"):
        b = os.environ.get(env, "")
        if b:
            jb += [os.path.join(b, "Programs"), os.path.join(b, "JetBrains")]
    jb += ["/Applications", os.path.expanduser("~/.local/share/JetBrains/Toolbox/apps"), "/opt"]
    for b in jb:
        if not os.path.isdir(b):
            continue
        for ide in os.listdir(b):
            if re.search(r"(?i)idea|webstorm|intellij|rider|pycharm|goland", ide):
                hits += _find_files(os.path.join(b, ide), "external/" + tail, 6, 1)
    seen, out = set(), []
    for h in hits:
        if h and h not in seen and os.path.exists(h):
            seen.add(h)
            out.append(h)
    return out


def ts_exact(root, module):
    if not EXACT["enabled"]:
        exact_note(module, "React", False, "exact mode turned off (--no-exact)")
        return None
    node = shutil.which("node")
    if not node:
        exact_note(module, "React", False, "Node.js is not installed on this machine, so routes and calls were found by reading patterns")
        return None
    tmp = tempfile.mkdtemp(prefix="projmap-ts-")
    try:
        hp = os.path.join(tmp, "ts_helper.js")
        with open(hp, "w", encoding="utf-8") as fh:
            fh.write(helper_source("ts"))
        say("Reading the React code with the TypeScript parser...")
        places = typescript_places(root)
        if places:
            say("TypeScript parser found at " + places[0])
        data, why = run_helper([node, hp, os.path.abspath(root)] + places, tmp, 900)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not data or "files" not in data:
        why = (data or {}).get("error") or why
        exact_note(module, "React", False, "the TypeScript parser could not be used" + (f": {why}" if why else "")
                   + ". To fix it once: run  npm install -g typescript  (or set PROJMAP_TYPESCRIPT to any typescript.js),"
                   " then run projmap again")
        return None
    n_routes = sum(len(F["routes"]) for F in data["files"].values())
    n_calls = sum(len(F["calls"]) for F in data["files"].values())
    exact_note(module, "React", True, f"{data['tool']} read {len(data['files'])} files: {n_routes} routes, "
               f"{n_calls} calls to project code")
    return data


def user_cache_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    d = os.path.join(base, "projmap")
    os.makedirs(d, exist_ok=True)
    return d


def tf_hcl_binary():
    """HashiCorp's HCL parser (github.com/hashicorp/hcl/v2, the parser inside Terraform), compiled once with
    the Go on this machine and kept in the user's cache folder. Building it is the only step in projmap that
    downloads anything: the hcl library, through the Go module proxy configured here (GOPROXY), like any
    `go build`. PROJMAP_TFHCL can point to a binary built elsewhere."""
    pre = os.environ.get("PROJMAP_TFHCL")
    if pre:
        return (pre, "") if os.path.isfile(pre) else (None, f"PROJMAP_TFHCL points to a missing file ({pre})")
    go = shutil.which("go")
    if not go:
        return None, "Go is not installed, so HashiCorp's HCL parser could not be built"
    src = helper_source("tf")
    tag = hashlib.sha1(src.encode("utf-8")).hexdigest()[:10]
    exe = os.path.join(user_cache_dir(), f"tfhcl-{tag}" + (".exe" if os.name == "nt" else ""))
    if os.path.isfile(exe):
        return exe, ""
    tmp = tempfile.mkdtemp(prefix="projmap-tfhcl-")
    try:
        with open(os.path.join(tmp, "main.go"), "w", encoding="utf-8") as fh:
            fh.write(src)
        with open(os.path.join(tmp, "go.mod"), "w", encoding="utf-8") as fh:
            fh.write("module projmaptfhcl\n\ngo 1.18\n\nrequire github.com/hashicorp/hcl/v2 v2.20.1\n")
        say("Building HashiCorp's HCL parser once (downloads the hcl library through your Go proxy)...")
        env = dict(os.environ, GOTOOLCHAIN="local", GOFLAGS="-mod=mod", GOWORK="off")
        for cmd in (["mod", "tidy"], ["build", "-o", exe, "."]):
            try:
                r = subprocess.run(tool_cmd(go) + cmd, cwd=tmp, capture_output=True, text=True, timeout=600, env=env,
                                   encoding="utf-8", errors="replace")
            except (OSError, subprocess.TimeoutExpired) as e:
                return None, f"building HashiCorp's HCL parser failed ({e})"
            if r.returncode != 0:
                err = [x for x in (r.stderr or "").splitlines() if x.strip() and not x.startswith("go: downloading")]
                return None, "building HashiCorp's HCL parser failed: " + (err[-1] if err else f"exit {r.returncode}")[:220]
        return exe, ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def tf_hcl_read(root, dirs):
    if not EXACT["enabled"]:
        return None, "exact mode turned off (--no-exact)"
    exe, why = tf_hcl_binary()
    if not exe:
        return None, why
    data = None
    for i in range(0, len(dirs), 200):
        part, why = run_helper([exe, root] + dirs[i:i + 200], root, 300)
        if not part:
            return None, "HashiCorp's HCL parser could not run" + (f" ({why})" if why else "")
        if data is None:
            data = part
        else:
            data["files"].update(part.get("files") or {})
    return data, ""


TF_COPY_SKIP = {".git", ".terraform", "node_modules", "target", "build", "dist", ".idea", ".vscode", "__pycache__"}


def tf_cli(root, stacks, have_init):
    """Terraform's own answer, without credentials: for stacks never initialised on this machine (or with an
    old init), the repository is copied to a temporary folder and `terraform init -backend=false` runs there.
    -backend=false means no state and no cloud account are touched; it only downloads providers and modules,
    from the registry or the mirror in your Terraform CLI configuration. Then `terraform validate` runs.
    Your project folder is not changed. Returns (copy folder or None, {stack: result})."""
    tf = shutil.which("terraform") if EXACT["enabled"] else None
    res = {}
    if not tf:
        return None, res
    env = dict(os.environ, TF_IN_AUTOMATION="1", TF_INPUT="0", CHECKPOINT_DISABLE="1")
    if not env.get("TF_PLUGIN_CACHE_DIR"):
        cache = os.path.join(user_cache_dir(), "terraform-plugins")
        os.makedirs(cache, exist_ok=True)
        env["TF_PLUGIN_CACHE_DIR"] = cache   # providers are downloaded once, not once per stack

    def tfrun(args, d, timeout):
        try:
            return subprocess.run(tool_cmd(tf) + ["-chdir=" + d] + args, capture_output=True, text=True, timeout=timeout,
                                  env=env, encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired) as e:
            return subprocess.CompletedProcess(args, 1, "", str(e))

    def validate(d):
        r = tfrun(["validate", "-json", "-no-color"], d, 300)
        try:
            v = json.loads(r.stdout or "{}")
        except ValueError:
            return None, ["validate output not readable"]
        msgs = sorted({x.get("summary", "") + (f" ({x['range']['filename']}:{x['range']['start']['line']})"
                                               if x.get("range") else "")
                       for x in v.get("diagnostics", []) if x.get("severity") == "error"})
        return bool(v.get("valid")), msgs

    stale_re = re.compile(r"(?i)missing required provider|module not installed|not installed|reinitiali[sz]ation required|"
                          r"inconsistent dependency lock|provider .* not available|terraform init")
    todo = []
    for st in stacks:
        d = os.path.join(root, st) if st != "." else root
        if st in have_init:
            ok, msgs = validate(d)
            if ok is not None and (ok or not all(stale_re.search(m) for m in msgs)):
                res[st] = {"where": "your existing terraform init", "init": True, "valid": ok, "errors": msgs, "dir": d}
                continue
        todo.append(st)
    if not todo:
        return None, res
    copy = os.path.join(tempfile.mkdtemp(prefix="projmap-tf-"), "repo")
    try:
        shutil.copytree(root, copy, ignore=lambda d, names: [n for n in names if n in TF_COPY_SKIP], symlinks=True)
    except (OSError, shutil.Error) as e:
        for st in todo:
            res[st] = {"init": False, "error": f"could not copy the project to a temporary folder ({e})"}
        return None, res
    say(f"Running terraform init -backend=false in a temporary copy ({len(todo)} stack(s); no state, no cloud account)...")
    user_plugins = [os.path.join(os.environ.get("APPDATA", ""), "terraform.d", "plugins") if os.name == "nt" else "",
                    os.path.join(os.path.expanduser("~"), ".terraform.d", "plugins")]
    for st in todo:
        d = os.path.join(copy, st) if st != "." else copy
        orig = os.path.join(root, st) if st != "." else root
        # reuse what `terraform init` already downloaded on this machine: the providers (used in place with
        # -plugin-dir, so nothing is fetched from a registry) and the modules (copied, then -get=false)
        attempts, base_args = [], ["init", "-backend=false", "-input=false", "-no-color"]
        omods = os.path.join(orig, ".terraform", "modules")
        if os.path.isfile(os.path.join(omods, "modules.json")):
            try:
                shutil.copytree(omods, os.path.join(d, ".terraform", "modules"), symlinks=True)
                base_args.append("-get=false")
            except (OSError, shutil.Error):
                pass
        oprov = os.path.join(orig, ".terraform", "providers")
        if os.path.isdir(oprov):
            attempts.append(base_args + ["-plugin-dir=" + os.path.abspath(oprov)])
        attempts.append(base_args)
        attempts += [base_args + ["-plugin-dir=" + x] for x in user_plugins if x and os.path.isdir(x)]
        for args in attempts:
            r = tfrun(args, d, 900)
            if r.returncode == 0:
                break
        if r.returncode != 0:
            lines = [x.strip() for x in ((r.stderr or "") + "\n" + (r.stdout or "")).splitlines() if x.strip()]
            err = next((x for x in lines if x.startswith("Error:")), lines[-1] if lines else f"exit {r.returncode}")
            res[st] = {"where": "terraform init -backend=false (temporary copy)", "init": False, "error": err[:240], "dir": d}
            continue
        ok, msgs = validate(d)
        res[st] = {"where": "terraform init -backend=false (temporary copy)", "init": True, "valid": bool(ok),
                   "errors": msgs, "dir": d}
    return copy, res


def terraform_report(module, n_stacks, n_roots, check, hcl, cli, tf_installed):
    """One honest line: who read the configuration, and whether Terraform itself confirmed it."""
    parts, reader_exact = [], False
    if hcl.get("ok"):
        reader_exact = not hcl.get("blocks_diff") and not hcl.get("errors")
        parts.append(f"{hcl['tool']} (the parser inside Terraform) read {hcl['files']} files in {n_stacks} folder(s): "
                     + ("every block and reference matches projmap's reader" if reader_exact and not hcl.get("refs_fixed")
                        else f"{hcl['refs_fixed']} reference(s) corrected from it" if reader_exact else
                        "; ".join(hcl.get("errors", [])[:2] + hcl.get("blocks_diff", [])[:3])))
    else:
        parts.append(f"projmap's own HCL reader read {n_stacks} folder(s)" + (f"; self-check: {check}" if check else "")
                     + (f". HashiCorp's parser was not used: {hcl.get('why')}" if hcl.get("why") else ""))
    good = [s for s, r in cli.items() if r.get("init") and r.get("valid")]
    bad = [f"{'the root folder' if s in ('.', '') else s}: " + "; ".join(r.get("errors", [])[:2]) for s, r in cli.items() if r.get("init") and not r.get("valid")]
    nice = lambda s: "the root folder" if s in (".", "") else s
    noinit = [f"{nice(s)}: {r.get('error', '').rstrip('.')}" for s, r in cli.items() if not r.get("init")]
    if cli:
        parts.append(f"terraform validate passed in {len(good)} of {len(cli)} stack(s)"
                     + (" (" + "; ".join(sorted({r['where'] for r in cli.values() if r.get('where')})) + ")" if good else ""))
        if bad:
            parts.append("Terraform reports problems: " + " | ".join(bad[:3]))
        if noinit:
            parts.append("terraform init could not prepare " + " | ".join(noinit[:3])
                         + ". It reused the providers and modules already in your .terraform folder where there were any; "
                         "otherwise it needs to reach the provider registry or the mirror in your Terraform CLI configuration")
    elif not tf_installed:
        parts.append("terraform validate was not run: Terraform is not installed here" +
                     ("" if EXACT["enabled"] else " or --no-exact was used"))
    validated = bool(cli) and len(good) == n_roots
    if reader_exact and validated:
        label, ok = "✓ Exact (HashiCorp parser + terraform validate)", True
    elif reader_exact:
        label, ok = "✓ Exact reading (HashiCorp parser), not validated by Terraform", True
    elif validated:
        label, ok = "✓ Checked (projmap reader) + validated by Terraform", True
    else:
        label, ok = "◆ Checked (projmap reader, not Terraform)", True
    parts.append("This is the configuration, not what is deployed: real state and effective permissions only exist at run time")
    detail = ". ".join(parts)
    EXACT["report"].append({"module": module, "ecosystem": "Terraform", "exact": ok,
                            "level": "exact" if reader_exact else "checked", "label": label, "detail": detail})
    say(_c("32", label + ": " + detail))


class Model:
    def __init__(self):
        self.bodies = {}
        self.extra_seq = {}     # order already known exactly (e.g. a state machine definition)
        self.exact_calls = {}   # caller node -> [{to, line, col, eline, ecol, par, cond, loop, defer}] from a compiler
        self.exact_edges = set()
        self.spring_beans = {}  # module -> beans Spring's build-time processor reported, per profile
        self.reviewed_edges, self.reviewed_nodes, self.review_lines = set(), set(), {}   # from --corrections
        self.nodes = {}
        self.edges = {}
        self.entries = []

    def node(self, nid, label, kind, file=None, line=None, group=None, detail=None, module=None,
             snippet=None, symbol=None, extra=None, hint=None):
        if snippet:
            full = getattr(snippet, "full", "")
            snippet = Snip(redact_snippet(snippet))   # code previews go into the report: no secrets
            snippet.full = full
        n = self.nodes.get(nid)
        if not n:
            n = self.nodes[nid] = {"id": nid, "label": label, "kind": kind, "file": file,
                                   "line": line, "group": group or label, "detail": detail or "",
                                   "module": module, "snippet": snippet or "", "symbol": symbol or "",
                                   "extra": extra or [], "hint": hint or ""}
            if getattr(snippet, "full", ""):
                self.bodies[nid] = snippet.full
        else:
            if getattr(snippet, "full", "") and nid not in self.bodies:
                self.bodies[nid] = snippet.full
            for k, v in (("file", file), ("line", line), ("detail", detail), ("snippet", snippet),
                         ("symbol", symbol)):
                if v and not n.get(k):
                    n[k] = v
        return nid

    # ---- call order: which call comes first, and which run at the same time ----
    PAR_OPEN = [r"\bgo\s+func\s*\([^)]*\)\s*\{", r"\.Go\(\s*func\s*\([^)]*\)\s*(?:error\s*)?\{",
                r"\b(?:supplyAsync|runAsync)\s*\(", r"\bPromise\.(?:all|allSettled|race|any)\s*\(",
                r"\b(?:Mono|Flux)\.(?:zip|merge|when)\s*\(", r"\b\w*[Ee]xecutor\w*\.(?:submit|execute)\s*\(",
                r"\bparallel\(\s*\)?"]
    COND_OPEN = [r"\bif\b[^{]{0,200}?\{", r"\belse\s*\{", r"\bswitch\b[^{]{0,120}\{",
                 r"\bcatch\s*\([^)]*\)\s*\{", r"\bselect\s*\{"]
    LOOP_OPEN = [r"\bfor\b[^{]{0,200}?\{", r"\bwhile\s*\([^)]*\)\s*\{",
                 r"\.(?:forEach|map|flatMap)\s*\("]

    def _spans(self, masked, pats, body_only=False):
        out = []
        for pat in pats:
            for m in re.finditer(pat, masked):
                last = masked[m.end() - 1]
                if last in "{(":
                    end = match_close(masked, m.end() - 1, last, "}" if last == "{" else ")")
                else:
                    nl = masked.find("\n", m.end())
                    end = nl if nl >= 0 else len(masked)
                out.append((m.end() - 1 if body_only and last in "{(" else m.start(), end))
        return out

    def _call_tokens(self, b):
        n = self.nodes[b]
        toks = []
        lab = n["label"]
        mm = re.search(r"(\w+)\(\)\s*$", lab)
        if mm:
            toks.append(("call", mm.group(1)))
        sm = re.search(r"(\w+)\(?\)?$", n.get("symbol") or "")
        if sm and sm.group(1) not in [t for _, t in toks]:
            toks.append(("call", sm.group(1)))
        hm = re.match(r"via (\w+)\(\)", n.get("hint") or "")
        if hm:
            toks.append(("call", hm.group(1)))
        d = n.get("detail") or ""
        dm = re.search(r"(?:call|SQL):\s*(.{6,40})", d)
        if dm:
            toks.append(("text", dm.group(1).strip()[:25]))
        km = re.match(r"Kafka:\s*(\S+)", lab)
        if km:
            toks.append(("text", km.group(1)))
        for lit in re.findall(r"/[\w\-/]{3,}", lab):
            toks.append(("text", lit))
        if n["kind"] in ("component", "page"):
            toks.append(("text", "<" + lab.split(" ")[0].split(".")[-1].rstrip("()")))
        return toks

    def sequence(self):
        """For every call, where it sits in the caller (order) and whether it runs in parallel,
        only under a condition or inside a loop. Static: read from the code, not from a run."""
        out_edges = {}
        for (a, b) in self.edges:
            out_edges.setdefault(a, []).append(b)
        seq = {}
        for a, targets in out_edges.items():
            body = self.bodies.get(a)
            exact = {}
            for c in self.exact_calls.get(a, []):
                if c["to"] not in exact:   # first call to that target decides its place
                    exact[c["to"]] = c
            if (not body and not exact) or ":tf:" in a:
                continue
            body = body or ""
            masked = mask_strings(strip_comments(body, "js"), "js")
            nocom = strip_comments(body, "js")
            # skip the signature: calls are searched inside the body only
            bo = masked.find("{")
            start = bo + 1 if 0 <= bo < 400 and ":mod:" not in a else 0
            base_line = self.nodes[a].get("line") or 0
            afile = self.nodes[a].get("file")
            par = self._spans(masked, self.PAR_OPEN)
            for gm in re.finditer(r"(?m)^[ \t]*go\s+[\w.]+\s*\(", masked):
                nl = masked.find("\n", gm.end())
                par.append((gm.start(), nl if nl >= 0 else len(masked)))
            waits = [m.start() for m in re.finditer(r"\.Wait\(|\ballOf\(|\.join\(\)|\bawait\b", masked)]
            cond = self._spans(masked, self.COND_OPEN, True)
            loop = self._spans(masked, self.LOOP_OPEN, True)
            found = []
            base_line = self.nodes[a].get("line") or 0
            for b, c in exact.items():
                # the order calls finish in is the order they happen (arguments run first);
                # deferred calls run when the function returns
                key = (10 ** 9, c["eline"], c["ecol"]) if c["defer"] else (c["eline"], c["ecol"], 0)
                found.append((key, b, c["par"], c["cond"], c["loop"], c["line"], True, c["defer"]))
            for b in targets:
                if b in exact:
                    continue
                pos = None
                toks = self._call_tokens(b)
                # the analyzer already knows the exact line ("called from file:line")
                cm = re.search(r"called from ([^,;:\s]+):(\d+)", self.nodes[b].get("detail") or "")
                if cm and afile and cm.group(1) == afile and base_line and int(cm.group(2)) >= base_line:
                    k = int(cm.group(2)) - base_line
                    off = 0
                    for _ in range(k):
                        off = body.find("\n", off) + 1
                        if off == 0:
                            break
                    if off > 0 or k == 0:
                        ln_end = body.find("\n", off)
                        line_txt = masked[off:ln_end if ln_end >= 0 else len(body)]
                        hint_tok = [t for kd, t in toks if kd == "call"]
                        inner = [mm.start() for t in hint_tok for mm in re.finditer(r"(?<![\w])%s\s*\(" % re.escape(t), line_txt)]
                        pos = off + (min(inner) if inner else len(line_txt) - len(line_txt.lstrip()))
                # a whole file/module used by this one: find where its imported names are first called
                if pos is None and ":mod:" in b:
                    stem = os.path.splitext(os.path.basename(self.nodes[b].get("file") or b.split(":mod:")[-1]))[0]
                    for im in re.finditer(r"import\s+(.+?)\s+from\s+['\"]([^'\"]+)['\"]", body, re.S):
                        if os.path.splitext(os.path.basename(im.group(2)))[0] == stem:
                            toks = [("call", nm) for nm in re.findall(r"\w+", im.group(1)) if nm not in ("as", "type")] + toks
                for kind, t in ([] if pos is not None else toks):
                    if kind == "call":
                        m = re.search(r"(?<![\w])%s\s*[(<]" % re.escape(t), masked[start:])
                        if m:
                            pos = start + m.start()
                    else:
                        i = nocom.find(t, start)
                        if i >= 0:
                            pos = i
                    if pos is not None:
                        break
                if pos is None:
                    continue
                inside = lambda spans: [sp for sp in spans if sp[0] < pos < sp[1]]
                p_in = inside(par)
                group = None
                if p_in:
                    sp = min(p_in, key=lambda x: x[1] - x[0])
                    nxt = [w for w in waits if w > sp[1]]
                    # go-statements / async tasks started one after another, waited for together
                    head = masked[sp[0]:sp[0] + 40].lstrip(".")
                    # tasks started one after another and waited for together run at the same time
                    if nxt and re.match(r"go\b|Go\(|(?:supplyAsync|runAsync)|\w*[Ee]xecutor", head):
                        group = "w%d" % nxt[0]
                    else:
                        group = "s%d" % sp[0]
                ln = base_line + body.count("\n", 0, pos) if base_line else 0
                col = pos - body.rfind("\n", 0, pos)
                found.append(((ln, col, 1), b, group, bool(inside(cond)), bool(inside(loop)), ln or None, False, False))
            found.sort(key=lambda x: x[0])
            step, prev_group = 0, object()
            for key, b, group, c, lp, line, is_exact, dfr in found:
                if group is None or group != prev_group:
                    step += 1
                prev_group = group
                seq[a + "\t" + b] = {"step": step, "line": line, "par": group, "cond": c, "loop": lp,
                                      "defer": dfr, "exact": is_exact}
        seq.update(self.extra_seq)
        return seq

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
                    if ":sfn:" in start and ":sfn:" not in cur:
                        continue  # a state machine flow stops at the Lambda/table it uses
                    for nxt, lbl in out_edges.get(cur, []):
                        edges.append([cur, nxt, lbl])
                        if nxt not in seen and seen[cur] < max_depth:
                            seen[nxt] = seen[cur] + 1
                            queue.append(nxt)
                nodes = list(seen)
                edges = [x for x in edges if x[0] in seen and x[1] in seen]
            e["flow"] = {"nodes": nodes, "edges": edges, "helpers": self.helpers(start, nodes, edges)}

    IMPORTANT = {"db", "http", "queue", "repository", "client", "page", "entity",
                 "sfn", "sfntask", "sfnchoice", "sfnpar", "sfnstep", "sfnend"}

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
            imp = node["kind"] in self.IMPORTANT or n in self.reviewed_nodes or any(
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
        code = {"controller", "service", "repository", "component", "client", "page", "handler", "function", "hook"}
        for (a, b), lbl in self.edges.items():
            if self.nodes[a]["kind"] in code and self.nodes[b]["kind"] in code and (a, b) not in self.exact_edges:
                continue   # calls the compiler did not confirm are not drawn (see the flow banners)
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
    out = Snip(out + ("\n..." if cut else ""))
    full = text.splitlines()
    out.full = "\n".join(l[ind:] if l[:ind].strip() == "" else l for l in full)
    return out


SECRET_KEY = r"[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|private[_-]?key|credential|client[_-]?secret|access[_-]?key)[\w.-]*"


def redact_snippet(text):
    """Hide literal values assigned to secret-looking names in code previews. References to variables,
    environment or vaults stay visible because they are not secrets themselves."""
    def hide(m):
        val = m.group(3)
        inner = val.strip("\"'`")
        if re.match(r"(var\.|local\.|data\.|module\.|\$\{|\$\(|process\.env|os\.Getenv|System\.getenv|env\(|vault|aws_|null|true|false|none|\{)", inner, re.I) \
                or len(inner) < 4:
            return m.group(0)
        q = val[0] if val[:1] in "\"'`" else ""
        return f"{m.group(1)}{m.group(2)}{q}••••••{q}"
    return re.sub(r"(?i)(\b%s\s*)([:=]\s*)(\"[^\"\n]*\"|'[^'\n]*'|`[^`\n]*`|[^\s,;)}]{4,})" % SECRET_KEY, hide, text)


class Snip(str):
    """Code preview text that also carries the whole body (used to work out call order)."""
    full = ""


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
        m = re.search(r"\b%s\s*=\s*(\{(?:\"[^\"]*\"|[^}\"])*\}|\[[^\]]*\]|\"[^\"]*\"|[\w.]+)" % a, args)
        if m:
            vals = re.findall(r'"([^"]*)"', m.group(1))
            return vals or [m.group(1)]
    m = re.match(r'^\s*(\{(?:"[^"]*"|[^}"])*\}|\[[^\]]*\]|"[^"]*")', args)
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
    def load_exact(self):
        self.exact = None
        if not any(p.endswith(".java") for p in walk(self.root, (".java",))):
            return   # Kotlin-only projects: javac cannot read them; patterns are used
        data = java_exact(self.root, self.module)
        if not data:
            return
        cls = data["classes"]
        simple = {fqn: c["name"] for fqn, c in cls.items()}
        calls = {}
        for c in data["calls"]:
            fq, _, m = c["from"].rpartition("#")
            if fq in simple:
                tos = []
                for t in c["to"]:
                    tf, _, tm = t.rpartition("#")
                    if tf in simple:
                        tos.append((simple[tf], tm, cls[tf]))
                calls.setdefault((simple[fq], m), []).append(dict(c, to=tos))
        self.exact = {"classes": {c["name"]: c for c in cls.values()}, "calls": calls}
        self.fqn = {c["name"]: fqn for fqn, c in cls.items()}
        self.load_aot()
        # annotation values worked out by the compiler (constants resolved) replace the raw text
        for name, ec in self.exact["classes"].items():
            c = self.classes.get(name)
            if not c:
                continue
            self._exact_anns(c["anns"], ec.get("anns") or {})
            for em in ec.get("methods") or []:
                for meth in c["methods"].get(em["name"], []):
                    if abs((meth.get("line") or 0) - em["line"]) <= 3 or len(c["methods"][em["name"]]) == 1:
                        self._exact_anns(meth["anns"], em.get("anns") or {})

    STEREOTYPES = ("Component", "Service", "Repository", "Controller", "RestController", "Configuration")

    def load_aot(self):
        """Which beans Spring itself creates, per profile (see spring_aot)."""
        self.aot = None
        app = next((c for c in self.classes.values() if "SpringBootApplication" in c["anns"]), None)
        if not app or not getattr(self, "fqn", {}).get(app["name"]):
            return
        app_file = os.path.join(self.proot, app["file"])
        app_dir = os.path.dirname(app_file)
        while app_dir and not any(os.path.isfile(os.path.join(app_dir, b)) for b in
                                  ("build.gradle", "build.gradle.kts", "pom.xml")) and len(app_dir) > len(os.path.abspath(self.root)):
            app_dir = os.path.dirname(app_dir)
        profiles = ["default"]
        for path in walk(self.root, (".yml", ".yaml", ".properties")):
            mp = re.match(r"application-([\w.-]+)\.(ya?ml|properties)$", os.path.basename(path))
            if mp and "test" not in path.replace("\\", "/").split("/src/")[-1].split("/")[0] and mp.group(1) not in profiles:
                profiles.append(mp.group(1))
        data, why = spring_aot(self.root, self.module, app_dir, self.fqn[app["name"]], profiles[:8])
        if not data:
            EXACT["report"].append({"module": self.module, "ecosystem": "Spring beans", "exact": False, "level": "patterns",
                                    "label": "⚠ Beans not confirmed by Spring",
                                    "detail": f"Spring's build-time processor was not used: {why}. Calls through an interface with "
                                              "several implementations show every candidate"})
            say(_c("33", f"beans not confirmed by Spring: {why}"))
            return
        base = self.fqn[app["name"]].rsplit(".", 1)[0]
        own = {}
        for prof, beans in data["profiles"].items():
            for name, b in beans.items():
                for t in ({b["type"], b["target"]} | set(b.get("mentions") or [])) - {""}:
                    if t.startswith(base + ".") or t in self.fqn.values():
                        e = own.setdefault(t, {"type": t, "names": set(), "profiles": set(), "primary": False})
                        e["names"].add(name)
                        e["profiles"].add(prof)
                        e["primary"] |= b["primary"]
        self.aot = {"profiles": list(data["profiles"]), "own": own, "errors": data["errors"],
                    "counts": {p: len(b) for p, b in data["profiles"].items()}}
        varying = [e for e in own.values() if len(e["profiles"]) < len(data["profiles"])]
        detail = (f"{data['tool']} prepared the application for {len(data['profiles'])} profile(s) "
                  f"({', '.join(data['profiles'])}) without starting it: "
                  + ", ".join(f"{p}: {n} beans" for p, n in self.aot["counts"].items())
                  + f"; {len(own)} of them are this project's classes" + (f", {len(varying)} exist only in some profiles" if varying else "")
                  + ". Interface calls point only to implementations Spring really creates")
        if data["errors"]:
            detail += ". Not processed: " + "; ".join(f"{p} ({e})" for p, e in list(data["errors"].items())[:3])
        EXACT["report"].append({"module": self.module, "ecosystem": "Spring beans", "exact": True, "level": "exact",
                                "label": "✓ Exact (from Spring itself)", "detail": detail})
        say(_c("32", "beans from Spring itself: " + detail))
        self.m.spring_beans[self.module] = {
            "profiles": self.aot["profiles"], "errors": data["errors"],
            "beans": sorted(({"type": e["type"], "names": sorted(e["names"]), "profiles": sorted(e["profiles"]),
                              "primary": e["primary"]} for e in own.values()), key=lambda e: e["type"]),
            "never": sorted(self.fqn[c["name"]] for c in self.classes.values()
                            if c["name"] in self.fqn and self.bean_profiles(c) == [])}

    def bean_note(self, c):
        bp = self.bean_profiles(c)
        if bp is None:
            return ""
        if not bp:
            return ". Spring does not create this class as a bean in any profile checked (its conditions are off)"
        if len(bp) < len(self.aot["profiles"]):
            return f". Spring creates this bean only in profile(s): {', '.join(bp)}"
        return ". Spring creates this bean in every profile checked"

    def bean_profiles(self, c):
        """None when unknown; otherwise the profiles in which Spring creates this class as a bean."""
        if not getattr(self, "aot", None):
            return None
        fq = self.fqn.get(c["name"])
        e = self.aot["own"].get(fq)
        if e:
            return sorted(e["profiles"])
        return [] if any(a in c["anns"] for a in self.STEREOTYPES) else None

    @staticmethod
    def _exact_anns(anns, exact):
        for an, vals in exact.items():
            if an not in anns:
                continue
            parts = []
            for k, v in vals.items():
                if k == "_src":
                    continue
                items = v if isinstance(v, list) else [v]
                if k == "method":
                    parts.append(f"{k} = {{{', '.join('RequestMethod.' + str(x) for x in items)}}}")
                elif len(items) == 1:
                    parts.append(f"{k} = {json.dumps(str(items[0]))}")
                else:
                    parts.append(f"{k} = {{{', '.join(json.dumps(str(x)) for x in items)}}}")
            if parts:
                anns[an] = ", ".join(parts)

    def run(self):
        for path in walk(self.root, (".java", ".kt")):
            self.parse_file(path)
        self.load_exact()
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
                           + (f", implements {', '.join(c['supers'][:3])}" if c["supers"] and c["kind"] not in ("repository",) else "")
                           + self.bean_note(c))
        return nid

    MODEL_PKG = re.compile(r"\.(model|models|dto|dtos|entity|entities|domain|vo|request|response|payload)\.")

    def calls(self, c, meth):
        src_id = self.mnode(c, meth["name"])
        self.node_meth[src_id] = (c, meth)
        bs, be = meth["body"]
        bm, bsrc = c["m"][bs:be], c["s"][bs:be]
        exact = self.exact and c["name"] in self.exact["classes"]
        if exact:
            # the Java compiler already knows exactly which method every call reaches
            for call in self.exact["calls"].get((c["name"], meth["name"]), []):
                targets = []
                for tname, tm, tinfo in call["to"]:
                    tc = self.classes.get(tname)
                    if not tc or tc["kind"] == "entity" or tinfo.get("kind") in ("record", "enum") or "mock" in tname.lower():
                        continue
                    fq = next((k for k, v in self.exact["classes"].items() if v is tinfo), "")
                    if self.MODEL_PKG.search("." + (tinfo.get("file") or "").replace("/", ".")) and \
                            tc["kind"] not in ("service", "controller", "repository", "client"):
                        continue   # plain data classes (DTOs, entities): their getters are not steps
                    if re.match(r"(get|set|is)[A-Z]", tm) and tc["kind"] not in ("service", "controller", "repository", "client"):
                        continue
                    if tm in ("toString", "hashCode", "equals", "builder", "build"):
                        continue
                    targets.append((tc, tm))
                if len(targets) > 1 and getattr(self, "aot", None):
                    # Spring knows which implementations really are beans: drop the ones it never creates
                    real = [t for t in targets if self.bean_profiles(t[0]) != []]
                    if real:
                        targets = real
                for tc, tm in targets:
                    tid = self.link(src_id, tc, tm)
                    if not tid:
                        continue
                    bp = self.bean_profiles(tc) if getattr(self, "aot", None) else None
                    # say "only in <profiles>" where the target exists in fewer profiles than the caller
                    only = f"only in {', '.join(bp)}" if bp and set(bp) != set(self.bean_profiles(c) or self.aot["profiles"]) \
                        and len(bp) < len(self.aot["profiles"]) else ""
                    if len(targets) > 1 or only:
                        self.m.edges[(src_id, tid)] = " · ".join(x for x in (f"1 of {len(targets)}" if len(targets) > 1 else "", only) if x)
                    self.m.exact_edges.add((src_id, tid))
                    self.m.exact_calls.setdefault(src_id, []).append(
                        {"to": tid, "line": call["line"], "col": call["col"], "eline": call["eline"], "ecol": call["ecol"],
                         "par": call.get("par"), "cond": bool(call.get("cond")), "loop": bool(call.get("loop")),
                         "defer": False, "how": call.get("kind")})
        for cm in re.finditer(r"(?<![\w.])(?:this\.)?(\w+)\s*\.\s*(\w+)\s*\(", bm):
            var, called = cm.group(1), cm.group(2)
            args = bsrc[cm.end():cm.end() + 400]
            if exact and not (var in c["fields"] and c["fields"][var] in EXTERNAL_TYPES):
                continue   # project calls come from the compiler; only library clients (RestTemplate...) are read here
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
        if exact:
            return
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
            return self.feign_node(src_id, target, called)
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
        return tid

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
        return nid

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

GO_FUNC_RE = re.compile(r"^func\s*(?:\(\s*(?:(\w+)(?:\s+|\s*(?=\*)))?\*?\s*(\w+)(?:\[[^\]]*\])?\s*\)\s*)?(\w+)\s*(?:\[[^\]]*\])?\s*\(", re.M)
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
        self.exact = None

    def load_exact(self):
        data = go_exact(self.root, self.module)
        if not data:
            return
        funcs = data["funcs"]
        key_of = {fid: (f["pkg"], f["recv"], f["name"]) for fid, f in funcs.items()}
        calls = {}
        for c in data.get("calls") or []:
            src = key_of.get(c["from"])
            if not src:
                continue
            tos = [key_of[t] for t in c["to"] if t in key_of]
            calls.setdefault(src, []).append(dict(c, to=tos))
        self.exact = {"funcs": set(key_of.values()), "calls": calls}

    def run(self):
        self.load_exact()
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
        key = (pkg, rt, info["name"])
        if self.exact and key in self.exact["funcs"]:
            # the Go type checker already knows exactly which function every call reaches
            for c in self.exact["calls"].get(key, []):
                targets = [t for t in c["to"] if t in self.funcs and "mock" not in (t[1] + t[2]).lower()]
                for t in targets:
                    tid = self.fnode(t)
                    self.m.edge(src_id, tid, "" if len(targets) == 1 else f"1 of {len(targets)}")
                    self.m.exact_edges.add((src_id, tid))
                    self.m.exact_calls.setdefault(src_id, []).append(
                        {"to": tid, "line": c["line"], "col": c["col"], "eline": c["eline"], "ecol": c["ecol"],
                         "par": c.get("par"), "cond": bool(c.get("cond")), "loop": bool(c.get("loop")),
                         "defer": bool(c.get("defer")), "how": "interface" if c["kind"] == "interface" else ""})
            self.externals(f, bm, bsrc, src_id, info)
            return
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
        # an http.Handler value (handler{...}, &pkg.Handler{...}, NewHandler(...)): its ServeHTTP method
        # (or a type's only method named Handle/Serve) is what runs
        for tm in re.finditer(r"&?\s*(?:(\w+)\.)?([A-Za-z_]\w*)\s*(\{|\()", expr_m):
            pk, name = tm.group(1), tm.group(2)
            typ = name
            if tm.group(3) == "(":
                k = next((k for k in self.by_name.get(name, []) if not k[1] and (not pk or k[0] == pk)), None)
                sig = self.funcs[k]["sig"] if k else ""
                rm_ = re.search(r"\)\s*\(?\s*\*?(?:\w+\.)?(\w+)\s*[,)]?\s*$", sig)
                typ = rm_.group(1) if rm_ else name
            for meth in ("ServeHTTP", "Handle", "Serve"):
                key = next((k for k in self.by_name.get(meth, []) if k[1] == typ and (not pk or k[0] == pk)), None)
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
        self.aliases = self.read_aliases()

    def read_aliases(self):
        """Import shortcuts: jsconfig/tsconfig baseUrl and paths, webpack/vite/craco resolve.alias,
        babel module-resolver. Returns [(prefix, folder)], longest prefix first."""
        out = []
        for name in ("jsconfig.json", "tsconfig.json", "tsconfig.app.json", "tsconfig.base.json"):
            p = os.path.join(self.root, name)
            if not os.path.isfile(p):
                continue
            txt = re.sub(r"(?m)^\s*//.*$|/\*[\s\S]*?\*/", "", read(p) or "")
            txt = re.sub(r",(\s*[}\]])", r"\1", txt)
            try:
                co = json.loads(txt).get("compilerOptions", {})
            except Exception:
                continue
            base = os.path.normpath(os.path.join(self.root, co.get("baseUrl", ".")))
            if co.get("baseUrl"):
                out.append(("", base))
            for k, v in (co.get("paths") or {}).items():
                if v:
                    out.append((k.rstrip("*"), os.path.normpath(os.path.join(base, v[0].rstrip("*")))))
        for name in ("webpack.config.js", "webpack.common.js", "vite.config.js", "vite.config.ts", "craco.config.js",
                     "config-overrides.js", ".babelrc", "babel.config.js"):
            p = os.path.join(self.root, name)
            if not os.path.isfile(p):
                continue
            txt = read(p) or ""
            am = re.search(r"\balias\s*:\s*\{([\s\S]{0,3000}?)\}", txt)
            if not am:
                continue
            for km in re.finditer(r"['\"]?([@~\w$/.-]+)['\"]?\s*:\s*(?:path\.(?:resolve|join)\(\s*__dirname\s*,\s*)?['\"]([^'\"]+)['\"]", am.group(1)):
                out.append((km.group(1).rstrip("/") + "/", os.path.normpath(os.path.join(self.root, km.group(2)))))
                out.append((km.group(1), os.path.normpath(os.path.join(self.root, km.group(2)))))
        out.sort(key=lambda x: -len(x[0]))
        return out

    def run(self):
        for path in walk(self.root, JS_EXTS):
            low = path.lower()
            if re.search(r"\.(test|spec|stories|cy|d)\.[jt]sx?$", low):
                continue
            self.parse(path)
        self.exact = ts_exact(self.root, self.module)
        exact_files = {}
        if self.exact:
            for r, F in self.exact["files"].items():
                exact_files[os.path.normpath(os.path.join(self.root, r))] = F
            for path, f in self.files.items():
                F = exact_files.get(os.path.normpath(path))
                if F:
                    self.apply_exact_imports(f, F)
        self.resolve_wrappers()
        for path, f in self.files.items():
            F = exact_files.get(os.path.normpath(path))
            if F is not None:
                self.exact_routes(f, F)
            else:
                self.jsx_routes(f)
                self.object_routes(f)
        if self.is_next:
            self.next_routes()
        if self.exact:
            self.exact_order(exact_files)
        return self

    def apply_exact_imports(self, f, F):
        """Imports as the TypeScript parser read them (static, dynamic, lazy, require, re-exports)."""
        d = os.path.dirname(f["path"])
        f["exact"] = F
        f["imp_spec"] = {}
        for im in F["imports"]:
            if not im.get("spec"):
                continue
            target = self.resolve(d, im["spec"])
            if not target:
                continue
            f["deps"].add(target)
            if im["local"]:
                f["imports"][im["local"]] = target
                f["imp_spec"][im["local"]] = im

    def exact_routes(self, f, F):
        for r in F["routes"]:
            p = r["path"]
            if p is None and not r["index"]:
                continue
            p = p or ""
            if p.startswith("/"):
                full = join_path(p)
            else:
                chain = []
                for pp in r["parents"]:
                    chain = [pp] if (pp or "").startswith("/") else chain + [pp]
                full = join_path(*chain, p)
            target = self.resolve(os.path.dirname(f["path"]), r["lazy"]) if r.get("lazy") else None
            comp, wrappers = self.pick_from_names(f, r["comps"])
            redirect = r.get("redirect") if not comp else None
            if redirect and not comp:
                comp = None
            self.add_route(f, full, comp, r["line"], redirect, target=target, index=r["index"], wrappers=wrappers)

    def pick_from_names(self, f, names):
        if not names:
            return None, []
        return self.pick_comp(f, " ".join("<" + n for n in names))

    def exact_order(self, exact_files):
        """Call order for pages and modules, from the positions the parser gave for each call."""
        for path, f in self.files.items():
            F = f.get("exact")
            if not F:
                continue
            nid = f"{self.module}:mod:{rel(self.proot, path)}"
            if nid not in self.m.nodes:
                continue
            outs = [b for (a, b) in self.m.edges if a == nid]
            uses = []   # (target file, entry)
            for c in F["calls"]:
                uses.append((f["imports"].get(c["local"]), c, c["member"] or c["local"]))
            for j in F["jsx"]:
                uses.append((f["imports"].get(j["local"]), dict(j, par=None, effect=False, handler=None), j["local"]))
            for b in outs:
                nb = self.m.nodes[b]
                hit = None
                if ":mod:" in b:
                    tfile = os.path.normpath(os.path.join(self.proot, nb["file"])) if nb.get("file") else None
                    hit = next((c for t, c, _ in uses if t and tfile and os.path.normpath(t) == tfile), None)
                else:
                    hm = re.match(r"via (\w+)\(\)", nb.get("hint") or "")
                    if hm:
                        hit = next((c for t, c, nm in uses if nm == hm.group(1) or c.get("local") == hm.group(1)), None)
                if not hit:
                    continue
                if ":mod:" in b:
                    self.m.exact_edges.add((nid, b))
                self.m.exact_calls.setdefault(nid, []).append(
                    {"to": b, "line": hit["line"], "col": hit["col"], "eline": hit["eline"], "ecol": hit["ecol"],
                     "par": hit.get("par"), "cond": bool(hit.get("cond") or hit.get("handler")), "loop": bool(hit.get("loop")),
                     "defer": False, "how": ("on " + hit["handler"]) if hit.get("handler") else ("effect" if hit.get("effect") else "")})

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
        # const X = lazy(() => import("./X")), Loadable({ loader: () => import(...) }), loadable(...), dynamic(...)
        for im in re.finditer(r"(?:const|let|var)\s+([\w$]+)\s*=\s*[\w.$]*\(\s*(?:\{[^}]{0,200}?)?(?:\(\s*\)|\w+)\s*=>\s*import\(\s*(?:/\*[\s\S]*?\*/\s*)?['\"]([^'\"]+)['\"]", s):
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
        else:
            # aliases and absolute imports ("containers/Foo" with baseUrl=src); a package name
            # simply finds no file and stays unresolved
            cands = [os.path.join(folder, spec[len(pre):]) for pre, folder in self.aliases if spec.startswith(pre) and (pre or True)]
            cands += [os.path.join(self.root, "src", spec), os.path.join(self.root, spec)]
            for base in cands:
                hit = self._file_for(base)
                if hit:
                    return hit
            return None
        return self._file_for(base)

    @staticmethod
    def _file_for(base):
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
            comp_name, wrappers = None, []
            am = re.search(r"\b(element|component|Component|render|children)\s*=\s*\{", m[pos:i + 1])
            if am:
                o = pos + am.end() - 1
                comp_name, wrappers = self.pick_comp(f, s[o + 1:match_close(m, o)])
            if not comp_name and not selfclose:
                # React Router v5 style: <Route path="/x"><Page /></Route>
                nxt = re.search(r"<\s*/?\s*Route\b", m[i + 1:])
                inner = s[i + 1:i + 1 + (nxt.start() if nxt else 600)]
                comp_name, wrappers = self.pick_comp(f, inner)
            comp = re.match(r"(.*)", comp_name) if comp_name else None
            parents = [p for p in stack if p]
            if path is not None or index:
                full = join_path(*parents, path or "") if not (path or "").startswith("/") else join_path(path)
                redirect = re.search(r"<Navigate\b[^>]*\bto\s*=\s*[{\"']+\s*[\"'`]?([^\"'`}]+)", tag)
                self.add_route(f, full, comp.group(1) if comp else None, f["L"].at(pos),
                               redirect.group(1) if redirect else None, index=index, wrappers=wrappers)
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
        for x in re.finditer(r"\b(?:element|Component|component|render)\s*:\s*", m):
            j, depth = x.end(), 0
            while j < len(m) and j < x.end() + 1500:
                ch = m[j]
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    if depth == 0:
                        break
                    depth -= 1
                elif ch == "," and depth == 0:
                    break
                j += 1
            name, _w = self.pick_comp(f, s[x.end():j])
            if name:
                events.append((x.start(), ("comp", name)))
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

    WRAPPER_RE = re.compile(r"(Auth|Guard|Protected|Private|Secure|Require|Layout|Suspense|ErrorBoundary|Provider|"
                            r"Fragment|Route|Switch|Outlet|Navigate|Redirect|Helmet|Wrapper|Permission|Role)", re.I)

    def pick_comp(self, f, text, depth=0):
        """The page component in an element/render/component value. Skips wrappers such as
        <RequireAuth>, <Suspense> or withRouter(...) and prefers a component imported from a file."""
        names = []
        for mm in re.finditer(r"<\s*([A-Z][\w.]*)|\b\w+\(\s*([A-Z]\w*)\s*[,)]|^\s*([A-Z]\w*)\s*$", text):
            n = mm.group(1) or mm.group(2) or mm.group(3)
            if n and n not in names:
                names.append(n)
        if not names:
            # render={renderBrowse} / render={this.renderBrowse}: look inside that function
            rm = re.fullmatch(r"\s*(?:this\.)?([a-z_$][\w$]*)\s*", text)
            if rm and depth < 2:
                dm = re.search(r"(?:function\s+%s\s*\(|\b%s\s*(?:=|:)\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>|\b%s\s*\([^)]*\)\s*\{)"
                               % ((re.escape(rm.group(1)),) * 3), f["s"])
                if dm:
                    return self.pick_comp(f, f["s"][dm.end():dm.end() + 1200], depth + 1)
            return None, []
        def known(n):
            b = n.split(".")[0]
            return b in f["imports"] or re.search(r"(?:function|const|class)\s+%s\b" % re.escape(b), f["s"])
        cands = [n for n in names if n not in ("Navigate", "Redirect", "Route", "Switch", "Fragment", "React.Fragment",
                                               "Outlet", "Suspense", "React.Suspense")]
        plain = [n for n in cands if not self.WRAPPER_RE.search(n)]
        best = next((n for n in plain if known(n)), None) or (plain[0] if plain else None) or \
            next((n for n in cands if known(n)), None) or (cands[0] if cands else None)
        if not best:
            return None, []
        return best, [n for n in names if n != best and n not in ("Navigate", "Redirect")][:4]

    def add_route(self, f, path, comp, line, redirect=None, target=None, index=False, wrappers=None):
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
        if wrappers:
            info["Wrapped in"] = ", ".join(wrappers)
        if not comp and not redirect:
            info["Component"] = "not found in the route: it may render only nested routes or build the page in code projmap can't follow"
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
            snip.full = f["src"]  # whole file: the node points at line 1, so call lines count from there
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


TF_ROLES = {
    "compute": "Compute (Lambda, containers, servers)", "db": "Databases", "storage": "Storage (S3, disks, registries)",
    "queue": "Messaging and orchestration", "edge": "Entry and routing (API, load balancers, DNS)",
    "security": "Security (IAM, KMS, secrets)", "network": "Network", "monitoring": "Monitoring and logs",
    "tfdata": "Lookups (data sources)", "helper": "Helpers (random, null, time)", "infra": "Other resources",
}


TF_DL_GROUP = "Inside downloaded modules (from terraform init)"


def tf_role(kind):
    return TF_ROLES.get(kind, TF_ROLES["infra"])


def tf_module_kind(source_or_name):
    """What a module creates, guessed from its name: terraform-aws-lambda-function -> compute."""
    k = tf_kind("_" + re.sub(r"[-/.]", "_", source_or_name.lower()) + "_")
    return k if k != "helper" else "infra"


TF_PROVIDER_SUFFIX = {"aws", "azurerm", "azure", "google", "gcp", "kubernetes", "helm", "oci", "alicloud", "vsphere", "null", "random"}


def tf_source_name(src):
    """Readable name of a module source: registry host/namespace/NAME/provider, git URL or path."""
    base = re.sub(r"^(git::|hg::|s3::|gcs::)", "", src.split("?")[0])
    base = re.sub(r"^\w+://", "", base).split("//")[0]
    base = re.sub(r"\.git$", "", base)
    parts = [x for x in re.split(r"[/:]", base) if x]
    if len(parts) >= 3 and parts[-1].lower() in TF_PROVIDER_SUFFIX:
        return parts[-2]
    return parts[-1] if parts else src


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
        self.n_own = len(self.stacks)
        own = list(self.stacks.values())
        called = {mc["local"] for st in own for mc in st["modules"].values() if mc["local"]}
        self.roots = sorted(st["rel"] for st in own if st["rel"] not in called or st["backend"])
        mj = lambda d: os.path.join(d, ".terraform", "modules", "modules.json")
        have_init = {r for r in self.roots if os.path.isdir(os.path.join(self.stacks[r]["dir"], ".terraform"))}
        self.tf_copy, self.tf_cli = tf_cli(self.proot, self.roots, have_init)
        if self.tf_copy:
            PATH_ALIAS.append((self.tf_copy, os.path.abspath(self.proot)))
        for st in list(self.stacks.values()):
            wd = st["dir"]
            r = self.tf_cli.get(st["rel"]) or {}
            if not os.path.isfile(mj(wd)) and r.get("init") and r.get("dir") and os.path.isfile(mj(r["dir"])):
                wd = r["dir"]   # modules downloaded by terraform init in the temporary copy
            self.attach_downloaded(st, wd, "")
        called = set()
        for st in self.stacks.values():
            for mc in st["modules"].values():
                if mc["local"] in self.stacks:
                    called.add(mc["local"])
                    self.stacks[mc["local"]].setdefault("callers", []).append(f"{st['name']} (module.{mc['name']})")
        for st in self.stacks.values():
            st["root"] = st["rel"] not in called or bool(st["backend"])
        for st in self.stacks.values():
            self.stack_node(st)
        for st in self.stacks.values():
            self.graph(st)
        for st in self.stacks.values():
            self.entries(st)
        for st in self.stacks.values():
            if not st.get("downloaded"):
                self.step_functions(st)
        self.env_families()
        own = [st for st in self.stacks.values() if not st.get("downloaded")]
        hc, why = tf_hcl_read(os.path.abspath(self.proot), [os.path.abspath(st["dir"]) for st in own])
        self.hcl = self.cross_check(hc, own) if hc else {"ok": False, "why": why}
        terraform_report(self.module, len(own), len(self.roots), self.self_check(), self.hcl, self.tf_cli,
                         bool(shutil.which("terraform")))
        if self.tf_copy:
            shutil.rmtree(os.path.dirname(self.tf_copy), ignore_errors=True)
        return self

    @staticmethod
    def raw_refs(expr):
        out = set()
        for m in TF_REF_RE.finditer(expr):
            if m.group(1):
                out.add(f"{m.group(1)}.{m.group(2)}")
            elif m.group(4):
                out.add(f"data.{m.group(4)}.{m.group(5)}")
            elif m.group(6):
                out.add(f"{m.group(6)}.{m.group(7)}")
        return out

    def cross_check(self, hc, own):
        """Compare projmap's reader with HashiCorp's parser block by block. Where they differ, HashiCorp's
        parser wins: references it sees are added, references it does not see are removed."""
        mine = {}
        for st in own:
            for coll, typ in ((st["resources"], "resource"), (st["data"], "data")):
                for addr, r in coll.items():
                    mine[(r["file"], typ, (r["type"], r["name"]))] = (st, addr, r)
            for name, mc in st["modules"].items():
                mine[(mc["file"], "module", (name,))] = (st, "module." + name, mc)
        theirs, errors, nfiles = {}, [], 0
        for fname, fo in (hc.get("files") or {}).items():
            nfiles += 1
            if fo.get("error"):
                errors.append(f"{fname}: {fo['error'].splitlines()[0][:150]}")
            for b in fo.get("blocks") or []:
                labs = tuple(b.get("labels") or [])
                if b["type"] in ("resource", "data") and len(labs) >= 2:
                    theirs[(fname, b["type"], labs[:2])] = set(b.get("refs") or [])
                elif b["type"] == "module" and labs:
                    theirs[(fname, "module", labs[:1])] = set(b.get("refs") or [])
        diff = [f"projmap missed {k[1]} {'.'.join(k[2])} ({k[0]})" for k in theirs if k not in mine]
        diff += [f"not a block for HashiCorp's parser: {'.'.join(k[2])} ({k[0]})" for k in mine if k not in theirs]

        def targets(st, refs):
            out = set()
            for ref in refs:
                if ref.startswith("local."):
                    out |= {a for a, _ in self.refs(st, ref)[0]}
                elif not ref.startswith("var."):
                    out.add(ref)
            return out
        fixed = 0
        for key, hrefs in theirs.items():
            if key not in mine:
                continue
            st, addr, r = mine[key]
            mrefs = self.raw_refs(" ".join(e for a, e, _ in r["attrs"] if a not in ("source", "version")))
            if mrefs == hrefs:
                continue
            fixed += len(mrefs ^ hrefs)
            src = self.nid(st, addr)
            want, have = targets(st, hrefs), targets(st, mrefs)
            for t in want - have:
                tid = self.nid(st, t)
                if t != addr and tid in self.m.nodes and (src, tid) not in self.m.edges:
                    self.m.edge(src, tid, "")
            for t in have - want:
                self.m.edges.pop((src, self.nid(st, t)), None)
        return {"ok": True, "tool": hc.get("tool", "hashicorp/hcl/v2"), "files": nfiles, "errors": errors,
                "blocks_diff": diff, "refs_fixed": fixed}

    def attach_downloaded(self, st, workdir, prefix, depth=0):
        """External modules whose code `terraform init` already downloaded (.terraform/modules) are read
        like the repo's own modules, so each module call opens what it creates."""
        if depth > 3:
            return
        mj = os.path.join(workdir, ".terraform", "modules", "modules.json")
        if not hasattr(self, "_modjson"):
            self._modjson, self._downloaded = {}, {}
        if mj not in self._modjson:
            try:
                self._modjson[mj] = {m.get("Key"): m for m in json.load(open(mj, encoding="utf-8")).get("Modules", [])}
            except (OSError, ValueError):
                self._modjson[mj] = {}
        mods = self._modjson[mj]
        if not mods:
            return
        for name, mc in st["modules"].items():
            if mc["local"] or not mc["source"]:
                continue
            entry = mods.get(prefix + name)
            if not entry or not entry.get("Dir"):
                continue
            d = os.path.normpath(os.path.join(workdir, entry["Dir"]))
            if not os.path.isdir(d):
                continue
            key = (mc["source"], entry.get("Version") or mc["version"])
            if key not in self._downloaded:
                if not any(f.endswith(".tf") for f in os.listdir(d)):
                    continue
                self._reading_downloaded = True
                self.parse_stack(d)
                self._reading_downloaded = False
                sub = self.stacks[rel(self.proot, d)]
                sub["downloaded"] = mc["source"]
                sub["name"] = tf_source_name(mc["source"]) + (f" {key[1]}" if key[1] else "") + " (downloaded)"
                self._downloaded[key] = sub["rel"]
                self.attach_local_inside(sub, mc["source"], depth)
                self.attach_downloaded(sub, workdir, prefix + name + ".", depth + 1)
            mc["local"] = self._downloaded[key]
            self.stacks[mc["local"]].setdefault("calls", []).append(mc)

    def attach_local_inside(self, st, source, depth):
        """Sub-folders a downloaded module calls with a relative path (source = "./modules/logs")."""
        for mc in st["modules"].values():
            if mc["local"] and mc["local"] not in self.stacks and depth < 4:
                d = os.path.join(self.proot, mc["local"])
                if not os.path.isdir(d) and getattr(self, "tf_copy", None):
                    d = os.path.join(self.tf_copy, mc["local"])   # inside a module downloaded into the temporary copy
                if os.path.isdir(d) and any(f.endswith(".tf") for f in os.listdir(d)):
                    self._reading_downloaded = True
                    self.parse_stack(d)
                    self._reading_downloaded = False
                    sub = self.stacks[mc["local"]]
                    sub["downloaded"] = source
                    sub["name"] = tf_source_name(source) + " › " + os.path.basename(d) + " (downloaded)"
                    self.attach_local_inside(sub, source, depth + 1)

    def parse_stack(self, d):
        r = rel(self.proot, d)
        # the stack at the top of the repo is shown by the folder's name, not "."
        name = os.path.basename(os.path.abspath(d)) if r in (".", "") else r
        st = {"dir": d, "rel": r, "name": name, "files": [], "variables": {}, "locals": {}, "resources": {}, "data": {},
              "modules": {}, "outputs": {}, "providers": [], "backend": None, "tfvars": []}
        for f in sorted(os.listdir(d)):
            p = os.path.join(d, f)
            if not os.path.isfile(p):
                continue
            if f.endswith(".tf"):
                self.parse_file(st, p)
            elif f.endswith((".tfvars", ".tfvars.json")) or (f.endswith((".hcl", ".tfbackend")) and "backend" in f.lower()):
                st["tfvars"].append(p)
        # variable files kept in sub-folders (vars/prod.tfvars, env/dev/terraform.tfvars...) that are not stacks
        start_depth = d.rstrip(os.sep).count(os.sep)
        for sd, dirs, files in os.walk(d):
            if sd == d:
                dirs[:] = [x for x in dirs if not x.startswith(".") and x not in ("modules", "node_modules")]
                continue
            if sd.count(os.sep) - start_depth > 3 or any(f.endswith(".tf") for f in files):
                dirs[:] = []
                continue
            dirs[:] = [x for x in dirs if not x.startswith(".")]
            for f in sorted(files):
                if f.endswith((".tfvars", ".tfvars.json")) or (f.endswith((".hcl", ".tfbackend")) and "backend" in f.lower()):
                    st["tfvars"].append(os.path.join(sd, f))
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
                    if getattr(self, "_reading_downloaded", False) and it["t"] == "attr":
                        continue   # a downloaded module's own limits are not this repo's versions
                    if it["t"] == "attr" and it["name"] == "required_version":
                        self.tf_version = hcl_unquote(it["expr"])
                    if it["t"] == "block" and it["type"] == "backend":
                        st["backend"] = {"type": (it["labels"] or ["?"])[0],
                                         "config": {a: hcl_unquote(e) for a, e, _ in hcl_attrs(it["body"])},
                                         "file": fr, "line": it["line"]}
                        self.backends.add(st["backend"]["type"])
                    if it["t"] == "block" and it["type"] == "required_providers" and not getattr(self, "_reading_downloaded", False):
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

    def role_group(self, st, kind, default=None):
        """Overview box for a resource. Repos with one or two stacks group what a stack creates by role
        (compute, storage, security...); bigger repos keep one box per stack folder."""
        if st.get("downloaded"):
            return TF_DL_GROUP   # module internals stay apart from what this repo itself declares
        n = getattr(self, "n_own", len(self.stacks))
        if n <= 2:
            role = tf_role(kind)
            return role if n == 1 else f"{st['name']} · {role}"
        return default or st["name"]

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
        # a downloaded external module sits with what it creates (a Lambda module under Compute)
        grp = TF_DL_GROUP if st.get("downloaded") else st["name"]
        self.m.node(sid, st["name"], kind, first, 1, group=grp, module=self.module, symbol=st["name"],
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
            kind = "tfdata" if addr.startswith("data.") else tf_kind(r["type"])
            self.m.node(nid, addr, kind, r["file"], r["line"],
                        group=self.role_group(st, kind), module=self.module, snippet=r["snippet"], symbol=addr, detail=det,
                        hint=tf_friendly(r["type"]),
                        extra=[{"title": "Settings", "cols": ["Attribute", "Value"],
                                "rows": [[a, mask_value(a, re.sub(r"\s+", " ", e)[:120])] for a, e, _ in r["attrs"][:40]]}])
            items[addr] = (nid, r)
            opt = self.optional_note(st, r["attrs"])
            if opt:
                self.m.nodes[nid]["optional"] = opt
        for name, mc in st["modules"].items():
            nid = self.nid(st, "module." + name)
            det = f"Calls module {mc['source']}" + (f" version {mc['version']}" if mc["version"] else "") + "."
            mkind = tf_module_kind(mc["local"] or tf_source_name(mc["source"]) if mc["source"] else name)
            self.m.node(nid, f"module.{name}", "module", mc["file"], mc["line"], group=self.role_group(st, mkind), module=self.module,
                        snippet=mc["snippet"], symbol=f"module.{name}", detail=det,
                        hint="module " + (tf_source_name(mc["source"]) if mc["source"] and not mc["source"].startswith(".") else
                                          (mc["local"] or mc["source"])),
                        extra=[{"title": "Inputs passed to the module", "cols": ["Input", "Value"],
                                "rows": [[k, mask_value(k, re.sub(r"\s+", " ", v)[:120])] for k, v in mc["inputs"].items()]}])
            items["module." + name] = (nid, mc)
            opt = self.optional_note(st, [(k, v, 0) for k, v in mc["inputs"].items()])
            if opt:
                self.m.nodes[nid]["optional"] = opt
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
                users = [f"module.{n}" for n, x in st["modules"].items() if x["source"] == mc["source"]]
                self.m.node(ext, tf_source_name(mc["source"]), "module",
                            group=self.role_group(st, tf_module_kind(tf_source_name(mc["source"])), "external modules"),
                            module=self.module,
                            hint=mc["source"][:60],
                            detail=f"External module {mc['source']}" + (f" version {mc['version']}" if mc["version"] else "")
                                   + f". Used by {', '.join(users)}. Its code is not in this repository.")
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
            info["Used by"] = ", ".join(st["callers"][:6]) + (f" and {len(st['callers']) - 6} more" if len(st["callers"]) > 6 else "")
        if st.get("downloaded"):
            info["Source"] = st["downloaded"] + " (code read from .terraform/modules, downloaded by terraform init)"
        if st["outputs"]:
            info["Outputs"] = ", ".join(st["outputs"])
        first = next((f for f in st["files"] if f.endswith("main.tf")), st["files"][0] if st["files"] else "")
        self.m.entry(type="STACK" if st["root"] else "MODULE", method="ROOT" if st["root"] else "MODULE",
                     path=st["name"], handler=sid, file=first, line=1, module=self.module, info=info, symbol=st["name"])
        for addr, r in st["resources"].items():
            if r["type"] == "aws_apigatewayv2_route":
                rk = next((hcl_unquote(e) for a, e, _ in r["attrs"] if a == "route_key"), "")
                mm = re.match(r"(\w+)\s+(\S+)", rk)
                self.m.entry(type="API GATEWAY", method=(mm.group(1) if mm else "ANY"), path=(mm.group(2) if mm else rk),
                             handler=self.nid(st, addr), file=r["file"], line=r["line"], module=self.module,
                             info={"Stack": st["name"], "Resource": addr}, symbol=addr)
            if r["type"] in ("aws_lb_listener_rule", "aws_alb_listener_rule"):
                for a, e, _ in r["attrs"]:
                    if a.endswith("path_pattern.values"):
                        for v in re.findall(r'"([^"]+)"', e):
                            self.m.entry(type="LB RULE", method="ANY", path=v, handler=self.nid(st, addr),
                                         file=r["file"], line=r["line"], module=self.module,
                                         info={"Stack": st["name"], "Resource": addr}, symbol=addr)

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
                env = tf_env_of(rel(st["dir"], p), folder_env)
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
            # files split by region: each "env / region" column = shared env file + the region file
            for key in [k for k in raw if " / " in k]:
                base = key.split(" / ")[0]
                if base in raw and base != "default":
                    raw[key] = dict(raw[base], **raw[key])
                    for f in files:
                        if f["env"] == base:
                            f["shared"] = True
            if not raw["default"]:
                del raw["default"]
                files = [f for f in files if f["env"] != "default"]
            if len(raw) > 1 or folder_env != "default":
                if folder_env != "default" and set(raw) <= {"default", folder_env}:
                    continue  # covered by the env-folder comparison below
                self.families.append(self._family(f"{st['name']}/*.tfvars", raw, files))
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
                self.families.append(self._family(f"{st['name']} (values chosen by terraform.workspace)", raw, files))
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
                        # Terraform loads terraform.tfvars and *.auto.tfvars of the stack folder by itself;
                        # every other file only counts when passed with -var-file
                        auto = os.path.dirname(p) == st["dir"] and (os.path.basename(p) in ("terraform.tfvars", "terraform.tfvars.json")
                                                                      or ".auto.tfvars" in os.path.basename(p))
                        given.setdefault(it["name"], []).append(rel(self.proot, p) + (" (loaded automatically)" if auto else " (only with -var-file)"))
            for k, v in st["variables"].items():
                if v["default"] is None:
                    out.append({"stack": st["name"], "name": k, "type": v["type"], "description": v["description"],
                                "sensitive": v["sensitive"], "set_in": given.get(k, []),
                                "declared": f"{v['file']}:{v['line']}"})
        return out

    def optional_note(self, st, attrs):
        """count / for_each make a block optional or repeated: say so instead of drawing it as always created.
        In a downloaded module, simple switches (count = var.x ? 1 : 0) are checked against each call."""
        a = {k: v for k, v, _ in attrs}
        if "for_each" in a:
            return "one copy per item in " + re.sub(r"\s+", " ", a["for_each"])[:60]
        if "count" not in a:
            return ""
        c = re.sub(r"\s+", " ", a["count"]).strip()
        m = re.fullmatch(r"(!?)\s*\(?\s*var\.(\w+)\s*\)?\s*\?\s*(\d+)\s*:\s*(\d+)", c)
        if not m:
            cond = re.match(r"(.+?)\s*\?\s*\d+\s*:\s*0\s*$", c)
            return ("only if " + cond.group(1))[:80] if cond else f"count = {c[:60]}"
        neg, var, yes, no = m.group(1) == "!", m.group(2), int(m.group(3)), int(m.group(4))
        note = f"only if {'!' if neg else ''}var.{var}"
        calls = st.get("calls") or []
        if st.get("downloaded") and calls:
            default = (st["variables"].get(var) or {}).get("default")
            made = 0
            known = 0
            for mc in calls:
                v = mc["inputs"].get(var, default)
                v = (v or "").strip().lower() if isinstance(v, str) else v
                if v in ("true", "false"):
                    known += 1
                    on = (v == "true") != neg
                    made += 1 if (yes if on else no) > 0 else 0
            if known == len(calls):
                note += f" · created by {made} of {len(calls)} calls in this repo"
            elif known:
                note += f" · created by {made} of {known} calls with a fixed value ({len(calls) - known} decided at run time)"
        return note

    # ---------------- Step Functions: the runtime flow ----------------
    def _template_calls(self, expr):
        """templatefile("path", { k = expr, ... }) and file("path") inside an expression."""
        out = []
        for m in re.finditer(r'\b(templatefile|file)\(\s*"([^"]+)"', expr):
            path, vars_ = m.group(2), {}
            if m.group(1) == "templatefile":
                b = expr.find("{", m.end())
                if b >= 0:
                    depth, j = 0, b
                    while j < len(expr):
                        depth += {"{": 1, "}": -1}.get(expr[j], 0)
                        if depth == 0:
                            break
                        j += 1
                    for km in re.finditer(r'(?m)^\s*"?([\w-]+)"?\s*[=:]\s*(.+?)\s*,?\s*$', expr[b + 1:j].replace(",", "\n")):
                        vars_[km.group(1)] = km.group(2)
            out.append((path, vars_))
        return out

    def _load_asl(self, st, path):
        p = re.sub(r"^\$\{path\.(module|root|cwd)\}/?", "", path)
        full = os.path.normpath(os.path.join(st["dir"], p))
        if not os.path.isfile(full):
            return None, full
        txt = read(full) or ""
        txt = re.sub(r"(?m)^\s*%\{[^}]*\}\s*$", "", txt)            # template directives
        txt = re.sub(r"%\{[^}]*\}", "", txt)
        txt = re.sub(r'(?<!")\$\{[^}]+\}(?!")', "0", txt)             # unquoted placeholders
        try:
            data = json.loads(txt)
        except ValueError:
            return None, full
        return (data if isinstance(data, dict) and "States" in data and "StartAt" in data else None), full

    def step_functions(self, st):
        """A state machine definition (Amazon States Language) is the order things happen at run time:
        draw it as its own flow, each task linked to the Lambda/table/queue it uses."""
        owners = [("module." + n, mc["inputs"].items()) for n, mc in st["modules"].items()] + \
                 [(a, [(k, e) for k, e, _ in r["attrs"]]) for a, r in st["resources"].items()]
        for owner, attrs in owners:
            for k, e in attrs:
                for path, vars_ in self._template_calls(e):
                    asl, full = self._load_asl(st, path)
                    if asl:
                        self._draw_asl(st, owner, asl, full, vars_)

    def _target_of(self, st, val, vars_):
        """${name} in a task -> templatefile variable -> the Terraform block it references."""
        for name in re.findall(r"\$\{(\w+)\}", str(val)):
            expr = vars_.get(name)
            if not expr:
                continue
            found, _ = self.refs(st, expr)
            # an ARN is usually built from lookups (data.aws_region, data.aws_caller_identity, var.*) plus the
            # one thing that matters (module.x / aws_lambda_function.y): prefer what is actually deployed
            def rank(r):
                head = r[0].split(".")[0]
                return 2 if head in ("data", "var", "local") else 0 if head == "module" or "." in r[0] else 1
            for ref, sub in sorted(found, key=rank):
                if rank((ref, sub)) == 2 and len(found) > 1:
                    continue
                return self.nid(st, ref), name
        return None, None

    def _draw_asl(self, st, owner, asl, full, vars_):
        frel = rel(self.proot, full)
        root = f"{self.module}:sfn:{frel}"
        owner_label = owner.replace("module.", "")
        group = "Step Function flows (run time)"
        self.m.node(root, f"Step Function {owner_label}", "sfn", frel, 1, group=group, module=self.module,
                    detail=f"State machine defined in {frel}, deployed by {owner}. This is the order things happen when it runs.",
                    hint=f"{len(asl['States'])} states · {frel}")
        self.m.edge(self.nid(st, owner), root, "definition")
        seq = self.m.extra_seq
        text = read(full) or ""
        def line_of(name):
            m = re.search(r'"%s"\s*:\s*\{' % re.escape(name), text)
            return text.count("\n", 0, m.start()) + 1 if m else 1
        def draw(states, start, prefix, entry_from, label="", par=None, loop=False):
            ids = {}
            for name, sdef in states.items():
                sid = f"{root}:{prefix}{name}"
                ids[name] = sid
                t = sdef.get("Type", "Task")
                kind = {"Task": "sfntask", "Choice": "sfnchoice", "Parallel": "sfnpar", "Map": "sfnpar",
                        "Succeed": "sfnend", "Fail": "sfnend"}.get(t, "sfnstep")
                res = str(sdef.get("Resource", ""))
                what = re.sub(r"^arn:aws:states:::", "", res).split(".")[0] if res.startswith("arn:aws:states:::") else ("Lambda" if "${" in res else res[:40])
                hint = t + (f" · {what}" if what and t == "Task" else "")
                if sdef.get("Retry"):
                    hint += " · retries"
                self.m.node(sid, name, kind, frel, line_of(name), group=group, module=self.module, hint=hint,
                            detail=sdef.get("Comment", "") or f"{t} state", snippet=json.dumps(sdef, indent=2)[:1500])
            def link(a, b, lbl="", cond=False, p=None, lp=False, step=1):
                if b:
                    self.m.edge(a, b, lbl)
                    seq[a + "\t" + b] = {"step": step, "line": None, "par": p, "cond": cond, "loop": lp, "defer": False, "exact": True}
            link(entry_from, ids.get(start), label, par is not None, par, loop)
            for name, sdef in states.items():
                sid = ids[name]
                t = sdef.get("Type", "Task")
                if sdef.get("Next"):
                    link(sid, ids.get(sdef["Next"]), "", step=2)
                for i, ch in enumerate(sdef.get("Choices") or []):
                    cond = ch.get("Variable", "") + " " + next((k for k in ch if k not in ("Next", "Variable")), "")
                    link(sid, ids.get(ch.get("Next")), cond.strip()[:30] or "if", True, step=1 + i)
                if sdef.get("Default"):
                    link(sid, ids.get(sdef["Default"]), "otherwise", True, step=len(sdef.get("Choices") or []) + 1)
                for c in sdef.get("Catch") or []:
                    link(sid, ids.get(c.get("Next")), "on error", True, step=3)
                if t == "Parallel":
                    for bi, br in enumerate(sdef.get("Branches") or []):
                        draw(br.get("States", {}), br.get("StartAt"), f"{prefix}{name}/b{bi}/", sid, "branch", par=f"par:{sid}")
                if t == "Map":
                    it = sdef.get("ItemProcessor") or sdef.get("Iterator") or {}
                    draw(it.get("States", {}), it.get("StartAt"), f"{prefix}{name}/each/", sid, "for each item", loop=True)
                if t == "Task":
                    params = sdef.get("Parameters") or sdef.get("Arguments") or {}
                    cands = [sdef.get("Resource", "")] + [v for k, v in params.items() if re.match(
                        r"(FunctionName|TableName|QueueUrl|Bucket|TopicArn|StateMachineArn|ClusterArn)", k)]
                    for v in cands:
                        tid, var = self._target_of(st, v, vars_)
                        if tid and tid in self.m.nodes:
                            self.m.edge(sid, tid, "uses " + var)
                            seq[sid + "\t" + tid] = {"step": 1, "line": None, "par": None, "cond": False, "loop": False, "defer": False, "exact": True}
            return ids
        draw(asl["States"], asl["StartAt"], "", root)
        self.m.entry(type="STEP FUNCTION", method="FLOW", path=f"{owner_label}", handler=root, file=frel, line=1,
                     module=self.module, symbol=owner,
                     info={"Definition": frel, "Deployed by": owner, "States": str(len(asl["States"])), "Starts at": asl["StartAt"],
                           "What this shows": "the order steps run at run time (from the state machine definition), not Terraform's build order"})

    def self_check(self):
        """Count resource/data/module blocks a second, independent way (a plain line scan) and compare
        with what the HCL reader found, so the report says whether anything was missed."""
        missing, total = [], 0
        for st in self.stacks.values():
            if st.get("downloaded"):
                continue
            for f in st["files"]:
                path = os.path.join(self.proot, f)
                text = re.sub(r"(?s)/\*.*?\*/", "", read(path) or "")
                text = re.sub(r"(?m)^\s*(#|//).*$", "", text)
                for m in re.finditer(r'(?m)^\s*(resource|data|module)\s+"([^"]+)"(?:\s+"([^"]+)")?', text):
                    kind, a, b = m.groups()
                    addr = f"module.{a}" if kind == "module" else (f"data.{a}.{b}" if kind == "data" else f"{a}.{b}")
                    total += 1
                    found = addr in st["resources"] or addr in st["data"] or (kind == "module" and a in st["modules"])
                    if not found:
                        missing.append(f"{addr} ({f})")
        if not total:
            return ""
        if not missing:
            return f"all {total} resource, data and module blocks accounted for"
        return f"{len(missing)} of {total} blocks not read: " + ", ".join(missing[:5])

    def lock_versions(self):
        """Provider versions terraform init actually selected (.terraform.lock.hcl of the repo's stacks)."""
        out = {}
        for st in self.stacks.values():
            if st.get("downloaded"):
                continue
            txt = read(os.path.join(st["dir"], ".terraform.lock.hcl")) if os.path.isfile(os.path.join(st["dir"], ".terraform.lock.hcl")) else ""
            for m in re.finditer(r'provider\s+"([^"]+)"\s*\{([^}]*)\}', txt):
                v = re.search(r'\bversion\s*=\s*"([^"]+)"', m.group(2))
                if v:
                    out[m.group(1).split("/")[-1]] = v.group(1)
        return out

    def stack_facts(self):
        stack, facts = [], {}
        if self.tf_version:
            stack.append(f"Terraform {self.tf_version}")
        locked = self.lock_versions()
        for name, (src_, ver) in sorted(self.providers.items()):
            lk = locked.get(src_.lower().split("/")[-1] if "/" in src_ else name) or locked.get(name)
            shown = f"{lk} (locked; requires {ver})" if lk and ver and lk != ver else (lk or ver)
            stack.append(f"{name} provider {shown}".strip())
            self.deps.insert(0, {"name": src_, "version": (lk + (f" (requires {ver})" if ver and ver != lk else "")) if lk else (ver or "(any)"),
                                 "scope": "provider" + (" · version from .terraform.lock.hcl" if lk else "")})
        for b in sorted(self.backends):
            stack.append(f"{b} state backend")
        own = [s for s in self.stacks.values() if not s.get("downloaded")]
        dl = [s for s in self.stacks.values() if s.get("downloaded")]
        facts["Root stacks (you apply these)"] = ", ".join(s["name"] for s in own if s["root"]) or "-"
        facts["Reusable modules"] = ", ".join(s["name"] for s in own if not s["root"]) or "-"
        if dl:
            facts["Downloaded module code read"] = ", ".join(s["name"] for s in dl)
        facts["Resources declared"] = str(sum(len(s["resources"]) for s in own)) + \
            (f" in this repo (+{sum(len(s['resources']) for s in dl)} inside downloaded modules)" if dl else "")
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


CLOUD_REGION = re.compile(r"(?<![a-z])((?:us|eu|ap|sa|ca|me|af|il|mx|cn)-(?:gov-)?(?:north|south|east|west|central|"
                          r"northeast|southeast|northwest|southwest)-\d)(?![0-9])", re.I)


def tf_env_of(path, folder_env="default"):
    """Environment (and cloud region, when the files are split by region) of a variable file:
    vars/dev_env.tfvars -> dev, env/dev/us-east-1.tfvars -> dev / us-east-1."""
    parts = re.split(r"[\\/]", path.lower())
    stem = re.sub(r"(\.auto)?\.tfvars(\.json)?$|\.(hcl|tfbackend)$", "", parts[-1])
    env = None
    for part in [stem] + parts[-2::-1]:
        e = env_from_name(part.replace("-", "_")) or ENV_ALIASES.get(part)
        if e:
            env = e
            break
    if not env:
        env = folder_env if stem in ("terraform", "") or folder_env != "default" else stem
    region = CLOUD_REGION.search(path)
    return f"{env} / {region.group(1).lower()}" if region else env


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
            mainf = next((f for f in st["files"] if f.endswith("main.tf")), st["files"][0] if st["files"] else "")
            src = f"{mainf}:1" if mainf else st["name"]
            backends = [rel(st["dir"], p) for p in st["tfvars"] if p.endswith((".hcl", ".tfbackend"))]
            varfiles = [rel(st["dir"], p) for p in st["tfvars"] if p.endswith((".tfvars", ".tfvars.json"))
                        and os.path.basename(p) != "terraform.tfvars" and not p.endswith(".auto.tfvars")]
            if backends:
                for b in backends:
                    out.append({"cmd": f"{cd} init -backend-config={b}", "runs": "", "what": explain_cmd("terraform init") + f" ({env_from_name(b) or b} state)", "source": src, "kind": "terraform"})
            else:
                out.append({"cmd": f"{cd} init", "runs": "", "what": explain_cmd("terraform init"), "source": src, "kind": "terraform"})
            # group variable files the way they are used: a region file goes together with its environment's shared file
            folder_env, _ = detect_env(st["rel"] + "/x.tf")
            by_env = {}
            for v in varfiles:
                by_env.setdefault(tf_env_of(v, folder_env), []).append(v)
            runs = []
            for e, vs in sorted(by_env.items(), key=lambda kv: env_rank(kv[0])):
                base = e.split(" / ")[0]
                if " / " in e:
                    runs.append((e, by_env.get(base, []) + vs))
                elif not any(k.startswith(e + " / ") for k in by_env):
                    runs.append((e, vs))
            for envn, vs in runs or [(env_from_name(st["rel"]), [])]:
                flag = "".join(f" -var-file={v}" for v in vs)
                envn = None if envn == "default" else envn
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
            if not p or p.startswith(("#", "![", "[![", "```", "<", "|", "---", "===", ">")) or re.match(r"^[=-]+$", p):
                continue
            lines = [l.strip() for l in p.splitlines() if l.strip()]
            if lines and all(re.match(r"^([-*+]|\d+[.)])\s", l) for l in lines):
                continue   # a list (often the table of contents), not a description
            p = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", p)
            p = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", p)
            p = re.sub(r"[*_`]{1,3}", "", p)
            p = re.sub(r"\s+", " ", p).strip()
            if re.search(r"(?i)^(be sure to|make sure to|see also|for more info|check out|this project was (bootstrapped|generated)|"
                         r"getting started|table of contents|todo)\b|go/\w+.*go/\w+", p):
                continue
            p = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", p).strip()
            if len(p) > 25:
                out.append(p)
            if sum(len(x) for x in out) > 350:
                break
        text = " ".join(out)
        if len(text) > 600:
            cut = text[:600]
            end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
            text = cut[:end + 1] if end > 200 else cut.rsplit(" ", 1)[0] + "…"
        return text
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
    base, _, region = e.partition(" / ")
    return (ENV_ORDER.index(base) if base in ENV_ORDER else 50, base, region)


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


def flow_text(e, nodes, seq=None):
    lines = []
    seq = seq or {}
    for a, b, lbl in e["flow"]["edges"][:25]:
        m = seq.get(a + "\t" + b)
        how = ""
        if m:
            how = f" (step {m['step']}" + (", in parallel" if m["par"] else "") + (", only if a condition holds" if m["cond"] else "") + \
                  (", in a loop" if m["loop"] else "") + ")"
        lines.append(f"    {nodes[a]['label']} -> {nodes[b]['label']}" + (f" [{lbl}]" if lbl else "") + how)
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
        ft = flow_text(e, data["nodes"], data.get("seq"))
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


REVIEW_KINDS = {"db", "http", "queue", "service", "component", "repository", "client", "controller", "function",
                "handler", "page", "hook", "storage", "cache", "external"}


def apply_corrections(model, root, path):
    """Corrections found by a review (for example an AI assistant using the audit prompt) are added from a
    separate file, never by editing the report. Each one must give its evidence as file:line, and projmap
    checks it mechanically: the file must exist in the project and the line (or the 3 lines around it) must
    mention what is being added. What passes is drawn in its own style ("added by review"), so it is never
    mixed up with what the compiler confirmed. What fails is listed with the reason, and not drawn."""
    try:
        with open(path, encoding="utf-8") as fh:
            c = json.load(fh)
    except (OSError, ValueError) as e:
        say(_c("31", f"corrections file not read: {e}"))
        return {"file": path, "error": str(e)}
    rep = {"file": os.path.basename(path), "reviewer": str(c.get("reviewer", ""))[:120], "nodes": [], "edges": [],
           "entries": [], "notes": [], "rejected": []}
    lines_cache = {}

    def evidence(ev, *words):
        m = re.match(r"^(.+?):(\d+)$", str(ev or "").strip())
        if not m:
            return None, "no evidence: give it as path/to/file:line"
        f, ln = m.group(1).replace("\\", "/").lstrip("./"), int(m.group(2))
        full = os.path.normpath(os.path.join(root, f))
        if not full.startswith(os.path.abspath(root)) or not os.path.isfile(full):
            return None, f"{f} is not a file in this project"
        if full not in lines_cache:
            lines_cache[full] = (read(full) or "").splitlines()
        src = lines_cache[full]
        if not 1 <= ln <= len(src):
            return None, f"{f} has no line {ln}"
        near = " ".join(src[max(0, ln - 4):ln + 3]).lower()
        toks = [t for w in words if w for t in re.findall(r"[A-Za-z_][\w-]{2,}", str(w))]
        if toks and not any(t.lower() in near for t in toks):
            return None, f"{f}:{ln} does not mention {', '.join(sorted(set(toks))[:3])}"
        return (f, ln), ""

    def ref(x):
        """a node id, or a label/symbol that names exactly one box"""
        if not x:
            return None
        if x in model.nodes:
            return x
        hits = [i for i, n in model.nodes.items() if x in (n["label"], n.get("symbol"), n["label"].rstrip("()"))]
        return hits[0] if len(hits) == 1 else None

    for n in c.get("add_nodes") or []:
        nid, label, kind = str(n.get("id") or ""), str(n.get("label") or ""), str(n.get("kind") or "external")
        if not nid or not label:
            rep["rejected"].append({"item": f"node {label or nid}", "why": "a node needs an id and a label"})
            continue
        if nid in model.nodes:
            rep["rejected"].append({"item": f"node {label}", "why": "already in the report"})
            continue
        ok, why = evidence(n.get("evidence"), n.get("mention") or label)
        if not ok:
            rep["rejected"].append({"item": f"node {label}", "why": why})
            continue
        model.node(nid, label, kind if kind in REVIEW_KINDS else "external", file=ok[0], line=ok[1],
                   group=str(n.get("group") or label), module=n.get("module") or (model.nodes[next(iter(model.nodes))]["module"] if model.nodes else ""),
                   detail=f"Added by review: {str(n.get('why') or n.get('detail') or '')[:300]}")
        model.reviewed_nodes.add(nid)
        rep["nodes"].append({"id": nid, "label": label, "evidence": f"{ok[0]}:{ok[1]}"})
    for e in c.get("add_edges") or []:
        a, b = ref(e.get("from")), ref(e.get("to"))
        item = f"call {e.get('from')} -> {e.get('to')}"
        if not a or not b:
            rep["rejected"].append({"item": item, "why": "from/to must be a node id (or a name that matches exactly one box)"})
            continue
        if (a, b) in model.edges:
            rep["rejected"].append({"item": item, "why": "already in the report"})
            continue
        tn = model.nodes[b]
        ok, why = evidence(e.get("evidence"), e.get("mention") or re.sub(r"\(\)$", "", tn["label"]).split(".")[-1])
        if not ok:
            rep["rejected"].append({"item": item, "why": why})
            continue
        if model.nodes[a].get("file") and ok[0] != model.nodes[a]["file"]:
            rep["rejected"].append({"item": item, "why": f"the evidence must be in the caller's file ({model.nodes[a]['file']})"})
            continue
        model.edge(a, b, str(e.get("label") or ""))
        model.reviewed_edges.add((a, b))
        model.review_lines[(a, b)] = ok[1]
        rep["edges"].append({"from": a, "to": b, "evidence": f"{ok[0]}:{ok[1]}", "why": str(e.get("why") or "")[:200]})
    for e in c.get("add_entries") or []:
        h = ref(e.get("handler"))
        item = f"entry {e.get('method', '')} {e.get('path', '')}"
        if not h:
            rep["rejected"].append({"item": item, "why": "handler must be a node id (or a name that matches exactly one box)"})
            continue
        if any(x.get("handler") == h and x.get("path") == e.get("path") for x in model.entries):
            rep["rejected"].append({"item": item, "why": "already in the report"})
            continue
        ok, why = evidence(e.get("evidence"), e.get("mention") or e.get("path"))
        if not ok:
            rep["rejected"].append({"item": item, "why": why})
            continue
        model.entry(type=str(e.get("type") or "ENTRY")[:20], method=str(e.get("method") or "")[:12], path=str(e.get("path") or ""),
                    handler=h, file=ok[0], line=ok[1], module=model.nodes[h]["module"], symbol=model.nodes[h]["label"],
                    info={"Added by review": str(e.get("why") or "")[:200]}, reviewed=True)
        rep["entries"].append({"handler": h, "path": e.get("path"), "evidence": f"{ok[0]}:{ok[1]}"})
    for nt in c.get("notes") or []:
        h = ref(nt.get("node"))
        if not h:
            rep["rejected"].append({"item": f"note on {nt.get('node')}", "why": "node not found"})
            continue
        ok, why = evidence(nt.get("evidence")) if nt.get("evidence") else ((None, None), "")
        if why:
            rep["rejected"].append({"item": f"note on {nt.get('node')}", "why": why})
            continue
        txt = str(nt.get("text") or "")[:500]
        model.nodes[h]["detail"] = (model.nodes[h].get("detail") or "") + f". Review note: {txt}"
        rep["notes"].append({"node": h, "text": txt})
    say(_c("32" if not rep["rejected"] else "33",
           f"corrections: {len(rep['edges'])} call(s), {len(rep['nodes'])} box(es), {len(rep['entries'])} entry point(s), "
           f"{len(rep['notes'])} note(s) added; {len(rep['rejected'])} rejected"))
    for r in rep["rejected"][:10]:
        say(f"   rejected {r['item']}: {r['why']}")
    return rep


def analyze(root, corrections=None, max_nodes=90):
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
    review = apply_corrections(model, root, corrections) if corrections else None
    model.flows(max_nodes=max_nodes)
    capped = [e for e in model.entries if len(e["flow"]["nodes"]) >= max_nodes]
    if capped:
        say(_c("33", f"{len(capped)} flow(s) reached the {max_nodes}-box limit and were cut; run again with --max-nodes 300 to see all of them"))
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
        "seq": model.sequence(), "spring_beans": model.spring_beans,
        "review": dict(review or {}, edges_keys=sorted(a + "\t" + b for a, b in model.reviewed_edges)) if review else None,
        "max_nodes": max_nodes,
        "tf_roles": sorted(TF_ROLES.values()) + [TF_DL_GROUP],
        "exact": {"report": EXACT["report"], "edges": sorted(a + "\t" + b for a, b in model.exact_edges)},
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
.gsearch{position:absolute;right:20px;top:10px;width:min(420px,45vw);z-index:20}
.gsearch input{width:100%;padding:7px 10px;border:1px solid var(--line);border-radius:8px;font:inherit;font-size:13px;background:var(--bg,#fff)}
.gs-res{display:none;position:absolute;left:0;right:0;top:38px;max-height:60vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.12)}
.gs-res.on{display:block}.gs-res a{display:block;padding:7px 10px;border-bottom:1px solid var(--line);cursor:pointer;text-decoration:none;color:inherit}
.gs-res a:hover,.gs-res a.k{background:#eff6ff}.gs-res .s{color:var(--muted);font-size:12px}.gs-res .h{padding:6px 10px;font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:#f8fafc}
@media (max-width:900px){.gsearch{position:static;width:auto;margin-bottom:6px}}
header{position:sticky}
nav{display:flex;gap:4px;margin-top:8px;flex-wrap:wrap}
nav button{border:0;background:none;padding:8px 12px;font:inherit;color:var(--muted);cursor:pointer;border-bottom:2px solid transparent}
nav button.on{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
main{padding:18px 20px 60px;max-width:1600px}
section{display:none}section.on{display:block}
h2{font-size:16px;margin:22px 0 8px}h2:first-child{margin-top:0}
h3{font-size:14px;margin:16px 0 6px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px}
.card.wide{display:grid;grid-template-columns:minmax(0,1.1fr) minmax(0,1fr);gap:6px 28px;align-items:start}.card.wide>.c-left,.card.wide>.c-right{min-width:0}
@media (max-width:1000px){.card.wide{display:block}}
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
.icon-btn{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;flex:none;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--muted);cursor:pointer;padding:0;transition:background .12s,color .12s}
.icon-btn:hover{background:#eef2f7;color:var(--ink)}.icon-btn svg{width:16px;height:16px}
.side-head{display:flex;gap:6px;align-items:center;margin-bottom:6px}.side-head input{flex:1;min-width:0}
.fl-rail{display:none}
.split.nolist{grid-template-columns:40px minmax(0,1fr)}.split.nolist>.fl-side{display:none}
.split.nolist>.fl-rail{display:flex;flex-direction:column;align-items:center;gap:12px;padding:6px 0 12px;position:sticky;top:8px;height:calc(100vh - 210px);background:var(--panel);border:1px solid var(--line);border-radius:10px;cursor:pointer}
.split.nolist>.fl-rail:hover{background:#f8fafc}
.rail-label{writing-mode:vertical-rl;transform:rotate(180deg);font-size:12px;letter-spacing:.04em;color:var(--muted);user-select:none}
.menu-wrap{position:relative;display:inline-block}
.btn-main{background:#1d4ed8;border-color:#1d4ed8;color:#fff;display:inline-flex;align-items:center;gap:6px;font-weight:500}.btn-main:hover{background:#1e40af}.btn-main svg{width:15px;height:15px}
.menu{display:none;position:absolute;right:0;top:calc(100% + 6px);min-width:300px;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 12px 32px rgba(15,23,42,.16);padding:6px;z-index:1200}
.menu.on{display:block}.menu .sep{height:1px;background:var(--line);margin:6px 4px}
.menu .mh{font-size:11px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);padding:6px 10px 4px}
.menu button{display:flex;gap:10px;align-items:flex-start;width:100%;text-align:left;background:none;border:0;border-radius:8px;padding:8px 10px;cursor:pointer;font:inherit;color:var(--ink)}
.menu button:hover,.menu button:focus-visible{background:#eff6ff;outline:none}.menu button svg{width:18px;height:18px;flex:none;margin-top:1px;color:#1d4ed8}
.menu button b{display:block;font-weight:500;font-size:13px}.menu button span{display:block;font-size:12px;color:var(--muted)}
.toast{position:fixed;left:50%;bottom:28px;transform:translate(-50%,20px);background:#0f172a;color:#fff;padding:10px 16px;border-radius:10px;font-size:13px;box-shadow:0 10px 30px rgba(0,0,0,.25);opacity:0;transition:opacity .18s,transform .18s;z-index:2000;pointer-events:none}
.toast.on{opacity:1;transform:translate(-50%,0)}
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
.gfull{display:flex}.gfull>svg{margin:auto;flex:none}
g.sqb rect{fill:var(--node,#fff);stroke:#94a3b8;stroke-width:1}g.sqb text{font:600 11px system-ui,sans-serif;fill:#334155}
g.sqb.par rect{fill:#ede9fe;stroke:#7c3aed}g.sqb.par text{fill:#5b21b6}
path.edge.par{stroke:#7c3aed;stroke-dasharray:0}path.edge.cond{stroke-dasharray:6 4}
svg.focus g.sqb{opacity:.1}svg.focus g.sqb.on{opacity:1}
.sqt{display:inline-block;min-width:18px;padding:0 5px;border-radius:9px;border:1px solid #94a3b8;font:600 11px system-ui,sans-serif;text-align:center}.sqt.par{background:#ede9fe;border-color:#7c3aed;color:#5b21b6}
.sq-wrap{padding:12px 16px}.sq-arrow{color:#94a3b8;margin:2px 0 2px 24px}.sq{list-style:none;margin:6px 0 6px 12px;padding:0 0 0 18px;border-left:2px solid #cbd5e1}
.sq-step{position:relative;margin:10px 0}.sq-n{position:absolute;left:-31px;top:8px;width:22px;height:22px;border-radius:11px;background:#fff;border:2px solid #64748b;font:700 11px system-ui,sans-serif;display:flex;align-items:center;justify-content:center}
.sq-n.par{border-color:#7c3aed;background:#ede9fe;color:#5b21b6}
.sq-box{display:inline-block;background:var(--node,#fff);border:1px solid #cbd5e1;border-left:5px solid;border-radius:8px;padding:6px 10px;cursor:pointer;max-width:100%}.sq-box:hover,.sq-box.on{box-shadow:0 0 0 2px var(--accent,#2563eb)}
.sq-box.hl{opacity:.6;padding:3px 8px}
.sq-par{border:2px dashed #a78bfa;border-radius:10px;padding:6px 10px;background:#faf5ff}.sq-par-h{font:600 12px system-ui,sans-serif;color:#6d28d9;margin-bottom:6px}
.sq-lanes{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-start}.sq-lanes>.sq-item{flex:1 1 220px;min-width:0}
.sq-item details{margin-left:6px}.sq-item summary{cursor:pointer;color:var(--muted,#64748b);font-size:12px;margin:4px 0}
.sq-b{display:inline-block;font-size:11px;padding:0 6px;border-radius:8px}.sq-b.c{background:#fef3c7;color:#92400e}.sq-b.l{background:#dcfce7;color:#166534}
.trust{margin:10px 0;display:grid;gap:4px}.trust>div{padding:6px 10px;border-radius:8px;font-size:13px}.trust .ok,.trustline.ok{background:#ecfdf5;color:#065f46}.trust .warn,.trustline.warn{background:#fffbeb;color:#92400e}.trust .mid,.trustline.mid{background:#eff6ff;color:#1e3a8a}
.trustline{padding:5px 10px;border-radius:8px;font-size:12.5px;margin:6px 0}
path.edge.guess{stroke-dasharray:2 4;stroke:#d97706}
path.edge.rev{stroke-dasharray:7 4;stroke:#7c3aed;stroke-width:1.8}
g.node.rev rect.box{stroke-dasharray:6 3}
.gpan{cursor:grab}.gpan.drag{cursor:grabbing;user-select:none}
.legend{display:flex;flex-wrap:wrap;gap:10px;font-size:12px;color:var(--muted);margin:8px 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px;vertical-align:-1px}
svg.focus g.node{opacity:.16}svg.focus g.node.on{opacity:1}svg.focus path.edge{opacity:.05}svg.focus path.edge.on{opacity:1;stroke:var(--accent);stroke-width:1.8}svg.focus text.elbl{opacity:.1}svg.focus text.elbl.on{opacity:1}
.seg{display:inline-flex}.seg .btn{border-radius:0}.seg .btn:first-child{border-radius:7px 0 0 7px}.seg .btn:last-child{border-radius:0 7px 7px 0;margin-left:-1px}.btn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.tree{padding:10px 6px;font-size:13px;min-width:max-content}.tr{padding:4px 10px;cursor:pointer;border-radius:6px;white-space:nowrap}.tr:hover{background:var(--soft)}.tr.on{background:var(--hl)}.tr i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}
g.node{cursor:pointer}g.node:hover rect.box{stroke-width:2.2}
g.node.sel rect.box{stroke-width:3}
g.node.mark rect.box{fill:#fef9c3;stroke:#ca8a04;stroke-width:3}
path.edge{fill:none;stroke:var(--muted);stroke-width:1.3;opacity:.7}
path.edge.hot{stroke:var(--accent);opacity:1;stroke-width:2}
text.elbl{font-size:10.5px;fill:var(--muted)}
aside{position:fixed;top:0;right:0;width:min(520px,100vw);height:100vh;background:var(--panel);border-left:1px solid var(--line);box-shadow:-8px 0 24px rgba(0,0,0,.12);transform:translateX(105%);transition:transform .18s;z-index:1100;overflow:auto;padding:16px 18px 40px}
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
  <div class="gsearch"><input type="search" id="gs" placeholder="Find a file, class or function… (press / )" autocomplete="off"><div id="gs-res" class="gs-res"></div></div>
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
  stack:{c:"#7c3aed",t:"Terraform root stack"}, sfn:{c:"#db2777",t:"Step Function (run-time flow)"},
  sfntask:{c:"#0f766e",t:"Step: task"}, sfnchoice:{c:"#ca8a04",t:"Step: choice (if/else)"}, sfnpar:{c:"#7c3aed",t:"Step: parallel / map"},
  sfnstep:{c:"#64748b",t:"Step: wait / pass"}, sfnend:{c:"#16a34a",t:"Step: end (succeed / fail)"}, module:{c:"#9333ea",t:"Terraform module"}, network:{c:"#0284c7",t:"Network"},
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
const handlerGroup = e => GROUP_OF[e.handler] || (e.type === "ROUTE" ? "(page component not found)" : "(handler not found)");
const MULTI = D.modules.length > 1;
const gLabel = g => g ? (MULTI && g.module ? `${g.label} · ${g.module}` : g.label) : "(not found in the code)";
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
  const args = [nodes, edges, opts];
  host._redraw = () => drawGraph(host, ...args);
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
  // a shared box (called from several depths) gets a dashed copy next to each short caller, so
  // no caller needs a long line across the diagram; the full box (with what it calls) stays once
  if (opts.split !== false) {
    const orig = n0;
    for (let v = 0; v < orig; v++) {
      if (inn[v].length < 2) continue;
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
  // siblings keep the order of the calls in the code (step 1 on top)
  const stepOf = [];
  E.forEach(e => { const m = SQ(nodes[e.u].id, nodes[e.v].id); const st = m ? m.step + (m.line || 0) * 1e-6 : 99; (e.chain || [e.u, e.v]).slice(1).forEach(x => { if (stepOf[x] === undefined || st < stepOf[x]) stepOf[x] = st; }); });
  const bary = (v, adj) => (adj[v].length ? adj[v].reduce((s, u) => s + pos[u], 0) / adj[v].length : pos[v]) + (adj === inn2 ? (stepOf[v] || 0) * 1e-3 : 0);
  for (let it = 0; it < 10; it++) {
    for (let r = 1; r < layers.length; r++) { const k = new Map(layers[r].map(v => [v, bary(v, inn2)])); layers[r].sort((a, b) => k.get(a) - k.get(b)); layers[r].forEach((v, i) => { pos[v] = i; }); }
    for (let r = layers.length - 2; r >= 0; r--) { const k = new Map(layers[r].map(v => [v, bary(v, out2)])); layers[r].sort((a, b) => k.get(a) - k.get(b)); layers[r].forEach((v, i) => { pos[v] = i; }); }
  }
  // last pass from left to right, so calls from one box are listed top to bottom in code order
  for (let r = 1; r < layers.length; r++) { const k = new Map(layers[r].map(v => [v, bary(v, inn2)])); layers[r].sort((a, b) => k.get(a) - k.get(b)); layers[r].forEach((v, i) => { pos[v] = i; }); }
  const F1 = "600 13px system-ui,-apple-system,Segoe UI,Roboto,sans-serif", F2 = "11.5px system-ui,-apple-system,Segoe UI,Roboto,sans-serif";
  const H = 50, DH = 6, HG = 80, PAD = 24;
  let VG = 16;
  const W = [], HH = [];
  for (let i = 0; i < total; i++) {
    if (i < n0) { const n = nodes[i]; W[i] = Math.min(340, Math.max(150, Math.max(tw(trunc(n.label, 40), F1), tw(trunc(n.sub || "", 46), F2)) + 34)); HH[i] = H; }
    else { W[i] = 0; HH[i] = DH; }
  }
  const colW = layers.map(L => Math.max(40, ...L.map(v => W[v])));
  // full screen: spread the rows out so the diagram fills the screen's shape, not just its top
  if (host.classList.contains("gfull")) {
    const fullW = colW.reduce((a, b) => a + b, 0) + HG * Math.max(0, colW.length - 1) + PAD * 2;
    const want = fullW * (window.innerHeight - 70) / Math.max(300, window.innerWidth - 20) - PAD * 2 - 30;
    const colsH = layers.map(L => [L.reduce((s, v) => s + HH[v], 0), Math.max(0, L.length - 1)]);
    for (let g = 80; g > 16; g -= 2) { if (Math.max(...colsH.map(([h, n]) => h + n * g)) <= want) { VG = g; break; } }
  }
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
  let badges = "";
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
    const m = nodes[u] && nodes[v] ? SQ(nodes[u].id, nodes[v].id) : null;
    const guess = nodes[u] && nodes[v] && isGuess(nodes[u].id, nodes[v].id);
    const rev = nodes[u] && nodes[v] && isReviewed(nodes[u].id, nodes[v].id);
    svg += `<path class="edge${m && m.par ? " par" : ""}${m && m.cond ? " cond" : ""}${guess ? " guess" : ""}${rev ? " rev" : ""}" data-u="${u}" data-v="${v}" d="${d}" marker-end="url(#arr)"/>`;
    if (m && e.chain !== null && opts.seq !== false) {
      const t = sqMark(m), bw = Math.max(18, t.length * 7 + 8), bx = X[v] - bw - 10, by = Y[v] + H / 2 - 9;
      badges += `<g class="sqb${m.par ? " par" : ""}" data-u="${u}" data-v="${v}"><title>${esc(sqTip(m))}</title><rect x="${bx}" y="${by}" width="${bw}" height="18" rx="9"/><text x="${bx + bw / 2}" y="${by + 13}" text-anchor="middle">${esc(t)}</text></g>`;
    }
    if (e.l && opts.edgeLabels !== false) svg += `<text class="elbl" data-u="${u}" data-v="${v}" x="${lx}" y="${ly}" text-anchor="middle">${esc(trunc(e.l, 18))}</text>`;
  });
  svg += badges;
  nodes.forEach((n, i) => {
    const c = kc(n.kind);
    svg += `<g class="node${(D.review && (D.review.nodes || []).some(x => x.id === n.id)) ? " rev" : ""}${n.id === opts.selected ? " sel" : ""}${opts.marked && opts.marked.has(n.id) ? " mark" : ""}" data-i="${i}" transform="translate(${X[i]},${Y[i]})">
      <title>${esc((n.title || n.label) + (n._copy ? " (same box, repeated next to this caller)" : ""))}</title>
      <rect class="box" width="${W[i]}" height="${H}" rx="9" fill="var(--node)" stroke="${c}" stroke-width="1.4"${n._copy ? ' stroke-dasharray="5 3"' : n.optional ? ' stroke-dasharray="1.5 3"' : ""}${n.optional && / 0 of /.test(n.optional) ? ' opacity="0.45"' : ""}/>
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
  const fitScale = () => Math.min(host.classList.contains("gfull") ? 1.6 : 1, (host.clientWidth - 20) / width, host.classList.contains("gfull") ? (host.clientHeight - 60) / height : 99);
  const setFull = on => {
    host.classList.toggle("gfull", on);
    document.body.style.overflow = on ? "hidden" : "";
    host._redraw();  // lays the diagram out again for the new size
  };
  if (!window._gfullEsc) { window._gfullEsc = true; document.addEventListener("keydown", ev => { if (ev.key === "Escape") document.querySelectorAll(".gfull [data-full]").forEach(b => b.click()); });
    let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => document.querySelectorAll(".gfull").forEach(h => h._redraw && h._redraw()), 150); }); }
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
  // tall diagrams: start with the first box in view instead of empty space above it
  requestAnimationFrame(() => {
    const r0 = nodes.findIndex((n, i) => i < n0 && !inn[i].length);
    if (r0 >= 0 && height * scale > host.clientHeight) host.scrollTop = Math.max(0, (Y[r0] + H / 2) * scale - host.clientHeight / 2);
  });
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
    s.querySelectorAll("path.edge,text.elbl,g.sqb").forEach(p => p.classList.toggle("on", keep.has(+p.dataset.u) && keep.has(+p.dataset.v)));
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
  const rec = (id, depth, lbl, m) => {
    const n = byId.get(id);
    if (!n) return;
    const again = seen.has(id);
    seen.add(id);
    html += `<div class="tr" style="padding-left:${10 + depth * 24}px" data-id="${esc(id)}">${depth ? '<span class="muted">└─</span> ' : ""}${m ? `<span class="sqt${m.par ? " par" : ""}" title="${esc(sqTip(m))}">${esc(sqMark(m))}</span> ` : ""}<i style="background:${kc(n.kind)}"></i><b>${esc(n.label)}</b>${lbl ? ` <span class="tag">${esc(lbl)}</span>` : ""} <span class="muted small mono">${esc(n.sub || "")}</span>${again ? ' <span class="muted small">(already shown above)</span>' : ""}</div>`;
    if (!again && depth < 40) (kids[id] || []).map(([b, l]) => [b, l, SQ(id, b)]).sort((x, y) => (x[2] ? x[2].step : 1e9) - (y[2] ? y[2].step : 1e9)).forEach(([b, l, m]) => rec(b, depth + 1, l, m));
  };
  roots.forEach(r => rec(r, 0, ""));
  nodes.forEach(n => { if (!seen.has(n.id)) rec(n.id, 0, ""); });
  host.innerHTML = `<div class="tree">${html}</div>`;
  host.querySelectorAll(".tr").forEach(el => { el.onclick = () => { host.querySelectorAll(".tr.on").forEach(x => x.classList.remove("on")); el.classList.add("on"); onClick(byId.get(el.dataset.id)); }; });
}
let SHOW_HELPERS = false, FLOW_VIEW = "diagram";
const SQ = (a, b) => (D.seq || {})[a + "\t" + b];
// Terraform boxes that group what a stack creates by role (Compute, Storage...): click opens their parts
const isRoleGroup = g => !!g && g.members.length > 1 && (D.tf_roles || []).some(r => g.label === r || g.label.endsWith(" · " + r));
const EXACT_EDGES = new Set(((D.exact || {}).edges) || []);
const EXACT_MODS = new Set((((D.exact || {}).report) || []).filter(r => r.exact).map(r => r.module));
const CODE_KINDS = new Set(["controller", "service", "repository", "component", "client", "page", "handler", "function", "hook"]);
// a call between two pieces of code that the compiler (or parser) did not confirm. These are never drawn
// unless the reader asks for them: every line in a diagram is one the compiler confirmed.
let SHOW_GUESSES = false;
const REVIEWED = new Set(((D.review || {}).edges_keys) || []);
const isReviewed = (a, b) => REVIEWED.has(a + "\t" + b);
const isGuess = (a, b) => { if (isReviewed(a, b)) return false; const na = D.nodes[a], nb = D.nodes[b]; return !!(na && nb && CODE_KINDS.has(na.kind) && CODE_KINDS.has(nb.kind) && !EXACT_EDGES.has(a + "\t" + b) && a !== "__entry"); };
function guessReason(mod) {
  const r = (((D.exact || {}).report) || []).find(x => x.module === mod && x.ecosystem !== "Spring beans");
  if (r && !r.exact) return r.detail;
  return "the compiler read this project, but could not resolve these particular calls (for example Kotlin code, code generated at build time, or a file that does not compile)";
}
function trustLine(edges, unconfirmed) {
  const code = edges.filter(([a, b]) => { const na = D.nodes[a], nb = D.nodes[b]; return na && nb && CODE_KINDS.has(na.kind) && CODE_KINDS.has(nb.kind); });
  const lbl = id => (D.nodes[id] || {}).label || id;
  if (unconfirmed.length && !SHOW_GUESSES) {
    const mods = [...new Set(unconfirmed.map(([a]) => D.nodes[a].module))];
    return `<div class="trustline mid">✓ Every line drawn was confirmed by the compiler. <b>${unconfirmed.length} call${unconfirmed.length === 1 ? "" : "s"} could not be confirmed, so ${unconfirmed.length === 1 ? "it is" : "they are"} not drawn:</b>
      <span class="mono">${unconfirmed.slice(0, 6).map(([a, b]) => esc(lbl(a) + " → " + lbl(b))).join(", ")}${unconfirmed.length > 6 ? ", …" : ""}</span>.
      Why: ${mods.map(m => esc(guessReason(m))).join(" ")}</div>`;
  }
  if (unconfirmed.length) return `<div class="trustline warn">⚠ Showing ${unconfirmed.length} unconfirmed call${unconfirmed.length === 1 ? "" : "s"} as dotted orange lines: they were found by reading the text, not by the compiler, and may be wrong.</div>`;
  const rev = edges.filter(([a, b]) => isReviewed(a, b)).length;
  if (!code.length && !rev) return "";
  if (rev) return `<div class="trustline mid">✓ ${code.filter(([a, b]) => !isReviewed(a, b)).length} call(s) confirmed by the compiler. <b style="color:#7c3aed">${rev} added by review</b> (purple dashed): projmap checked that the file and line given as evidence mention the call, but the compiler did not confirm ${rev === 1 ? "it" : "them"}.</div>`;
  return `<div class="trustline ok">✓ Every call in this flow was confirmed by the compiler: this is exactly what the code calls.</div>`;
}
const sqMark = m => m ? `${m.defer ? "end" : m.step}${m.par ? "‖" : ""}${m.cond ? "?" : ""}${m.loop ? "↻" : ""}` : "";
const sqTip = m => !m ? "" : [`Step ${m.step} in the caller's code` + (m.line ? ` (line ${m.line})` : ""),
  m.par ? "runs at the same time as the other calls with this number" : "", m.cond ? "only runs under a condition (if/else/switch)" : "",
  m.loop ? "inside a loop: can run many times" : "", m.defer ? "deferred: runs when the function returns" : "",
  m.exact ? "order confirmed by the compiler" : ""].filter(Boolean).join("; ");
function drawSeq(host, nodes, edges, roots, helperIds, onClick) {
  const byId = new Map(nodes.map(n => [n.id, n]));
  const helpers = new Set(helperIds || []);
  const kids = {};
  edges.forEach(([a, b, l]) => { if (byId.has(a) && byId.has(b)) (kids[a] = kids[a] || []).push([b, l]); });
  const box = (b, m, l) => {
    const n = byId.get(b), h = helpers.has(b) && !SHOW_HELPERS;
    return `<div class="sq-box${h ? " hl" : ""}" data-id="${esc(b)}" style="border-left-color:${kc(n.kind)}" title="${esc(sqTip(m))}">
      <b>${esc(n.label)}</b>${l ? ` <span class="tag">${esc(l)}</span>` : ""}${m && m.cond ? ' <span class="sq-b c">only if…</span>' : ""}${m && m.loop ? ' <span class="sq-b l">↻ in a loop</span>' : ""}${h ? ' <span class="tag">helper</span>' : ""}
      <div class="muted small mono">${esc(n.sub || "")}${m && m.line ? ` · called at line ${m.line}` : ""}</div></div>`;
  };
  const steps = (id, depth, path) => {
    const list = (kids[id] || []).map(([b, l]) => ({b, l, m: SQ(id, b)}));
    if (!list.length) return "";
    list.sort((x, y) => (x.m ? x.m.step : 1e9) - (y.m ? y.m.step : 1e9));
    const groups = [];
    list.forEach(c => { const k = c.m ? "s" + c.m.step : "u"; const g = groups.find(g => g.k === k); if (g) g.items.push(c); else groups.push({k, items: [c]}); });
    return `<ol class="sq">` + groups.map(g => {
      const par = g.items.length > 1 && g.items.some(c => c.m && c.m.par);
      const num = g.k === "u" ? "·" : g.items[0].m.step;
      const inner = c => {
        const sub = !path.has(c.b) && depth < 12 && !(helpers.has(c.b) && !SHOW_HELPERS) ? steps(c.b, depth + 1, new Set([...path, c.b])) : "";
        const cnt = (kids[c.b] || []).length;
        return `<div class="sq-item">${box(c.b, c.m, c.l)}${sub ? `<details${/^sfn/.test(byId.get(c.b).kind) ? " open" : ""}><summary>${cnt} call${cnt === 1 ? "" : "s"} inside ${esc(byId.get(c.b).label)}</summary>${sub}</details>` : ""}</div>`;
      };
      return `<li class="sq-step${par ? " par" : ""}"><span class="sq-n${par ? " par" : ""}" title="${g.k === "u" ? "Order not found in the code" : "Step " + num}">${num}</span>
        ${par ? `<div class="sq-par"><div class="sq-par-h">‖ These ${g.items.length} run at the same time</div><div class="sq-lanes">${g.items.map(inner).join("")}</div></div>` : g.items.map(inner).join("")}</li>`;
    }).join("") + `</ol>`;
  };
  if (/:tf:/.test(roots[0] || "") && !(D.entries.find(e => e.handler === roots[0]) || {}).type?.startsWith("STEP")) {
    host.innerHTML = `<div class="sq-wrap"><div class="note">Terraform has no call order to show: <b>plan/apply</b> creates everything at the same time, except where one block uses another (a reference or <span class="mono">depends_on</span>). Those "must exist first" links are the arrows in the Diagram view.</div></div>`;
    return;
  }
  let root = roots[0], head = "";
  const seen = new Set();
  while (byId.get(root) && (kids[root] || []).length === 1 && !SQ(root, kids[root][0][0]) && !seen.has(root)) {
    seen.add(root); head += box(root, null, "") + '<div class="sq-arrow">↓</div>'; root = kids[root][0][0];
  }
  const rn = byId.get(root);
  host.innerHTML = `<div class="sq-wrap"><div class="note small">Read top to bottom: numbers are the order of the calls in the code. <b>‖</b> marks calls that run at the same time (goroutines, errgroup, Promise.all, CompletableFuture, executors). <span class="sq-b c">only if…</span> runs only under a condition; <span class="sq-b l">↻ in a loop</span> can run many times. Worked out from the code, not from a live run.</div>
    ${head}${rn ? box(root, null, "") : ""}${rn ? steps(root, 0, new Set([...seen, root])) : ""}</div>`;
  host.querySelectorAll(".sq-box").forEach(el => { el.onclick = ev => { ev.stopPropagation(); host.querySelectorAll(".sq-box.on").forEach(x => x.classList.remove("on")); el.classList.add("on"); onClick(byId.get(el.dataset.id)); }; });
}
function renderFlow(nodes0, edges0, roots, helperIds, onClick, opts) {
  window.RERENDER = () => renderFlow(nodes0, edges0, roots, helperIds, onClick, opts);
  // unconfirmed calls are left out, and so is anything reachable only through them
  const unconfirmed = edges0.filter(([a, b]) => isGuess(a, b));
  const edges = SHOW_GUESSES ? edges0 : edges0.filter(([a, b]) => !isGuess(a, b));
  const reachOf = es => {
    const r = new Set(roots), out = {}, stack = [...roots];
    es.forEach(([a, b]) => (out[a] = out[a] || []).push(b));
    while (stack.length) { const x = stack.pop(); (out[x] || []).forEach(y => { if (!r.has(y)) { r.add(y); stack.push(y); } }); }
    return r;
  };
  // drop only boxes that were reachable through an unconfirmed call and no other way
  const full = reachOf(edges0), kept = reachOf(edges);
  const nodes = nodes0.filter(n => kept.has(n.id) || !full.has(n.id));
  window.CUR_HELPERS = new Set(helperIds || []);
  const hidden = SHOW_HELPERS ? new Set() : new Set(helperIds);
  const ns = nodes.filter(n => !hidden.has(n.id));
  const es = edges.filter(([a, b]) => !hidden.has(a) && !hidden.has(b));
  const tools = $("#fl-tools");
  const names = helperIds.map(h => (D.nodes[h] || {}).label).filter(Boolean);
  tools.innerHTML = `<span class="seg"><button class="btn${FLOW_VIEW === "diagram" ? " on" : ""}" data-v="diagram">Diagram</button><button class="btn${FLOW_VIEW === "tree" ? " on" : ""}" data-v="tree">Tree</button><button class="btn${FLOW_VIEW === "seq" ? " on" : ""}" data-v="seq" title="The order of the calls, and which run at the same time">Sequence</button></span>
    ${helperIds.length ? `<button class="btn" id="fl-help">${SHOW_HELPERS ? "Hide" : "Show"} ${helperIds.length} helper function${helperIds.length === 1 ? "" : "s"}</button>` : ""}
    ${unconfirmed.length ? `<button class="btn" id="fl-guess" title="Calls found by reading the text, not confirmed by the compiler">${SHOW_GUESSES ? "Hide" : "Show"} ${unconfirmed.length} unconfirmed call${unconfirmed.length === 1 ? "" : "s"}</button>` : ""}
    <span class="muted small">${FLOW_VIEW === "diagram" ? "Numbers on the arrows are the call order (‖ same time, ? only if, ↻ loop). Click a box to highlight its path; click empty space to clear." : FLOW_VIEW === "seq" ? "The calls in the order the code makes them. Click a box to see where it is coded." : "Each line is one step; indentation shows who calls whom. Click a line to see where it is coded."}</span>`;
  tools.querySelectorAll("[data-v]").forEach(b => { b.onclick = () => { FLOW_VIEW = b.dataset.v; renderFlow(nodes0, edges0, roots, helperIds, onClick, opts); }; });
  if ($("#fl-help")) $("#fl-help").onclick = () => { SHOW_HELPERS = !SHOW_HELPERS; renderFlow(nodes0, edges0, roots, helperIds, onClick, opts); };
  if ($("#fl-guess")) $("#fl-guess").onclick = () => { SHOW_GUESSES = !SHOW_GUESSES; REACH = null; renderFlow(nodes0, edges0, roots, helperIds, onClick, opts); };
  if (FLOW_VIEW === "tree") drawTree($("#fl-diagram"), ns, es, roots, onClick);
  else if (FLOW_VIEW === "seq") drawSeq($("#fl-diagram"), nodes, edges, roots, helperIds, onClick);
  else drawGraph($("#fl-diagram"), ns, es, Object.assign({onClick}, opts || {}));
  if ($("#fl-trust")) $("#fl-trust").innerHTML = trustLine(es, unconfirmed);
  window.LAST_VIEW = {nodes: ns, edges: es, roots, opts: Object.assign({}, opts || {}, {marked: null})};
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
const ICON = {
  left: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 17l-5-5 5-5"/><path d="M18 17l-5-5 5-5"/></svg>',
  right: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 17l5-5-5-5"/><path d="M6 17l5-5-5-5"/></svg>',
  share: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="M7 8l5-5 5 5"/><path d="M5 15v4a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-4"/></svg>',
  chev: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:13px;height:13px"><path d="M6 9l6 6 6-6"/></svg>',
  image: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>',
  download: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="M7 10l5 5 5-5"/><path d="M5 21h14"/></svg>',
  vector: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="5" cy="19" r="2"/><circle cx="19" cy="5" r="2"/><path d="M7 19c6 0 4-14 10-14"/></svg>',
  code: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M16 18l6-6-6-6"/><path d="M8 6l-6 6 6 6"/></svg>',
  text: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h16"/><path d="M4 12h10"/><path d="M4 18h13"/></svg>',
};
function toast(msg) {
  let t = $("#toast");
  if (!t) { t = document.createElement("div"); t.id = "toast"; t.className = "toast"; document.body.appendChild(t); }
  t.textContent = msg; t.classList.add("on");
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 2200);
}
// ---------- export of the current flow ----------
const fileSafe = s => (s || "flow").replace(/[^\w.-]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 80) || "flow";
function flowSvg() {
  // draw the flow exactly as shown (same boxes, helpers and options) off screen, then make it self-contained
  const v = window.LAST_VIEW;
  if (!v) return null;
  const host = document.createElement("div");
  host.style.cssText = "position:absolute;left:-100000px;top:0;width:4000px;height:3000px;overflow:hidden";
  document.body.appendChild(host);
  try {
    drawGraph(host, v.nodes, v.edges, Object.assign({}, v.opts || {}, {onClick: () => {}}));
    const svg = host.querySelector("svg");
    if (!svg) return null;
    const w = +svg.dataset.w || svg.viewBox.baseVal.width, h = +svg.dataset.h || svg.viewBox.baseVal.height;
    const clone = svg.cloneNode(true);
    const props = ["fill", "fill-opacity", "stroke", "stroke-width", "stroke-dasharray", "stroke-opacity", "opacity", "font-family",
                   "font-size", "font-weight", "font-style", "text-anchor", "dominant-baseline", "visibility", "display"];
    const a = [svg, ...svg.querySelectorAll("*")], b = [clone, ...clone.querySelectorAll("*")];
    a.forEach((el, k) => { const cs = getComputedStyle(el); b[k].setAttribute("style", props.map(p => `${p}:${cs.getPropertyValue(p)}`).join(";")); });
    clone.setAttribute("width", w); clone.setAttribute("height", h);
    clone.querySelectorAll("[data-u],[data-id]").forEach(el => { el.removeAttribute("data-u"); el.removeAttribute("data-v"); });
    const bg = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    bg.setAttribute("width", "100%"); bg.setAttribute("height", "100%"); bg.setAttribute("fill", "#ffffff");
    clone.insertBefore(bg, clone.firstChild);
    return {text: '<?xml version="1.0" encoding="UTF-8"?>\n' + new XMLSerializer().serializeToString(clone), w, h};
  } finally { host.remove(); }
}
function flowPng() {
  return new Promise((resolve, reject) => {
    const sv = flowSvg();
    if (!sv) return reject(new Error("no diagram"));
    const scale = Math.max(1, Math.min(2, 16000 / Math.max(sv.w, sv.h)));
    const img = new Image();
    img.onload = () => {
      const c = document.createElement("canvas");
      c.width = Math.round(sv.w * scale); c.height = Math.round(sv.h * scale);
      const g = c.getContext("2d"); g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height); g.scale(scale, scale); g.drawImage(img, 0, 0);
      c.toBlob(bl => bl ? resolve(bl) : reject(new Error("png")), "image/png");
    };
    img.onerror = () => reject(new Error("render"));
    img.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(sv.text);
  });
}
function saveBlob(blob, name) {
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name;
  document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 4000);
}
function flowMarkdown(title, meta) {
  // the whole flow as an indented outline in call order, with where each step is coded
  const v = window.LAST_VIEW; if (!v) return "";
  const byId = new Map(v.nodes.map(n => [n.id, n]));
  const kids = {};
  v.edges.forEach(([a, b, l]) => { if (byId.has(a) && byId.has(b)) (kids[a] = kids[a] || []).push([b, l]); });
  const order = (a, list) => list.slice().sort((x, y) => ((SQ(a, x[0]) || {}).step || 999) - ((SQ(a, y[0]) || {}).step || 999));
  const where = id => { const n = D.nodes[id] || byId.get(id) || {}; return n.file ? `${n.file}${n.line ? ":" + n.line : ""}` : (byId.get(id) || {}).sub || ""; };
  const lines = [], seen = new Set();
  const walk = (id, depth, l, m) => {
    const n = byId.get(id);
    const flags = m ? [m.step ? "step " + sqMark(m) : "", m.cond ? "only if a condition is true" : "", m.loop ? "in a loop" : ""].filter(Boolean).join(", ") : "";
    lines.push(`${"  ".repeat(depth)}- **${n.label}**${l ? ` \`${l}\`` : ""}${flags ? ` _(${flags})_` : ""}${where(id) ? ` — \`${where(id)}\`` : ""}${seen.has(id) ? " _(already shown above)_" : ""}`);
    if (seen.has(id)) return; seen.add(id);
    order(id, kids[id] || []).forEach(([b, lb]) => walk(b, depth + 1, lb, SQ(id, b)));
  };
  (v.roots || [v.nodes[0] && v.nodes[0].id]).filter(r => byId.has(r)).forEach(r => walk(r, 0, "", null));
  const trust = ($("#fl-trust") || {}).innerText || "";
  return [`## ${title}`, "", ...meta.filter(Boolean).map(x => `- ${x}`), trust ? `- ${trust.trim()}` : "", "",
          "Steps in call order (indentation = who calls whom; ‖ = runs at the same time):", "", ...lines, "",
          `_Generated by ${D.tool} on ${D.generated}._`].join("\n");
}
function exportMenu(btnId, title, meta) {
  const btn = $("#" + btnId), menu = $("#" + btnId + "-menu");
  if (!btn || !menu) return;
  const name = fileSafe(title);
  menu.innerHTML = `<div class="mh">Diagram</div>
    <button data-x="copyimg">${ICON.image}<div><b>Copy diagram as image</b><span>Paste straight into Teams, Slack, Word, Confluence or an email</span></div></button>
    <button data-x="png">${ICON.download}<div><b>Download PNG</b><span>High-resolution picture of the whole flow</span></div></button>
    <button data-x="svg">${ICON.vector}<div><b>Download SVG</b><span>Sharp at any zoom; opens in browsers, draw.io and Figma</span></div></button>
    <div class="sep"></div><div class="mh">Text</div>
    <button data-x="md">${ICON.text}<div><b>Copy as text (Markdown)</b><span>Every step in call order, with the file and line of each</span></div></button>
    <button data-x="mm">${ICON.code}<div><b>Copy as Mermaid</b><span>Renders as a diagram in GitHub, GitLab, Confluence and Notion</span></div></button>`;
  const close = () => menu.classList.remove("on");
  btn.onclick = ev => { ev.stopPropagation(); menu.classList.toggle("on"); if (menu.classList.contains("on")) menu.querySelector("button").focus(); };
  if (!window._menuClose) { window._menuClose = true; document.addEventListener("click", ev => { if (!ev.target.closest(".menu")) document.querySelectorAll(".menu.on").forEach(m => m.classList.remove("on")); });
    document.addEventListener("keydown", ev => { if (ev.key === "Escape") document.querySelectorAll(".menu.on").forEach(m => m.classList.remove("on")); }); }
  menu.querySelectorAll("button").forEach(b => b.onclick = ev => {
    ev.stopPropagation(); close();
    const x = b.dataset.x, v = window.LAST_VIEW;
    if (x === "copyimg") {
      const p = flowPng();
      if (navigator.clipboard && window.ClipboardItem && window.isSecureContext) {
        navigator.clipboard.write([new ClipboardItem({"image/png": p})])
          .then(() => toast("Diagram copied as an image. Paste it anywhere."),
                () => p.then(bl => { saveBlob(bl, name + ".png"); toast("This browser blocked copying images, so the PNG was downloaded instead."); }, () => toast("Could not create the image.")));
      } else p.then(bl => { saveBlob(bl, name + ".png"); toast("This browser cannot copy images, so the PNG was downloaded instead."); }, () => toast("Could not create the image."));
    } else if (x === "png") flowPng().then(bl => { saveBlob(bl, name + ".png"); toast("Downloaded " + name + ".png"); }, () => toast("Could not create the image."));
    else if (x === "svg") { const sv = flowSvg(); if (sv) { saveBlob(new Blob([sv.text], {type: "image/svg+xml"}), name + ".svg"); toast("Downloaded " + name + ".svg"); } }
    else if (x === "md") copy(flowMarkdown(title, meta), null, () => toast("Flow copied as Markdown text."));
    else if (x === "mm") copy(mermaid(v.nodes, v.edges), null, () => toast("Flow copied as Mermaid. Paste it in a ```mermaid block."));
  });
}
function copy(text, btn, cb) {
  const done = () => { if (cb) cb(); if (btn) { const t = btn.textContent; btn.textContent = "Copied"; setTimeout(() => { btn.textContent = t; }, 1200); } };
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
  else fallbackCopy(text, done);
}
function fallbackCopy(text, done) { const t = document.createElement("textarea"); t.value = text; document.body.appendChild(t); t.select(); try { document.execCommand("copy"); } catch (e) {} t.remove(); done(); }
window.copyLoc = (btn) => copy(btn.dataset.c, btn);
const locBox = (file, line) => file ? `<div class="loc"><span class="mono" style="flex:1">${esc(file)}${line ? ":" + line : ""}</span><button class="btn" data-c="${esc(file + (line ? ":" + line : ""))}" onclick="copyLoc(this)">Copy path</button></div>` : `<div class="loc muted">Location not found in the source (library or generated code).</div>`;
const entryLinks = list => list.length ? `<div class="links">${list.slice(0, 60).map(i => { const e = D.entries[i]; return `<a onclick="openFlow(${i})"><span class="m ${esc(e.method)}">${esc(e.method)}</span> ${esc(e.path)}</a>`; }).join("")}${list.length > 60 ? `<div class="muted small">+${list.length - 60} more</div>` : ""}</div>` : `<div class="muted small">None.</div>`;

// which entry points reach a box through confirmed calls only (the same rule as the diagrams)
let REACH = null;
function entriesReaching(id) {
  if (!REACH) {
    REACH = {};
    D.entries.forEach(e => {
      const out = {};
      (e.flow.edges || []).forEach(([a, b]) => { if (SHOW_GUESSES || !isGuess(a, b)) (out[a] = out[a] || []).push(b); });
      const start = e.handler ? [e.handler] : [], seen = new Set(start);
      while (start.length) { const x = start.pop(); (out[x] || []).forEach(y => { if (!seen.has(y)) { seen.add(y); start.push(y); } }); }
      seen.forEach(n => (REACH[n] = REACH[n] || []).push(e.i));
    });
  }
  return REACH[id] || [];
}
let MARKED = null;   // boxes to highlight (yellow) in flows opened from the search or a box's panel
const markFile = f => new Set(Object.values(D.nodes).filter(n => n.file === f).map(n => n.id));
const flowLinks = (list, id, file) => list.length ? `<div class="links">${list.slice(0, 80).map(i => { const e = D.entries[i]; return `<a onclick="MARKED=${file ? `markFile('${esc(file)}')` : `new Set(['${esc(id)}'])`};openFlow(${i})"><span class="m ${esc(e.method)}">${esc(e.method)}</span> ${esc(e.path)}</a>`; }).join("")}${list.length > 80 ? `<div class="muted small">+${list.length - 80} more</div>` : ""}</div>` : `<div class="muted small">No endpoint, route, listener or job reaches it through confirmed calls. It may be unused, or called in a way the compiler cannot see (reflection, generated code).</div>`;

function showFile(file) {
  const ns = Object.values(D.nodes).filter(n => n.file === file).sort((a, b) => (a.line || 0) - (b.line || 0));
  const all = new Set(); ns.forEach(n => entriesReaching(n.id).forEach(i => all.add(i)));
  openDrawer(`<div class="small muted">File</div><h2 style="margin:4px 0 6px;word-break:break-all">${esc(file)}</h2>
    <p class="small">If you change this file, these are the flows that pass through it (${all.size}):</p>${flowLinks([...all], "", file)}
    <h3>What is in it (${ns.length})</h3><div class="links">${ns.map(n => `<a onclick="showNode('${esc(n.id)}')">${esc(n.label)} <span class="muted small">line ${n.line || "?"} · in ${entriesReaching(n.id).length} flow(s)</span></a>`).join("")}</div>`);
}
window.showFile = showFile;
window.markFile = markFile;

function setupSearch() {
  const inp = $("#gs"), res = $("#gs-res");
  if (!inp) return;
  const nodes = Object.values(D.nodes).filter(n => n.file || n.symbol);
  const files = [...new Set(nodes.map(n => n.file).filter(Boolean))];
  let items = [], k = -1;
  const run = () => {
    const q = inp.value.trim().toLowerCase();
    if (q.length < 2) { res.classList.remove("on"); return; }
    const terms = q.split(/\s+/);
    const hit = t => terms.every(x => t.includes(x));
    const fs = files.filter(f => hit(f.toLowerCase())).slice(0, 8);
    const ns = nodes.filter(n => hit(((n.symbol || "") + " " + n.label + " " + (n.file || "")).toLowerCase()))
      .map(n => [n, entriesReaching(n.id).length]).sort((a, b) => b[1] - a[1] || a[0].label.length - b[0].label.length).slice(0, 25);
    items = [];
    let html = "";
    if (fs.length) { html += `<div class="h">Files</div>`; fs.forEach(f => { items.push(() => showFile(f)); html += `<a data-k="${items.length - 1}">${esc(f)}</a>`; }); }
    if (ns.length) { html += `<div class="h">Classes and functions</div>`; ns.forEach(([n, c]) => { items.push(() => showNode(n.id)); html += `<a data-k="${items.length - 1}"><b>${esc(n.label)}</b><div class="s">${esc(loc(n) || (KIND[n.kind] || KIND.component).t)} · in ${c} flow${c === 1 ? "" : "s"}</div></a>`; }); }
    res.innerHTML = html || `<div class="h">Nothing found</div>`;
    res.classList.add("on"); k = -1;
    res.querySelectorAll("[data-k]").forEach(a => { a.onmousedown = ev => { ev.preventDefault(); items[+a.dataset.k](); res.classList.remove("on"); }; });
  };
  inp.oninput = run;
  inp.onfocus = run;
  inp.onblur = () => setTimeout(() => res.classList.remove("on"), 150);
  inp.onkeydown = ev => {
    const as = [...res.querySelectorAll("[data-k]")];
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") { ev.preventDefault(); k = Math.max(0, Math.min(as.length - 1, k + (ev.key === "ArrowDown" ? 1 : -1))); as.forEach((a, j) => a.classList.toggle("k", j === k)); }
    else if (ev.key === "Enter" && as.length) { items[+as[Math.max(k, 0)].dataset.k](); res.classList.remove("on"); inp.blur(); }
    else if (ev.key === "Escape") { res.classList.remove("on"); inp.blur(); }
  };
  document.addEventListener("keydown", ev => { if (ev.key === "/" && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { ev.preventDefault(); inp.focus(); } });
}

function showNode(id) {
  const n = D.nodes[id];
  if (!n) return;
  const H = ($("#t-flows") && $("#t-flows").offsetParent && window.CUR_HELPERS) || new Set();
  const hiddenNow = b => H.has(b) && !SHOW_HELPERS;
  const outs = (OUT[id] || []).filter(([b]) => SHOW_GUESSES || !isGuess(id, b));
  const nHidden = outs.filter(([b]) => hiddenNow(b)).length;
  const calls = outs.map(([b, l]) => `<a onclick="showNode('${esc(b)}')">${esc(D.nodes[b].label)}${l ? ` <span class="tag">${esc(l)}</span>` : ""}${H.has(b) ? ` <span class="tag" title="Small helper or shared utility: hidden in the diagram unless you click Show helper functions">helper${hiddenNow(b) ? ", hidden" : ""}</span>` : ""}</a>`).join("")
    + (nHidden ? `<div class="muted small">${outs.length - nHidden} shown in the diagram, ${nHidden} hidden as helpers.</div>` : "");
  const callers = (IN[id] || []).filter(([a]) => SHOW_GUESSES || !isGuess(a, id)).map(([a]) => `<a onclick="showNode('${esc(a)}')">${esc(D.nodes[a].label)}</a>`).join("");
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
    <h3>Endpoints and routes that reach it</h3><p class="muted small" style="margin:0 0 4px">If you change this, these are the flows to check. Opening one highlights this box.</p>${flowLinks(entriesReaching(id), id)}
    ${n.file ? `<p><a class="small" onclick="showFile('${esc(n.file)}')">Everything in ${esc(base(n.file))} and the flows it is in →</a></p>` : ""}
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

// the parts inside one overview box (a Terraform role group, a package...) as their own diagram,
// with the boxes they connect to outside shown dashed for context
function openParts(gid) {
  const g = GROUP[gid]; if (!g) return;
  FLOW_STATE = {group: gid};
  show("flows");
  history.replaceState(null, "", "#flows:p:" + encodeURIComponent(gid));
  renderFlowList();
  const mem = new Set(g.members);
  const outside = new Set(), edges = [];
  (D.edges || []).forEach(([a, b, l]) => {
    if (isGuess(a, b)) return;   // only confirmed calls
    if (mem.has(a) && mem.has(b)) edges.push([a, b, l]);
    else if (mem.has(a) && D.nodes[b]) { outside.add(b); edges.push([a, b, l]); }
    else if (mem.has(b) && D.nodes[a] && !/:tf:stack:/.test(a)) { outside.add(a); edges.push([a, b, l]); }
  });
  const nodes = flowNodes([...mem]).concat(flowNodes([...outside]).map(n => Object.assign(n, {_copy: true, sub: "outside this group · " + (n.sub || "")})));
  $("#fl-crumbs").innerHTML = `<a onclick="show('overview')">Overview</a> › <b>${esc(gLabel(g))}</b> <span class="muted">(${mem.size} parts)</span>`;
  $("#fl-head").innerHTML = `<div class="card" style="margin-bottom:10px"><span class="menu-wrap" style="float:right;margin-left:10px"><button class="btn btn-main" id="fl-exp" aria-haspopup="menu">${ICON.share} Export ${ICON.chev}</button><div class="menu" id="fl-exp-menu" role="menu"></div></span><b>${esc(g.label)}</b> <span class="muted small"> ${mem.size} parts. Dashed boxes are outside this group: they show what these parts use and what uses them. Click a box to see where it is coded and its settings.</span></div>`;
  const roots = [...mem].filter(id => !edges.some(([a, b]) => b === id && mem.has(a)));
  renderFlow(nodes, edges, roots, [], n => showNode(n.id), {edgeLabels: false});
  exportMenu("fl-exp", g.label, [`${mem.size} parts (combined view)`]);
}
window.openParts = openParts;

// ---------- overview ----------
function renderOverview() {
  const el = $("#t-overview");
  const mods = D.modules.map(m => {
    const CN = {REST: "endpoints", ROUTE: "routes", "STEP FUNCTION": "step function flows", STACK: "root stacks", MODULE: "modules", "API GATEWAY": "API gateway routes", "LB RULE": "load balancer rules", KAFKA: "Kafka listeners", SCHEDULED: "scheduled jobs"};
    const counts = Object.entries(m.counts || {}).map(([k, v]) => `<span class="chip">${v} ${esc(CN[k] || k.toLowerCase())}</span>`).join("");
    const facts = Object.entries(m.facts || {}).filter(([k, v]) => v).map(([k, v]) => `<div>${esc(k)}</div><div class="mono">${esc(v)}</div>`).join("");
    return `<div class="card${D.modules.length === 1 ? " wide" : ""}"><div class="c-left"><div class="small muted">${esc(m.kind_label)} · ${esc(m.rel === "." ? "project root" : m.rel)}</div>
      <h2 style="margin:4px 0">${esc(m.name)}</h2>
      ${m.description ? `<p style="margin:6px 0">${esc(m.description)}</p>` : ""}
      ${m.readme ? `<p class="muted" style="margin:6px 0">${esc(m.readme)}</p>` : ""}
      ${!m.description && !m.readme ? `<p class="muted small">No description or README found. Use the Copilot prompt tab for a summary.</p>` : ""}
      <div class="chips">${(m.stack || []).map(s => `<span class="chip">${esc(s)}</span>`).join("")}</div>
      <div class="chips">${counts}</div></div>
      <div class="c-right">${facts ? `<div class="kv" style="margin-top:8px">${facts}</div>` : ""}</div>
</div>`;
  }).join("");
  const envs = D.env.order.filter(e => e !== "default");
  const cmds = D.modules.filter(m => (m.commands || []).length).map(m => `<details${MULTI ? "" : " open"} class="fam"><summary>How to run it${MULTI ? " · " + esc(m.name) : ""} <span class="muted small">(${m.commands.length} commands)</span></summary><div class="body">
      <p class="muted small" style="margin:0 0 6px">Commands you type in a terminal at the project folder. <b>What it does</b> is a plain-words explanation, <b>Runs</b> is the real command behind the shortcut, <b>Defined in</b> is the file and line where you find it.</p>
      <table><thead><tr><th>Command</th><th style="min-width:260px">What it does</th><th style="min-width:280px">Runs</th><th>Defined in</th></tr></thead><tbody>
      ${m.commands.map(c => `<tr><td class="mono small" style="white-space:nowrap">${esc(c.cmd)}</td><td class="small">${esc(c.what)}</td><td class="v">${esc(c.runs || "–")}</td><td class="mono small" style="white-space:nowrap">${esc(c.source)}</td></tr>`).join("")}</tbody></table></div></details>`).join("");
  const rep = (D.exact || {}).report || [];
  const trust = rep.length ? `<div class="trust">${rep.map(r => `<div class="${r.level === "checked" ? "mid" : r.exact ? "ok" : "warn"}"><b>${esc(r.label || ({exact: "✓ Exact", checked: "◆ Checked (projmap reader)"})[r.level || (r.exact ? "exact" : "")] || "⚠ Patterns only")}</b>${MULTI ? " · " + esc(r.module) : ""} · ${esc(r.ecosystem)}: ${esc(r.detail)}</div>`).join("")}
    <div class="muted small">Exact means the ecosystem's own compiler or parser read the code, the same way the build does, so the calls and routes shown are the ones in the code. Checked means projmap's own reader read every file and passed its self-check, but the official tool could not be used here; the line says why. Patterns only means the compiler could not run, so calls between pieces of code are not drawn in the flows; each flow says which ones it left out and why.</div></div>` : "";
  const RV = D.review;
  const review = RV ? `<div class="trust"><div class="mid"><b style="color:#7c3aed">Review corrections</b> from <span class="mono">${esc(RV.file || "")}</span>${RV.reviewer ? " (" + esc(RV.reviewer) + ")" : ""}:
      ${(RV.edges || []).length} call(s), ${(RV.nodes || []).length} box(es), ${(RV.entries || []).length} entry point(s) and ${(RV.notes || []).length} note(s) added, drawn in purple dashed lines. Each one gave a file and line, and projmap checked that the line mentions it; the compiler did not confirm them.
      ${RV.error ? `<div>Could not read the file: ${esc(RV.error)}</div>` : ""}
      ${(RV.rejected || []).length ? `<details><summary>${RV.rejected.length} rejected (not drawn)</summary><ul class="small">${RV.rejected.map(r => `<li><span class="mono">${esc(r.item)}</span>: ${esc(r.why)}</li>`).join("")}</ul></details>` : ""}</div></div>` : "";
  el.innerHTML = `<div class="grid">${mods}</div>${trust}${review}${cmds}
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
    const tfParts = isRoleGroup(g);
    return {id: g.id, label: g.label, kind: g.kind, sub: (MULTI && g.module ? g.module + " · " : "") + (tfParts ? `${g.members.length} parts · click to open` : n ? `${n} entry point${n > 1 ? "s" : ""} · ${base(g.file)}` : (g.file ? base(g.file) : (KIND[g.kind] || KIND.component).t)), title: g.file || g.label};
  });
  const edges = D.overview.edges.filter(([a, b]) => keep.has(a) && keep.has(b)).map(([a, b, n]) => [a, b, n > 1 ? `${n} calls` : ""]);
  // a project with one entry point (one Terraform stack, one page...) has a 1-2 box architecture:
  // show the parts of that entry point instead, which is what the reader is after
  if (!q && !mod && keep.size <= 3 && D.entries.length) {
    const big = D.entries.map((e, i) => [i, e.flow.nodes.length]).sort((a, b) => b[1] - a[1])[0];
    const e = D.entries[big[0]];
    if (big[1] > keep.size + 2 && D.entries.every(x => handlerGroup(x) === handlerGroup(e))) {
      const hidden = new Set(e.flow.helpers || []);
      const fn = e.flow.nodes.filter(id => !hidden.has(id) && D.nodes[id]).map(id => { const n = D.nodes[id]; return {id, label: n.label, kind: n.kind, sub: n.hint || (n.file ? base(n.file) + (n.line ? ":" + n.line : "") : (KIND[n.kind] || KIND.component).t), title: n.detail || n.label}; });
      const fe = e.flow.edges.filter(([a, b]) => !hidden.has(a) && !hidden.has(b));
      $("#ov-n").textContent = `This project has a single entry point (${entryLabel(e)}), so this shows its ${fn.length} parts. Click a box to see where it is coded; the Flows tab has the call order.`;
      drawGraph($("#ov-diagram"), fn, fe, {edgeLabels: false, split: false, onClick: n => showNode(n.id)});
      return;
    }
  }
  drawGraph($("#ov-diagram"), nodes, edges, {edgeLabels: false, split: false, onClick: n => {
    const hasEntries = D.entries.some(e => handlerGroup(e) === n.id);
    const g = GROUP[n.id], mk = g && (D.modules.find(m => m.name === g.module) || {}).kind;
    if (isRoleGroup(g)) openParts(n.id); else if (hasEntries) openGroup(n.id); else showGroup(n.id);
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
  let hideList = false; try { hideList = localStorage.getItem("projmap.hideList") === "1"; } catch (e) {}
  $("#t-flows").innerHTML = `<div class="split${hideList ? " nolist" : ""}" id="fl-split">
    <div class="fl-side"><div class="side-head"><input type="search" id="fl-q" placeholder="Filter endpoints and routes…"><button class="icon-btn" id="fl-collapse" title="Collapse the list (the diagram gets the full width)" aria-label="Collapse the list">${ICON.left}</button></div><div class="list" id="fl-list"></div></div>
    <div class="fl-rail" id="fl-rail" title="Show the list of endpoints and routes"><button class="icon-btn" aria-label="Show the list">${ICON.right}</button><span class="rail-label">Endpoints and routes</span></div>
    <div><div class="crumbs" id="fl-crumbs"></div><div id="fl-head"></div><div class="toolbar" id="fl-tools"></div><div id="fl-trust"></div><div class="diagram" id="fl-diagram"><div class="empty">Pick an endpoint or route on the left, or click a box in the Overview.</div></div><div id="fl-hidden"></div><div id="fl-info"></div></div></div>`;
  $("#fl-q").oninput = renderFlowList;
  const sp = $("#fl-split");
  const setList = hide => {
    sp.classList.toggle("nolist", hide);
    try { localStorage.setItem("projmap.hideList", hide ? "1" : "0"); } catch (e) {}
    if (window.RERENDER) window.RERENDER();   // redraw so the diagram uses the new width
  };
  $("#fl-collapse").onclick = () => setList(true);
  $("#fl-rail").onclick = () => setList(false);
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
  return ids.map(id => { const n = D.nodes[id]; const where = n.file ? `${base(n.file)}${n.line ? ":" + n.line : ""}` : ""; return {id, label: n.label, kind: n.kind, optional: n.optional || "", sub: [where, n.optional ? "⚑ " + n.optional : n.hint].filter(Boolean).join(" · ") || (KIND[n.kind] || KIND.component).t, title: (loc(n) || n.label) + (n.hint ? "\n" + n.hint : "") + (n.optional ? "\nOptional: " + n.optional : "")}; });
}
let TRAIL = [];
const ENTRY_OF_HANDLER = {};
D.entries.forEach(e => { if (e.handler && (e.type === "STACK" || e.type === "MODULE")) ENTRY_OF_HANDLER[e.handler] = e.i; });
function drill(i) { TRAIL.push(FLOW_STATE.entry); openFlow(i, true); }
window.drill = drill;
function openFlow(i, keepTrail) {
  if (!keepTrail) TRAIL = [];
  const mk = MARKED; MARKED = null;   // highlight only in the flow opened from the search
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
      <span style="flex:1"></span><span class="menu-wrap"><button class="btn btn-main" id="fl-exp" aria-haspopup="menu">${ICON.share} Export ${ICON.chev}</button><div class="menu" id="fl-exp-menu" role="menu"></div></span></div>
      <div class="kv" style="margin-top:8px"><div>Declared in</div><div class="mono">${esc(e.file)}:${e.line}</div><div>Handler</div><div class="mono">${esc(e.symbol || "")}</div>${info}</div></div>`;
  const synth = !(e.type === "STACK" || e.type === "MODULE");
  const nodes = (synth ? [{id: "__entry", label: entryLabel(e), kind: "entry", sub: `${e.type} · ${base(e.file)}:${e.line}`, title: `${e.file}:${e.line}`}] : []).concat(flowNodes(e.flow.nodes));
  const edges = (e.handler && synth ? [["__entry", e.handler, ""]] : []).concat(e.flow.edges);
  const shown = renderFlow(nodes, edges, [synth ? "__entry" : e.handler], e.flow.helpers || [], n => {
    if (n.id === "__entry") return showEntry(i);
    const sub = ENTRY_OF_HANDLER[n.id];
    if (sub !== undefined && sub !== i) return drill(sub);
    showNode(n.id);
  }, {selected: synth ? null : e.handler, marked: mk});
  if (!synth) $("#fl-info").dataset.tf = "1";
  $("#fl-info").innerHTML = (mk && mk.size ? `<div class="note small"><b style="background:#fef9c3;padding:0 4px">Yellow</b> boxes are what you searched for: the part you plan to change.</div>` : "") + legend(nodes.map(n => n.kind)) + (!synth ? `<div class="note small">Purple boxes ending in a folder name (like <span class="mono">modules/app</span>) are module code: click one to open what that module creates. Click any other box to see where it is defined and its settings.</div>` : "") + (e.type === "ROUTE" && !e.flow.nodes.some(n => D.nodes[n].kind === "http") ? `<div class="note small">This page makes no API calls of its own: no fetch/axios call was found in it or in the files it imports. Click a box to see its code.</div>` :
      e.flow.nodes.length <= 1 ? `<div class="note small">Only the handler was found. It may call code the scanner can't follow (reflection, generated clients, dynamic wiring). Click it to open its code.</div>` : "");
  exportMenu("fl-exp", entryLabel(e), [`Type: ${e.type}${e.module ? " · module " + e.module : ""}`, `Declared in: \`${e.file}:${e.line}\``, e.symbol ? `Handler: \`${e.symbol}\`` : ""].concat(Object.entries(e.info || {}).map(([k, v]) => `${k}: ${v}`)));
  window.currentFlow = () => window.LAST_VIEW || {nodes, edges};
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
  $("#fl-head").innerHTML = `<div class="card" style="margin-bottom:10px"><span class="menu-wrap" style="float:right;margin-left:10px"><button class="btn btn-main" id="fl-exp" aria-haspopup="menu">${ICON.share} Export ${ICON.chev}</button><div class="menu" id="fl-exp-menu" role="menu"></div></span><b>${esc(g.label)}</b> <span class="tag">${esc((KIND[g.kind] || KIND.component).t)}</span>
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
  exportMenu("fl-exp", g.label, [`Combined flow of ${(KIND[g.kind] || KIND.component).t}`]);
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
    edges.filter(([a, b]) => id.has(a) && id.has(b)).map(([a, b, l]) => { const t = [sqMark(SQ(a, b)), l].filter(Boolean).join(" "); return `  ${id.get(a)} -->${t ? "|" + q(t) + "|" : ""} ${id.get(b)}`; }).join("\n");
}

// ---------- environments ----------
const ENV_ORDER = ["default", "local", "dev", "review", "int", "test", "qa", "sit", "uat", "stage", "preprod", "perf", "sandbox", "prod"];
const envRank = e => { const i = ENV_ORDER.indexOf(e); return i < 0 ? 50 : i; };
// where each environment name was found, so an empty table never leaves the reader guessing
function springBeans() {
  const SB = D.spring_beans || {};
  const mods = Object.entries(SB);
  if (!mods.length) return "";
  return `<h2>Spring beans by profile</h2><p class="muted small" style="margin:0 0 6px">From Spring itself: its build-time processor prepared the application for each profile and evaluated every @Conditional and @Profile, without starting it or connecting to anything. Only this project's own classes are listed; beans that exist in every profile are folded.</p>` +
    mods.map(([mod, x]) => {
      const vary = x.beans.filter(b => b.profiles.length < x.profiles.length), same = x.beans.filter(b => b.profiles.length === x.profiles.length);
      const row = b => `<tr><td class="mono small">${esc(b.type)}${b.primary ? '<span class="tag">@Primary</span>' : ""}</td><td class="mono small">${esc(b.names.join(", "))}</td>${x.profiles.map(p => `<td>${b.profiles.includes(p) ? "✓" : '<span class="muted">—</span>'}</td>`).join("")}</tr>`;
      const head = `<thead><tr><th>Class</th><th>Bean name</th>${x.profiles.map(p => `<th>${esc(p)}</th>`).join("")}</tr></thead>`;
      return `<div class="card">${mods.length > 1 ? `<h3 style="margin-top:0">${esc(mod)}</h3>` : ""}
        ${vary.length ? `<table>${head}<tbody>${vary.map(row).join("")}</tbody></table>` : `<p class="small" style="margin:0">Every one of this project's ${same.length} beans exists in all profiles checked.</p>`}
        ${vary.length && same.length ? `<details><summary class="small">${same.length} beans that exist in every profile</summary><table>${head}<tbody>${same.map(row).join("")}</tbody></table></details>` : ""}
        ${(x.never || []).length ? `<p class="small"><b>Never created</b> (annotated as a bean, but Spring turns it off in every profile checked, so no flow reaches it): <span class="mono">${x.never.map(esc).join(", ")}</span></p>` : ""}
        ${Object.keys(x.errors || {}).length ? `<p class="muted small">Not processed: ${Object.entries(x.errors).map(([p, e]) => `<b>${esc(p)}</b> (${esc(e)})`).join("; ")}</p>` : ""}</div>`;
    }).join("");
}
function envSources(E, PIPE) {
  const src = {};
  const add = (env, where) => { (src[env] = src[env] || new Set()).add(where); };
  const maps = {};   // env -> file -> number of places (maps keyed by environment, tfvars...)
  const addMap = (env, file, what) => { const m = maps[env] = maps[env] || {}; const k = file.replace(/:\d+$/, ""); m[k] = m[k] || {n: 0, what}; m[k].n++; };
  E.families.forEach(F => F.files.forEach(f => {
    F.envs.includes(f.env) ? add(f.env, f.path) : F.envs.forEach(env => addMap(env, f.path, f.env));
    if (f.shared) F.envs.filter(e => e.startsWith(f.env + " / ")).forEach(e => add(e, f.path + " (shared by every region of " + f.env + ")"));
  }));
  Object.entries(maps).forEach(([env, files]) => Object.entries(files).forEach(([file, x]) => add(env, x.n > 1 ? `${file} (${x.n} ${x.what}s)` : `${file} (${x.what})`)));
  E.ci.forEach(c => add(c.env, ".gitlab-ci.yml job " + c.job));
  PIPE.forEach(p => Object.keys(p.envs).forEach(env => add(env, p.files[0] + " (stage or job names)")));
  const envs = E.order.filter(e => src[e]);
  if (!envs.length) return "";
  const ext = PIPE.flatMap(p => p.includes.filter(i => i.type !== "local").map(i => i.value.split("/").pop()));
  return `<h3>Where the environment names come from</h3>
    <p class="muted small" style="margin:0 0 6px">${E.ci.length ? "" : "This repository's pipeline does not deploy with GitLab <span class=\"mono\">environment:</span> blocks" + (ext.length ? `; its deploy jobs come from ${esc(ext.join(", "))}, outside this repository` : "") + ". "}Values that differ per environment and are not in these files come from CI/CD variables set in GitLab (for Terraform, <span class="mono">TF_VAR_&lt;name&gt;</span>).</p>
    <table><thead><tr><th>Environment</th><th>Found in</th></tr></thead><tbody>${envs.map(e => `<tr><td><b>${esc(e)}</b></td><td class="mono small">${[...src[e]].slice(0, 4).map(esc).join("<br>")}${src[e].size > 4 ? ` <span class="muted">+${src[e].size - 4} more</span>` : ""}</td></tr>`).join("")}</tbody></table>`;
}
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
    <h2>Where each environment runs</h2><div class="card">${E.ci.length || (!pipeEnv && !envSources(E, PIPE)) ? ci : ""}${pipeEnv}${useful}${envSources(E, PIPE)}</div>
    <h2>Key values by environment</h2><p class="muted small" style="margin:0 0 6px">URLs, hosts, context paths, ports and topics found in the configuration.</p>
    <div class="card" style="padding:0;overflow:auto">${factRows.length ? `<table><thead><tr><th>Module</th><th>Key</th>${envs.map(e => `<th>${esc(e)}</th>`).join("")}</tr></thead><tbody>
      ${factRows.map(r => `<tr><td class="small">${esc(r.module)}</td><td class="mono small">${esc(r.key)}<span class="tag">${esc(r.tag)}</span></td>${envs.map(e => cell(r.vals[e])).join("")}</tr>`).join("")}</tbody></table>` : `<div class="empty">No URLs or hosts found.</div>`}</div>
    ${springBeans()}
    <h2>Environment variables the project needs</h2><div class="card">
      ${(E.tf_required || []).length ? `<h3 style="margin-top:0">Terraform inputs with no default</h3><p class="muted small" style="margin:0 0 6px">These must be given a value. When no .tfvars file sets one, it usually comes from a CI variable named TF_VAR_&lt;name&gt; or a -var flag.</p>
        <p class="muted small" style="margin:0 0 6px">Where a value wins, from lowest to highest: the variable's default, <span class="mono">TF_VAR_&lt;name&gt;</span> environment variables (how GitLab CI usually passes them), <span class="mono">terraform.tfvars</span>, <span class="mono">*.auto.tfvars</span>, then <span class="mono">-var-file</span> / <span class="mono">-var</span> on the command line. Files in sub-folders only count when passed with <span class="mono">-var-file</span>.</p>
        <table><thead><tr><th>Stack</th><th>Variable</th><th>Set in</th><th>Declared</th><th>Description</th></tr></thead><tbody>${E.tf_required.map(r => `<tr><td class="mono small" style="white-space:nowrap">${esc(r.stack)}</td><td class="mono"><b>${esc(r.name)}</b>${r.sensitive ? '<span class="tag">sensitive</span>' : ""}</td><td class="v${r.set_in.length ? "" : " inh"}">${r.set_in.length ? esc(r.set_in.join(", ")) : "not in any .tfvars: expect TF_VAR_" + esc(r.name)}</td><td class="mono small">${esc(r.declared)}</td><td class="small">${esc(r.description)}</td></tr>`).join("")}</tbody></table>` : ""}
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

setupSearch(); renderOverview(); renderEndpoints(); renderFlowsShell(); renderEnvs(); renderPipeline(); renderDeps(); renderPrompt();
const h = location.hash.slice(1);
if (h.startsWith("flows:g:")) openGroup(decodeURIComponent(h.slice(8)));
else if (h.startsWith("flows:p:")) openParts(decodeURIComponent(h.slice(8)));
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
    # a redirected or piped console on Windows is cp1252: print symbols it lacks as ? instead of crashing
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    sys.setrecursionlimit(20000)
    ap = argparse.ArgumentParser(description="Map a Spring Boot / React / Go project into one offline HTML page.")
    ap.add_argument("project", nargs="?", default=".", help="project folder (default: current folder)")
    ap.add_argument("-o", "--output", help="HTML file to write (default: projmap-<project>.html in the current folder)")
    ap.add_argument("--json", help="also write the raw data as JSON")
    ap.add_argument("--open", action="store_true", help="open the page in your browser when done")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--no-exact", action="store_true",
                    help="don't use the installed compilers/parsers (go, java, typescript, terraform); read text patterns only")
    ap.add_argument("--corrections", metavar="FILE",
                    help="add calls, boxes, entry points or notes found by a review (JSON, see README). Each needs file:line "
                         "evidence, which projmap checks; they are drawn as 'added by review', never as compiler-confirmed")
    ap.add_argument("--max-nodes", type=int, default=90, metavar="N",
                    help="largest number of boxes in one flow (default 90); flows that reach it say so")
    args = ap.parse_args()
    EXACT["enabled"] = not args.no_exact
    if args.no_color:
        USE_COLOR = False
    if os.name == "nt":
        os.system("")
    root = os.path.abspath(args.project)
    if not os.path.isdir(root):
        print(f"Not a folder: {root}")
        sys.exit(2)
    print(_c("1;36", f"projmap {VERSION}  |  {root}"))
    data = analyze(root, os.path.abspath(args.corrections) if args.corrections else None, max(20, args.max_nodes))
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
