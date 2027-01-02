# AGENTS.md

Guide for working on **reusable-workflows** — the central GitHub Actions
workflows repo for `progmise` Java libraries.

## Golden rule

Every consumer repo calls these workflows via `@v1` (`uses:` + `secrets:
inherit`). A change here affects **all libs at once** — breaking a job breaks
every consumer's CI. Consumer `.github/` dirs intentionally hold only thin
~15-line callers; keep it that way.

## Layout

- `.github/workflows/` — reusable workflows (`on: workflow_call` only):
  - libs: `ci.yml`, `integration.yml`, `release.yml`
  - apps (APIs, SPAs, CLIs — anything dockerized): `app-ci.yml` (adds Build image + CSA vs lib ci), `app-integration.yml`
    (+ Publish Image → Docker Hub + Deploy to the branch env — cert on
    development, pre on main — gated by the component's OAM infra in
    `vars.APP_MODEL_REPO`), `app-release.yml` (+ Publish Image +
    tag/Release — **never deploys**), `app-deploy.yml` (manual deploy of a
    tag to one env, validated against `DEPLOY_ENVIRONMENTS`)
  - configmaps (`*-cm` repos — env vars, no code): `cm-ci.yml` (config
    validation), `cm-release.yml` (tag + Release from the dispatch `version`
    input),
    `cm-deploy.yml` (upsert env vars into the target Vercel project via
    `vercel-env-sync.py`; takes `version`, `environment`, `ci_id`, `project`
    — `project` comes from the manifest infra's `properties.project`)
  - secrets (`*-secrets` repos — secret env vars, no code): `sec-ci.yml` /
    `sec-release.yml` / `sec-deploy.yml` — same shape as `cm-*`, but the
    repo only **declares** secret names under `secrets/<env>/`; deploy
    resolves each name to its value from the credential store
    (`SUPABASE_URL` var + `SUPABASE_SERVICE_ROLE_KEY` secret) and upserts
    with Vercel type `sensitive` — values never touch logs/summaries
  - orchestrator: `orch-ci.yml`/`orch-release.yml`/`orch-deploy.yml` — called
    only by each app's `<app>-app-model` repo (manifest validation → draft release →
    topo-sorted dispatch of each repo's `deploy.yml`, level by level);
    needs `ORCHESTRATOR_TOKEN` (PAT with `actions:write` on consumers).
    `orch-deploy` gates `pro` behind a `release_no` input (`RLSE…`) minted
    by the dashboard — manual pro dispatches fail in Setup
  - `ci-core.yml` / `app-ci-core.yml` hold the check jobs only (no
    Tracing/Summary) — `ci.yml`/`app-ci.yml` wrap them for PRs;
    `release.yml`/`app-release.yml`/`app-integration.yml` call the core
    directly so Tracing/Summary never appear twice in a run
  - tracing is an inline job in every workflow — a `uses:` nested call would
    show "tracing / tracing"; Tracing/Summary always run last, in that order
  - job display names are Title Case (`Setup`, `Build artifact`, `SAST`,
    `SCA`, `CSA`, `Publish Image`, `Deploy`, `Tracing`, `Summary`)
- `init/` — Gradle init scripts fetched by the workflows via `curl` at
  `@v1` (`ci` = JaCoCo, `security` = dependency locking, `publish` = plugin +
  signing + POM) — **Gradle only**; Maven libs carry equivalent config in
  `pom.xml` (JaCoCo + central-publishing + `release` profile for signing)
- `scripts/` — Python 3 stdlib only (no pip installs):
  `emit-telemetry.py` (OTLP spans/gauges → Grafana Cloud),
  `ci-summary.py` (run summary: tests, coverage, findings, API compat),
  `junit-summary.py` (failed-tests section, called by ci-summary),
  `validate-release.py` (release version validation: semver, SNAPSHOT,
  tag/published-exists, monotonic vs latest release; `--kind api` skips the
  Central checks for API repos, `--version X.Y.Z` overrides the
  manifest read for manifest-less repos),
  `cm-config.py` (`validate`/`env` for ConfigMap repos — flat `KEY: value`
  files under `config/<env>/`, env-var key rules, parity across envs, no
  secret-looking keys),
  `sec-config.py` (`validate`/`names`/`env` for Secrets repos —
  `secrets/<env>/secrets-<env>.yaml` declares the configured component
  (`application:`) plus names only; `env` resolves the names against the
  applicativo's `<APP>__<ENV>` map in the credential store and fails on
  any missing entry),
  `vercel-env-sync.py` (upserts stdin `KEY=value` pairs as env vars on a
  Vercel project — `POST /v10/projects/{project}/env?upsert=true`; optional
  3rd arg is the var type, `plain` default / `sensitive` for secrets),
  `api-compat.py` (japicmp API diff vs latest Central artifact; `--gate`
  mode fails on semver-violating bumps — used by release.yml),
  `topo-deploy.py` (`validate`/`plan`/`deploy`/`version`/`envs` for the app-model repos — strict
  stdlib parser for the OAM file: `version` + `environments` (with nested
  `infrastructures`) + `components` (optional `type`: `app` default,
  `configmap` or `secrets` — the latter two skip the Docker Hub check and
  get the bound infra's `properties.project` as a `project` input on
  dispatch); Kahn topo levels,
  mermaid, `gh workflow run` dispatch + conclusion polling). Each
  component's deploy targets are the ci_ids declared in its own repo's
  `.deploy/cd/{env}/cd.yml` (per-environment folders, read at the deploy
  tag); `components[].infra` is an optional override — deploy dispatches
  once per ci_id in the target env, passing `ci_id` to the consumer's
  `deploy.yml` (components without a binding in the target env are
  skipped).
  `jitpack-install.sh` (bash) is one exception: JitPack install step for
  Maven libs, invoked by each repo's `jitpack.yml` via curl. The other is
  `ensure-vercel-project.sh` — fetched by `app-deploy.yml` to lazily create
  the Vercel project + back-fill `VERCEL_PROJECT_ID` when the var is empty
  (repos generated by ensemble-api ship it empty). Also fetched by
  `app-deploy.yml`: `prune-vcr-images.py` (Python — keeps the project's
  Vercel Container Registry under the image cap, best-effort before deploy).
- `docs/` — `flows.md` (mermaid map of every pipeline — keep synced when
  jobs change), `orchestrator.md` (reference-system analysis + app-model
  orchestrator design — implemented: `orch-*` workflows + `topo-deploy.py`).

## Conventions

- **Zero hard dependencies on consumer files**: workflows fetch `init/` and
  `scripts/` from this repo at runtime (`raw.githubusercontent.com/.../@v1`).
  Only the build files come from the caller: `pom.xml`+`mvnw` (Maven libs) or
  `build.gradle.kts`/`gradlew`/`gradle.properties` (Gradle libs); API repos
  additionally ship a self-contained root `Dockerfile` (multi-stage source
  build — CI, compose and Vercel all use the same file).
- **Multi build tool**: every build step exists in two variants gated by
  `if: hashFiles('pom.xml')` — Maven when the pom exists, Gradle otherwise.
  Keep both branches in sync when touching a step.
- **Never read a secret into logs**; `GRAFANA_OTLP_AUTH` etc. only reach
  `Authorization` headers.
- `secrets: inherit` propagates consumer secrets; when a reusable workflow
  calls another reusable workflow, repeat `secrets: inherit` on the inner call.
- Reusable workflows pin the `@v1` tag when self-fetching scripts — when
  changing a fetched file, move `v1` to the new commit.
- **Empty matrix jobs fail the run**: a `matrix` that expands to `[]` marks
  the job failed (it doesn't even appear in the job list). Guard matrix jobs
  with a job-level `if:` on the setup output (see `app-integration` deploy).

## Verify before done

```bash
python -c "import yaml,glob; [yaml.safe_load(open(f).read()) for f in glob.glob('.github/workflows/*.yml')]"
python -m py_compile scripts/emit-telemetry.py
```

## Branches

Single `main`, no `development`. Small safe changes may go straight to `main`;
otherwise use a short-lived branch `<type>/<snake_description>` + PR —
`feature/`, `fix/`, `chore/`, `docs/`, `refactor/`.

## Release

Consumers pin `@v1`. To ship a change: commit → `git tag -f v1 && git push -f
origin v1` → the next run in any consumer picks it up. For a breaking change
(mandatory inputs, renamed secrets), bump a new tag and update callers instead
of moving `v1` silently — see the `workflow-release` skill.

**`v1` must stay a lightweight tag.** An annotated tag resolves to the tag
*object* SHA (not the commit), so `uses: …@v1` fails with `startup_failure`
and zero jobs. `git tag -f v1` (no `-a`) is lightweight — correct.
