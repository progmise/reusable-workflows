# Pipeline flows

Visual map of every reusable workflow — job names match what GitHub renders
in the Actions UI. Consumers only hold thin callers; all logic lives here.

## Who calls what (GitFlow)

```mermaid
flowchart LR
    subgraph API["App repos (ensemble-api, ensemble-web, loans-api — APIs/SPAs/CLIs)"]
        A_PR["PR → development/main<br/><code>ci.yml</code> caller"]
        A_PUSH["merge → development/main<br/><code>integration.yml</code> caller"]
        A_REL["dispatch<br/><code>release.yml</code> caller"]
        A_DEP["dispatch<br/><code>deploy.yml</code> caller"]
    end
    subgraph LIB["Lib repos (api-commons, generated libs)"]
        L_PR["PR → development/main<br/><code>ci.yml</code> caller"]
        L_PUSH["merge → development/main<br/><code>integration.yml</code> caller"]
        L_REL["dispatch<br/><code>release.yml</code> caller"]
    end
    subgraph CM["ConfigMap repos (*-cm — env vars, no code)"]
        C_PR["PR → main<br/><code>ci.yml</code> caller"]
        C_REL["dispatch<br/><code>release.yml</code> caller"]
        C_DEP["dispatch<br/><code>deploy.yml</code> caller"]
    end
    subgraph SEC["Secrets repos (*-secrets — secret env vars, no code)"]
        S_PR["PR → main<br/><code>ci.yml</code> caller"]
        S_REL["dispatch<br/><code>release.yml</code> caller"]
        S_DEP["dispatch<br/><code>deploy.yml</code> caller"]
    end
    subgraph RW["reusable-workflows @v1"]
        RW_ACI[app-ci.yml]
        RW_AIN[app-integration.yml]
        RW_ARE[app-release.yml]
        RW_ADE[app-deploy.yml]
        RW_CI[ci.yml]
        RW_IN[integration.yml]
        RW_RE[release.yml]
        RW_CCI[cm-ci.yml]
        RW_CRE[cm-release.yml]
        RW_CDE[cm-deploy.yml]
        RW_SCI[sec-ci.yml]
        RW_SRE[sec-release.yml]
        RW_SDE[sec-deploy.yml]
    end
    A_PR --> RW_ACI
    A_PUSH --> RW_AIN
    A_REL --> RW_ARE
    A_DEP --> RW_ADE
    L_PR --> RW_CI
    L_PUSH --> RW_IN
    L_REL --> RW_RE
    C_PR --> RW_CCI
    C_REL --> RW_CRE
    C_DEP --> RW_CDE
    S_PR --> RW_SCI
    S_REL --> RW_SRE
    S_DEP --> RW_SDE
    subgraph MAN["<app>-app-model repos"]
        M_PR["PR → main<br/><code>ci.yml</code> caller"]
        M_PUSH["merge → main<br/><code>release.yml</code> caller"]
        M_DEP["dispatch<br/><code>deploy.yml</code> caller"]
    end
    RW_OCI[orch-ci.yml]
    RW_ORE[orch-release.yml]
    RW_ODE[orch-deploy.yml]
    M_PR --> RW_OCI
    M_PUSH --> RW_ORE
    M_DEP --> RW_ODE
    RW_ODE -. "dispatches deploy.yml<br/>per component repo + ci_id" .-> A_DEP
    RW_ODE -. "type: configmap →<br/>+ project input" .-> C_DEP
    RW_ODE -. "type: secrets →<br/>+ project input" .-> S_DEP
    DASH["ensemble-web UI"]
    DASH -. "API dispatch: version+env+release_no<br/>(pro requires RLSE…)" .-> M_DEP
```

---

## App pipelines (APIs, SPAs, CLIs)

### `app-ci.yml` — PR checks

```mermaid
flowchart TD
    S[Setup] --> B[Build artifact]
    B --> BI[Build image]
    BI --> SAST[SAST]
    BI --> SCA[SCA]
    BI --> CSA[CSA]
    SAST --> T[Tracing]
    SCA --> T
    CSA --> T
    T --> SUM[Summary]
```

| Job | Does |
|---|---|
| Setup | Prints environment (JDK, Maven/Gradle, event, ref) |
| Build artifact | `./mvnw verify` → uploads `app-jar` + `test-reports` |
| Build image | `docker build` (self-contained Dockerfile) → uploads `image-tarball` |
| SAST | Semgrep over source → `semgrep-report` |
| SCA | Trivy **jar** scan (deps in `BOOT-INF/lib`) + secret scan over source |
| CSA | Trivy scan of the image tarball |
| Tracing | OTLP spans → Grafana Cloud (skipped if not configured) |
| Summary | Job matrix + findings recap in the run summary |

The check jobs live in `app-ci-core.yml` (no reports). `app-ci` wraps the
core + Tracing/Summary for PRs; integration/release call the core directly
and emit their own — so the report pair never duplicates in a run.

### `app-integration.yml` — merge to `development`/`main`

