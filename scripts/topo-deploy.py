#!/usr/bin/env python3
"""Deploy-manifest helper for the orchestrator workflows.

Stdlib only. Subcommands:

  validate <manifest>          PR checks: schema, semver, tags/images exist
  plan <manifest>              Print topo levels JSON + mermaid to step summary
  deploy <manifest> --env ENV  Dispatch api-deploy per component, level by level,
                               polling each run to conclusion (ORCHESTRATOR_TOKEN
                               in GH_TOKEN env).

Manifest shape (strict):

  version: 1.2.3
  environments:                    # optional — declared deploy targets
    - name: pro
      type: production
      infrastructures:             # infra targets under this env
        - id: loans-api-pro
          type: vercel             # vercel | artifact-store | kubernetes | ...
          properties:              # free-form provider fields (OAM style)
            project: loans-api
            credentialsId: VERCEL_TOKEN  # name of the secret in the consumer
            orgId: VERCEL_ORG_ID         # name of the variable in the consumer
  components:
    - name: loans-api
      repo: progmise/loans-api
      tag: "0.1.0"
      needs: [loans-api-cm]      # deploy-after deps (component names, acyclic)
      infra: [loans-api-pro]     # optional override — ci_ids binding the
                                 # component to infrastructures[].id; when
                                 # omitted they are read from the consumer
                                 # repo's `.deploy/cd/{env}/cd.yml` at the tag
      rollback_version: "0.0.9"  # OAM — previous deployable version
  trails:                        # OAM — ordered promotion trails
    - name: pre-pro-trails
      environments:
        - name: pre
          order: 1
        - name: pro
          order: 2

  ConfigMap and Secrets components carry no docker image: the tag is
  validated but the Docker Hub check is skipped — the kind comes from the
  component repo's own `.github/workflows/deploy.yml` at the tag (which
  `cm-deploy`/`sec-deploy`/`app-deploy` reusable it calls). On deploy they
  are dispatched the infra's `properties.project` as an extra `project`
  input — the Vercel project whose env vars they upsert.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
SECTIONS = ("components", "environments", "trails")
LIST_FIELDS = {"needs", "infra"}
# Nested object list inside a section item — environments carry
# `infrastructures:`, trails carry ordered `environments:`.
SUB_LISTS = {"environments": "infrastructures", "trails": "environments"}


def parse(path):
    """Strict stdlib parser for the manifest schema above.

    Indentation contract: top-level keys at column 0, section items at
    `  - `, item fields at `    `, and inside an environment item an
    `infrastructures:` list whose entries sit at `      - ` with fields
    at `        ` — plus a `properties:` map at `        ` whose keys
    live at `          `. OAM files additionally allow `kind:` and a
    `metadata:` map at column 0; `metadata.version` is the release version
    (top-level `version:` stays as the OAM schema marker / legacy fallback)
    and a component's `version:` is its deploy tag (`rollback_version` is a
    plain scalar field).
    """
    manifest = {s: [] for s in SECTIONS}
    section = None
    current = None      # open item of the current section
    sub = None          # open sub-list item (infrastructure / trail env)
    sub_key = None      # field name of the open sub-list
    in_sub = False      # inside a section's nested list
    in_props = False    # inside an infra item's properties: map

    def flush_sub():
        nonlocal sub, sub_key, in_sub, in_props
        if sub is not None:
            current[sub_key].append(sub)
            sub = None
        in_sub = in_props = False

    def flush_item():
        nonlocal current
        flush_sub()
        if current is not None:
            manifest[section].append(current)
            current = None

    for n, raw in enumerate(open(path, encoding="utf-8"), 1):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        key_val = re.match(r"^(\w[\w-]*):\s*(.*)$", line.strip())
        if not line.startswith(" "):
            flush_item()
            if line.startswith("version:"):
                manifest["version"] = line.split(":", 1)[1].strip().strip('"')
            elif key_val and key_val.group(1) in SECTIONS:
                section = key_val.group(1)
            elif key_val and key_val.group(1) == "metadata":
                section = "metadata"
            elif key_val and key_val.group(1) == "kind":
                manifest["kind"] = key_val.group(2).strip().strip('"')
            else:
                fail(f"line {n}: unexpected content: {raw.rstrip()}")
        elif line.startswith("      - ") and in_sub and current is not None:
            if sub is not None:
                current[sub_key].append(sub)
            sub = {}
            in_props = False
            m = re.match(r"^      - (\w[\w-]*):\s*(.*)$", line)
            if not m:
                fail(f"line {n}: bad {sub_key} entry: {raw.rstrip()}")
            sub[m.group(1)] = m.group(2).strip().strip('"')
        elif line.startswith("          ") and in_props and sub is not None \
                and key_val:
            sub["properties"][key_val.group(1)] = \
                key_val.group(2).strip().strip('"')
        elif line.startswith("        ") and sub is not None and key_val:
            k, v = key_val.group(1), key_val.group(2).strip()
            if k == "properties" and not v:
                sub["properties"] = {}
                in_props = True
            else:
                in_props = False
                sub[k] = v.strip('"')
        elif line.startswith("  ") and section == "metadata" and key_val:
            manifest.setdefault("metadata", {})[key_val.group(1)] = \
                key_val.group(2).strip().strip('"')
        elif line.startswith("  - ") and section and section != "metadata":
            flush_item()
            current = {}
            m = re.match(r"^  - (\w[\w-]*):\s*(.*)$", line)
            if not m:
                fail(f"line {n}: bad {section[:-1]} entry: {raw.rstrip()}")
            current[m.group(1)] = m.group(2).strip().strip('"')
        elif line.startswith("    ") and current is not None and key_val:
            k, v = key_val.group(1), key_val.group(2).strip()
            if not v and k == SUB_LISTS.get(section):
                current.setdefault(k, [])
                in_sub = True
                sub_key = k
            else:
                flush_sub()
                if k in LIST_FIELDS:
                    current[k] = [x.strip().strip('"') for x in
                                  v.strip("[]").split(",") if x.strip()]
                else:
                    current[k] = v.strip('"')
        else:
            fail(f"line {n}: unexpected content: {raw.rstrip()}")
    flush_item()
    meta = manifest.get("metadata") or {}
    if meta.get("version"):
        manifest["version"] = meta["version"]
    for c in manifest["components"]:
        c.setdefault("tag", c.get("version", ""))
    return manifest


def fail(msg, code=1):
    print(f"::error::{msg}")
    sys.exit(code)


def get(url, token=None):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r), 200
    except urllib.error.HTTPError as e:
        return None, e.code


def parse_targets(text):
    """Deploy-target files — `- ci_id: <id>` entries (one line per target;
    extra fields like `configuration_files` are ignored)."""
    return [m.group(1).strip().strip('"')
            for m in re.finditer(r"^\s*-\s*ci_id:\s*(\S+)\s*$", text, re.M)
            ] or [
            m.group(1).strip().strip('"')
            for m in re.finditer(r"^\s+-\s*([\w.-]+)\s*$", text, re.M)]


def fetch_raw(repo, path, token, ref=None):
    """Raw file text from repo@ref (default branch when ref None); None on 404."""
    url = (f"https://api.github.com/repos/{repo}/contents/{path}"
           + (f"?ref={ref}" if ref else ""))
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github.raw+json",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode()
    except urllib.error.HTTPError:
        return None


def local_targets(path):
    """`.deploy` (or `.deploy/cd`) dir → all ci_ids — each env subfolder holds
    its own cd.yml (or targets.yml)."""
    ids = []
    if os.path.isfile(path):
        return parse_targets(open(path, encoding="utf-8").read())
    for entry in sorted(os.listdir(path)) if os.path.isdir(path) else []:
        sub = os.path.join(path, entry)
        for name in ("cd.yml", "targets.yml"):
            f = os.path.join(sub, name)
            if os.path.isdir(sub) and os.path.isfile(f):
                ids += parse_targets(open(f, encoding="utf-8").read())
                break
    return ids


def fetch_targets(repo, token, ref=None):
    """Deploy-target ci_ids declared by repo@ref under `.deploy` — the
    `.deploy/cd/{env}/cd.yml` per-environment folder layout (legacy flat
    `.deploy/targets.yml` / `.deploy/{env}/targets.yml` also read).
    Returns [] when nothing is declared."""
    ids = []
    listing, code = get(
        f"https://api.github.com/repos/{repo}/contents/.deploy/cd"
        + (f"?ref={ref}" if ref else ""), token)
    if code == 200:
        for entry in listing if isinstance(listing, list) else []:
            if entry.get("type") == "dir":
                ids += parse_targets(fetch_raw(
                    repo, f"{entry['path']}/cd.yml", token, ref) or "")
    listing, code = get(
        f"https://api.github.com/repos/{repo}/contents/.deploy"
        + (f"?ref={ref}" if ref else ""), token)
    if code == 200:
        for entry in listing if isinstance(listing, list) else []:
            if entry.get("type") == "file" and entry.get("name") == "targets.yml":
                ids += parse_targets(fetch_raw(repo, entry["path"], token, ref) or "")
            elif entry.get("type") == "dir" and entry.get("name") != "cd":
                ids += parse_targets(fetch_raw(
                    repo, f"{entry['path']}/targets.yml", token, ref) or "")
    return ids


_KINDS = {}


def kind_of(c, token):
    """Component kind from which reusable workflow its `deploy.yml` caller
    invokes at the tag — `cm-deploy` → configmap, `sec-deploy` → secrets,
    anything else (incl. `app-deploy`) is an app. The caller file is
    authoritative: the dispatch itself targets `deploy.yml`, and the
    template kind maps 1:1 to the reusable it calls."""
    key = (c.get("repo", ""), c.get("tag", ""))
    if key not in _KINDS:
        text = (fetch_raw(key[0], ".github/workflows/deploy.yml", token, key[1])
                or fetch_raw(key[0], ".github/workflows/deploy.yml", token)
                or "")
        m = re.search(r"workflows/(cm|sec)-deploy\.yml", text)
        _KINDS[key] = {"cm": "configmap", "sec": "secrets"}.get(
            m.group(1) if m else "", "app")
    return _KINDS[key]


def resolve_targets(c, token):
    """Component → bound ci_ids: explicit `infra:` wins; otherwise the
    consumer repo's `.deploy/targets.yml` at its tag (falling back to the
    default branch for tags cut before the file existed)."""
    if c.get("infra"):
        return list(c["infra"])
    repo = c.get("repo", "")
    return (fetch_targets(repo, token, c.get("tag", ""))
            or fetch_targets(repo, token)
            or fetch_targets(repo, token, "development")
            or [])


def topo_levels(components):
    """Kahn's algorithm → list of levels (each a list of component dicts)."""
    by_name = {c["name"]: c for c in components}
    pending = {c["name"]: set(c.get("needs", [])) for c in components}
    for name, deps in pending.items():
        for d in deps:
            if d not in by_name:
                fail(f"{name}: unknown need '{d}'")
    levels = []
    done = set()
    while pending:
        level = sorted(n for n, deps in pending.items() if deps <= done)
        if not level:
            fail(f"dependency cycle among: {sorted(pending)}")
        levels.append([by_name[n] for n in level])
        done.update(level)
        for n in level:
            del pending[n]
    return levels