```mermaid
flowchart TD
    subgraph CI["CI (app-ci-core)"]
        C1[Setup → Build artifact → Build image → SAST ‖ SCA ‖ CSA]
    end
    CI --> P[Publish Image]
    P --> DE[Deploy environments]
    DE --> D["Deploy (cert) / (pre) — matrix"]
    DE --> T[Tracing]
    D --> T
    CI --> T
    P --> T
    T --> SUM[Summary]
```

- **Publish Image** pushes to `docker.io/<DOCKER_USERNAME>/<repo>`:
  `:edge` + `:<sha>` on `development`, `:latest` + `:<sha>` on `main`.
- **Deploy environments** reads `vars.DEPLOY_ENVIRONMENTS` and emits the
  non-`pro` entries. **Deploy** is a matrix job over them — with the default
  `["pro"]` the matrix is empty and the job is skipped (prod never deploys
  on merge).
- Skipped when `VERCEL_ORG_ID` is not set. `VERCEL_PROJECT_ID` may be empty —
  `scripts/ensure-vercel-project.sh` creates the Vercel project lazily on
  first deploy (named after the repo, no framework preset) and back-fills the
  repo variable when a token with variables write is present.

### `app-release.yml` — manual dispatch

```mermaid
flowchart TD
    S[Setup] --> V[Validate]
    V --> CI["CI (app-ci-core)"]
    V --> P[Publish Image]
    CI --> P
    P --> R[Release]
    V --> R
    R --> T[Tracing]
    S --> T
    V --> T
    CI --> T
    P --> T
    T --> SUM[Summary]
```

- **Validate**: semver, no SNAPSHOT, tag/release doesn't exist yet, version >
  latest release (`validate-release.py --kind api` — no Maven Central check).
- **Publish Image** pushes `:<version>` + `:latest`.
- **Release** creates the git tag + GitHub Release.
- **Never deploys** — production goes through `app-deploy.yml` (or the
  orchestrator) so it stays an explicit, auditable action.

### `app-deploy.yml` — manual dispatch (deploy a released version)

```mermaid
flowchart TD
    S[Setup] --> V[Validate]
    V --> D["Deploy {environment}"]
    D --> T[Tracing]
    T --> SUM[Summary]
```

- Inputs: `version` (must match an existing tag + published image) and
  `environment` (`pro`/`cert`/`pre`, must be listed in
  `vars.DEPLOY_ENVIRONMENTS`).
- Deploys the already-published image to Vercel — `--prod` for `pro`,
  preview for the rest.

---

## ConfigMap pipelines (`*-cm` repos — env vars, no code)

ConfigMap components hold flat `KEY: value` files under
`config/<env>/application-<env>.y*ml` — environment-specific key/value
sets. Deploying a version upserts each key as an environment
variable on the *target app's* Vercel project.

### `cm-ci.yml` — PR checks

```mermaid
flowchart TD
    S[Setup] --> V["Validate (cm-config.py)"]
    V --> T[Tracing]
    T --> SUM[Summary]
```

Validation is the whole pipeline: every env file parses as flat
`KEY: value`, keys are env-var style, no secret-looking keys
(`*_PASSWORD`/`*_SECRET`/`*_TOKEN`/`PRIVATE_KEY`), and the same key set
exists in every environment file.

### `cm-release.yml` — manual dispatch

```mermaid
flowchart TD
    S[Setup] --> V["Validate (version input + config)"]
    V --> R[Release]
    R --> T[Tracing]
    T --> SUM[Summary]
```