def mermaid(components):
    lines = ["graph BT"]
    names = {c["name"] for c in components}
    for c in components:
        deps = c.get("needs") or []
        if not deps:
            lines.append(f"    {c['name']}")
        for d in deps:
            if d in names:
                lines.append(f"    {d} --> {c['name']}")
    return "\n".join(lines)


def validate(manifest):
    errors = []
    if not SEMVER.match(manifest.get("version", "")):
        errors.append(f"version '{manifest.get('version')}' is not semver")
    names = [c["name"] for c in manifest["components"]]
    if len(names) != len(set(names)):
        errors.append("duplicate component names")
    env_names = [e.get("name", "") for e in manifest["environments"]]
    if len(env_names) != len(set(env_names)):
        errors.append("duplicate environment names")
    infra_ids = []
    for e in manifest["environments"]:
        for field in ("name", "type"):
            if not e.get(field):
                errors.append(f"environment {e.get('name', '?')}: "
                              f"missing '{field}'")
        for i in e.get("infrastructures", []):
            infra_ids.append(i.get("id", ""))
            for field in ("id", "type"):
                if not i.get(field):
                    errors.append(f"infrastructure in env "
                                  f"'{e.get('name', '?')}': missing '{field}'")
    if len(infra_ids) != len(set(infra_ids)):
        errors.append("duplicate infrastructure ids")
    token = os.environ.get("GH_TOKEN")
    for c in manifest["components"]:
        for field in ("name", "repo", "tag"):
            if not c.get(field):
                errors.append(f"{c.get('name','?')}: missing '{field}'")
        bound = resolve_targets(c, token)
        if not bound:
            errors.append(f"{c.get('name', '?')}: no deploy targets — declare "
                          "ci_ids in the repo's .deploy/cd/{env}/cd.yml")
        for ref in bound:
            if ref not in infra_ids:
                errors.append(f"{c.get('name', '?')}: unknown infrastructure "
                              f"'{ref}'")
        repo, tag = c.get("repo", ""), c.get("tag", "")
        _, code = get(f"https://api.github.com/repos/{repo}/git/ref/tags/{tag}",
                      token)
        if code != 200:
            errors.append(f"{repo}: tag '{tag}' not found (HTTP {code})")
        who = os.environ.get("DOCKER_USERNAME")
        if who and kind_of(c, token) == "app":  # configmap/secrets ship no image
            _, code = get(
                f"https://hub.docker.com/v2/repositories/{who}/{repo.split('/')[-1]}"
                f"/tags/{tag}")
            if code != 200:
                errors.append(f"docker.io/{who}/{repo.split('/')[-1]}:{tag} "
                              f"not found (HTTP {code})")
    return errors


def gh(*args, check=True):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        fail(f"gh {' '.join(args)} → {r.stderr.strip()}")
    return r


def latest_run(repo, since):
    """Newest workflow_dispatch run of deploy.yml created after `since`.

    Uses `gh run list` rather than `gh api` — same auth path as
    `gh workflow run` (a PAT that can dispatch can also list).
    """
    r = gh("run", "list", "-R", repo, "--workflow", "deploy.yml",
           "--event", "workflow_dispatch", "--limit", "5",
           "--json", "databaseId,status,conclusion,createdAt,url")
    for run in json.loads(r.stdout):
        if run["createdAt"] >= since:
            run["html_url"] = run["url"]
            return run
    return None


def progress(line):
    """One live line in the step summary — appended as each component is
    dispatched/concluded, so the run page shows the deploy advancing level
    by level."""
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    print(line)


def deploy(manifest, env):
    envs = manifest["environments"]
    if envs and env not in {e.get("name") for e in envs}:
        fail(f"environment '{env}' not declared in manifest environments")
    infra_by_id = {i.get("id"): (e.get("name"), i)
                   for e in envs for i in e.get("infrastructures", [])}
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    token = os.environ.get("GH_TOKEN")
    results = {}
    levels = topo_levels(manifest["components"])
    progress(f"### Deploy {manifest['version']} → `{env}`\n")
    for i, level in enumerate(levels, 1):
        progress(f"**level {i}** — " + ", ".join(f"`{c['name']}`" for c in level))
        for c in level:
            bound = resolve_targets(c, token)
            targets = [x for x in bound
                       if infra_by_id.get(x, (None,))[0] == env]
            if not targets:
                progress(f"- ⏭️ `{c['name']}:{c['tag']}` — no binding for '{env}'")
                results[c["name"]] = "skipped (no binding)"
                continue
            for ci_id in targets:
                args = ["workflow", "run", "deploy.yml", "-R", c["repo"],
                        "-f", f"version={c['tag']}", "-f", f"environment={env}",
                        "-f", f"ci_id={ci_id}"]
                if kind_of(c, token) in ("configmap", "secrets"):
                    # CM/secrets repos take `project` — the infra's Vercel project.
                    props = infra_by_id[ci_id][1].get("properties", {})
                    args += ["-f", f"project={props.get('project', '')}"]
                gh(*args)
                progress(f"- 🔄 `{c['name']}:{c['tag']}` dispatched → {ci_id}")
        for c in level:  # poll every dispatched component to conclusion
            if results.get(c["name"]) == "skipped (no binding)":
                continue
            run = None
            for _ in range(120):  # up to ~20 min per component
                run = latest_run(c["repo"], ts)
                if run and run["status"] == "completed":
                    break
                time.sleep(10)
            ok = run and run["conclusion"] == "success"
            results[c["name"]] = run["html_url"] if run else "not found"
            icon = "✅" if ok else "❌"
            progress(f"  {icon} `{c['name']}` "
                     f"{run and run['conclusion'] or 'timeout'}"
                     + (f" — {run['html_url']}" if run else ""))
            if not ok:
                return results, False, "deploy run failed"
    return results, True, ""


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    manifest = parse(sys.argv[2] if len(sys.argv) > 2 else "manifest.yml")
    if cmd == "validate":
        errs = validate(manifest)
        for e in errs:
            print(f"::error::{e}")
        sys.exit(bool(errs))
    if cmd == "plan":
        levels = topo_levels(manifest["components"])
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            open(summary, "a").write(
                f"### Deploy plan — {manifest['version']}\n\n"
                f"```mermaid\n{mermaid(manifest['components'])}\n```\n\n"
                + "\n".join(f"- **level {i}**: "
                            + ", ".join(f"`{c['name']}:{c['tag']}`"
                                        for c in lv)
                            for i, lv in enumerate(levels, 1))
                + "\n")
        print(json.dumps({"levels": [[c["name"] for c in lv]
                                     for lv in levels]}))
    elif cmd == "deploy":
        env = next((a.split("=", 1)[1] for a in sys.argv if
                    a.startswith("--env=")), "pro")
        results, ok, reason = deploy(manifest, env)
        if reason:
            print(f"::error::{reason}")
        sys.exit(0 if ok else 1)
    elif cmd == "version":
        print(manifest["version"])
    elif cmd == "envs":
        # envs <file> <component> [--targets <path>] — JSON list of env names
        # where the component's ci_ids map to infrastructures; --targets reads
        # the local .deploy/targets.yml (consumer repo checkout), else the
        # binding resolves from `infra:` or the repo file at the tag.
        comp = sys.argv[3] if len(sys.argv) > 3 else ""
        tgt = next((a.split("=", 1)[1] for a in sys.argv
                    if a.startswith("--targets=")), None)
        c = next((x for x in manifest["components"]
                  if x["name"] == comp), None)
        if tgt and os.path.exists(tgt):
            bound = local_targets(tgt)
        else:
            bound = resolve_targets(c or {},
                                    os.environ.get("GH_TOKEN"))
        infra = set(bound)
        print(json.dumps([
            e.get("name") for e in manifest["environments"]
            if any(i.get("id") in infra
                   for i in e.get("infrastructures", []))]))
    else:
        fail(__doc__)


main()