Version comes from the dispatch input (`validate-release.py --kind cm
--version` — semver, tag/release doesn't exist, monotonic). Creates the
tag + GitHub Release.
Never deploys.

### `cm-deploy.yml` — manual dispatch or orchestrator

```mermaid
flowchart TD
    S[Setup] --> V["Validate (tag + env file)"]
    V --> D["Deploy {environment}"]
    D --> T[Tracing]
    T --> SUM[Summary]
```

- Inputs: `version` (tag must exist), `environment` (a `config/<env>/` dir
  must exist), `ci_id`, `project` — the Vercel project name from the
  manifest infra's `properties.project`; the orchestrator passes it,
  manual dispatches must supply it.
- `cm-config.py env <environment>` dumps `KEY=value`, piped to
  `vercel-env-sync.py` → `POST /v10/projects/{project}/env?upsert=true`
  per key. `pro` → Vercel target `production`; anything else → `preview`.
- Upsert-only: keys removed from the file are NOT deleted from Vercel.
- Deploy job is skipped when `VERCEL_ORG_ID` is unset.

---

## Secrets pipelines (`*-secrets` repos — secret env vars, no code)

Secrets repos declare secret **names only**:
`secrets/<env>/secrets-<env>.y*ml` carries `application:` (the component
being configured) plus the name list — values live in the platform
credential store under the applicativo's `<APP>__<ENV>` key as a
`{NAME: value}` map, loaded through the dashboard's Seguridad view. Deploying a version resolves each declared
name to its stored value and upserts it as a `sensitive` env var on the
*target app's* Vercel project. Values never appear in logs or summaries.

### `sec-ci.yml` — PR checks

```mermaid
flowchart TD
    S[Setup] --> V["Validate (sec-config.py)"]
    V --> T[Tracing]
    T --> SUM[Summary]
```

Same gate shape as `cm-ci`: every env file parses as a `secrets:` list of
`- name: NAME`, names are env-var style, any `value:`/`key:` entry is
rejected, and the same names exist in every environment file.

### `sec-release.yml` — manual dispatch

Same as `cm-release`: dispatch `version` validation (`validate-release.py
--kind cm --version`) + declaration validation → tag + GitHub Release. Never deploys.

### `sec-deploy.yml` — manual dispatch or orchestrator

```mermaid
flowchart TD
    S[Setup] --> V["Validate (tag + env file)"]
    V --> D["Deploy {environment}"]
    D --> T[Tracing]
    T --> SUM[Summary]
```

- Same inputs as `cm-deploy` (`version`, `environment`, `ci_id`, `project`).
- `sec-config.py env <environment>` resolves each declared name to
  `NAME=value` from the credential store (`SUPABASE_URL` var +
  `SUPABASE_SERVICE_ROLE_KEY` secret required), piped straight into
  `vercel-env-sync.py <project> <target> sensitive`. A missing store entry
  fails the deploy — load it in Seguridad first.
- Upsert-only, same target mapping (`pro` → `production`, else `preview`).

---

## Orchestrator pipelines (`<app>-app-model` repos)

### `orch-ci.yml` — PR on the manifest

```mermaid
flowchart LR
    V["Validate manifest<br/>schema · semver · tags exist<br/>images exist on Docker Hub"] --> P["Deploy plan<br/>(mermaid in summary)"]
```

### `orch-release.yml` — merge to main

```mermaid
flowchart LR
    V[Validate + plan] --> R["draft Release v&lt;version&gt;"]
```

Publishing the draft is the approval gate — `orch-deploy` refuses drafts.

### `orch-deploy.yml` — manual dispatch `{version, environment, release_no}`

```mermaid
flowchart TD
    S[Setup] --> D["Deployment Orchestration"]
    D --> T[Tracing]
    T --> SUM[Summary]
    subgraph D2[" "]
        direction LR
        L1["level 1:<br/>dispatch component deploys"] --> L2["level 2:<br/>wait, then dispatch"]
    end
```

`topo-deploy.py deploy` checks out `manifest.yml` at the release tag,
Kahn-sorts components into levels, runs `gh workflow run deploy.yml` on each
component repo (`ORCHESTRATOR_TOKEN`, needs `actions:write`) and polls each
run to conclusion before starting the next level. Components with
`type: configmap` or `type: secrets` additionally receive
`project=<properties.project of the bound infra>` and are validated
without the Docker Hub image check.

## Lib pipelines

### `ci.yml` — PR checks

```mermaid
flowchart TD
    S[Setup] --> B[Build]
    B --> SCA[SCA]
    B --> AC[API Compat]
    B --> SAST[SAST]
    SCA --> T[Tracing]
    AC --> T
    SAST --> T
    T --> SUM[Summary]
```

Build (`verify` + coverage) → SCA (Trivy fs) ‖ API Compat (japicmp vs latest
Central artifact) ‖ SAST (Semgrep) → Tracing → Summary.

### `integration.yml` — merge to `development`

```mermaid
flowchart TD
    CI["CI (ci.yml)"] --> SN[Snapshot]
```

**Snapshot** publishes a `-SNAPSHOT` to Maven Central on every merge.

### `release.yml` — manual dispatch (from `main`)

```mermaid
flowchart TD
    S[Setup] --> V[Validate]
    V --> CI["CI (ci-core)"]
    V --> CP[Compat]
    CI --> CP
    V --> P[Publish]
    CP --> P
    P --> R[Release]
    R --> T[Tracing]
    S --> T
    V --> T
    CI --> T
    CP --> T
    P --> T
    T --> SUM[Summary]
```

Validate (semver/tag exists/published check) → CI + Compat gate (japicmp
`--gate` fails on semver violations) → Publish to Maven Central (GPG-signed)
→ tag + GitHub Release → Tracing → Summary.

---

## Cross-cutting notes

- **Artifacts**: `app-jar`, `image-tarball`, `test-reports`, `semgrep-report`,
  `trivy-report`, `compat-report` — all uploaded per job, retained by GitHub
  defaults.
- **Tracing/Summary always run** (`if: always()`) so failures still emit
  spans and recap. Nested calls use `ci-core`/`app-ci-core` (no reports) so
  the pair never appears twice.
- **Empty matrix = failure** on GitHub — that's why `app-integration`
  guards `deploy` with `envs != '[]'` and `app-deploy` takes a single env.
- Secrets never reach logs; `GRAFANA_OTLP_AUTH` only goes into the OTLP
  `Authorization` header.
