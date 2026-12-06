# projmap

Map a project before you work on it. `projmap.py` reads a **Spring Boot**, **React**, **Go** or
**Terraform** project and writes one HTML page that explains it: what it is, how to run it, every
entry point, how each request flows through the code, how the CI/CD pipeline works, and how the
environments (review, test, prod) differ.

It uses no AI and no network. It reads source and config files with fixed patterns, so the same
project always gives the same result.

## Requirements

- Python 3.8 or later (standard library only, nothing to install)
- Any modern browser to open the report (it works offline)
- For **exact mode** (recommended), the tools you already use to build the project: Go for Go
  projects, a JDK for Spring Boot, Node.js plus the project's `node_modules` (or VS Code) for React.
  Without them projmap still works, by reading text patterns, and says so in the report.

## Usage

```bash
python projmap.py                      # scan the current folder
python projmap.py path/to/project      # scan another folder
python projmap.py . -o map.html        # choose the output file
python projmap.py . --json map.json    # also write the raw data as JSON
python projmap.py . --open             # open the report when done
python projmap.py . --no-exact         # don't use go/javac/typescript; read text patterns only
```

The terminal shows each step as it runs. The report is written as `projmap-<project>.html`
unless you pass `-o`.

A folder that holds several projects (for example a backend, a frontend and an `infra/` folder)
is scanned in one run, and all of them appear in the same report.

## Before you change code: find what it affects

The search box at the top right of the report (press `/`) finds any file, class or function.

- **A function or class** opens its panel: where it is coded, what it calls, what calls it, and
  **every endpoint, route, listener or job whose flow reaches it**. Those are the flows to check
  before you change it.
- **A file** lists everything in it and every flow that passes through any part of it.
- Opening a flow from there highlights what you searched for **in yellow**.

Only calls the compiler confirmed count, the same rule as the diagrams. When nothing reaches it,
the panel says so: the code may be unused, or called in a way the compiler cannot see (reflection,
generated code).

## Corrections from a review (AI or a person)

projmap draws only what the compilers confirmed. If a review finds something real that projmap missed,
don't edit the HTML: put it in a corrections file and run projmap again with it.

    python projmap.py <repo> --corrections corrections.json

`AUDIT_PROMPT.md` is a ready-made prompt that makes Copilot (or any assistant) check the report against
the code and write that file. Each correction must give its evidence as `file:line`; projmap checks
that the file exists and that the line mentions what is added (for a call, the line must be in the
caller's file). What passes is drawn in **purple dashed lines** and counted separately in each flow's
banner ("added by review"), so it is never confused with what the compiler confirmed. What fails is
not drawn; the Overview tab lists it with the reason. Because the corrections live in their own file,
they are kept every time you regenerate the report.

Very large flows stop at 90 boxes and say so; `--max-nodes 300` shows more.

## Exact mode: the compiler reads the code

When the ecosystem's own tools are installed, projmap asks them to read the code instead of
matching text patterns. They read it the same way the build does, so the calls and routes in the
report are the ones in the code, not guesses:

| Ecosystem | Tool used | What becomes exact |
|---|---|---|
| Go | the Go type checker (`go/types`, part of Go) | which function every call reaches. Calls through an interface point only to implementations the code actually puts into that interface somewhere (the Rapid Type Analysis idea from Go's own call-graph tools), so unused implementations drop out; goroutines, `errgroup`, `defer`, conditions and loops |
| Spring Boot | the Java compiler (`javac`, part of every JDK) | which method every call reaches (interfaces resolved to their implementations, repositories, Feign clients); endpoint paths built from constants (`@GetMapping(Paths.ITEMS)`); `CompletableFuture`, executors, `@Async`, conditions and loops |
| Spring Boot beans | Spring's own build-time processor (`SpringApplicationAotProcessor`, the step Spring Boot uses for native images), run once per profile found in `application-<profile>.yml/properties`. Spring Boot 3 or later | which beans Spring really creates in each profile, after every `@Conditional` and `@Profile`. No bean is created and nothing is started, so it needs no database, no credentials and no network. Interface calls drop implementations Spring never creates; the Environments tab lists the beans that change per profile and the ones never created |
| React | the TypeScript parser, found in the project's `node_modules`, a global npm install, VS Code or a JetBrains IDE (it reads `.js` and `.jsx` too). If none has it: `npm install -g typescript` once | every `<Route>` and route object with the page it renders, however it is written (`element`, `component`, `render`, children, wrappers, `lazy`/`Loadable`); imports through aliases; calls with `Promise.all`, effects and event handlers |
| Terraform | HashiCorp's HCL parser (`github.com/hashicorp/hcl/v2`, the parser inside Terraform), plus Terraform itself: `terraform init -backend=false` and `terraform validate` in a temporary copy of the repo. Without them, projmap's own reader with a self-check | every block and reference as Terraform reads it (where projmap's reader disagrees, HashiCorp's parser wins); whether the configuration is valid; and the code of external modules, downloaded by that init. `-backend=false` means no state and no cloud account: no AWS credentials are needed |

**What it runs, and what it needs.** None of it needs credentials or starts your application:

- **Terraform:** your repo is copied to a temporary folder and `terraform init -backend=false` runs
  there, so your folder is never changed. It downloads providers and modules from the registry or the
  mirror in your Terraform CLI configuration (`.terraformrc`), and private module sources with your
  usual git access. Providers are kept in a cache folder, so later runs are quick. A stack that already
  has a working `terraform init` is validated in place.
- **HashiCorp's HCL parser** is compiled once with your Go and kept in a cache folder
  (`~/.cache/projmap`, or `%LOCALAPPDATA%\projmap` on Windows). Compiling downloads the `hcl` library
  through your Go proxy (`GOPROXY`). With no network, build it elsewhere and point `PROJMAP_TFHCL` to it.
- **Spring beans:** Gradle (`--offline`) or Maven (`-o`) compiles the project and gives the runtime
  classpath; this writes the usual `build/` or `target/` folder, like an IDE build. Then Spring's
  build-time processor runs once per profile. Calls to a config server, Vault, Consul, Eureka or AWS
  Secrets Manager/Parameter Store are switched off for this step. If a profile still needs something
  from outside (for example a non-optional `spring.config.import`), the report shows Spring's error
  for that profile.

Everything else only reads:

- Go uses only modules already on the machine (`GOPROXY=off`, `GOTOOLCHAIN=local`).
- Gradle and Maven run `--offline`/`-o`, only to list the classpath. Gradle may leave its usual
  `.gradle/` cache folder in the project, the same one your IDE creates.
- `terraform validate` never reads state or contacts the cloud. `plan`, `apply` and `graph` are
  never run.

**The report shows how far to trust each part:**

- **Overview, "How this was analyzed":** one line per project:
  - "✓ Exact": the ecosystem's own compiler or parser read the code (Go, Spring Boot, React).
  - "◆ Checked (projmap reader, not Terraform)": HashiCorp's parser and Terraform could not be used
    here. The line says why (for example, Terraform not installed or the registry not reachable).
  - For Terraform, "✓ Exact (HashiCorp parser + terraform validate)" when both ran, or a line
    that says which one ran.
  - "✓ Exact (from Spring itself)": which beans exist per profile came from Spring.
  - "⚠ Patterns only", with the reason (for example, Go not installed).
- **Diagrams show only confirmed calls.** Every line between two pieces of code is one the
  compiler or parser confirmed. A call it could not confirm (for example in Kotlin code, code
  generated at build time, or a file that does not compile) is not drawn. The flow's banner lists
  each one and why, and "Show N unconfirmed calls" draws them as dotted orange lines if you want
  to see them. Boxes for databases, HTTP calls and queues come from the code's own declarations
  (annotations, URLs, topic names).

Run with `--no-exact` to read text patterns only.

**Still not knowable without running the app:**

- the real value of a URL that comes from configuration (the Environments tab shows the
  configured value per environment)
- which implementation Spring injects when several are created in the same profile and none is
  `@Primary`/`@Qualifier` (every candidate is shown as "1 of N")
- anything that only exists at run time: real Terraform state, effective IAM permissions, values
  injected by the pipeline. Print those in your pipeline logs
- code generated at build time
- reflection


### Terraform details

- **Step Functions are shown as run-time flows.** When a state machine definition is loaded with
  `templatefile(...)` or `file(...)` (Amazon States Language JSON), projmap draws it as its own
  entry point: states in order, choices (if/else), parallel branches, maps (for each item), retries
  and error paths. Each task links to the Lambda, table or queue it uses; when an ARN is built from
  lookups such as `data.aws_region.current` plus a module or resource, the link goes to the module
  or resource, not the lookup. This is the order things
  happen when it runs, separate from Terraform's build order.
- **Optional blocks are marked, not drawn as always created.** `count`/`for_each` blocks get a
  dotted border and say why, for example "only if var.create_alias". Inside a downloaded module,
  simple switches are checked against every call, for example "created by 0 of 8 calls in this repo",
  which also greys the box out.
- **Variable files:** `.tfvars` files in sub-folders are found too, and every input says whether
  Terraform loads its value automatically (`terraform.tfvars`, `*.auto.tfvars`) or only with
  `-var-file`, with the order in which values win.
- **Environments split by region:** variable files named after a cloud region (`us-east-1.tfvars`,
  or a `us-west-2/` folder) become their own column, "dev / us-east-1", instead of overwriting each
  other. The environment's shared file (`dev_env.tfvars`, `dev.tfvars`) is listed separately and
  layered under each region, and the plan/apply commands pass both files. Names like `dev_env`,
  `development` or `env-dev` all count as dev.
- **Self-check:** the Overview line says whether every `resource`, `data` and `module` block in the
  repo was read, for example "all 45 blocks accounted for", or lists the ones that were not.
- **What it is not:** the report describes the configuration. What is really deployed and the
  effective IAM permissions need `terraform plan` or the state, which projmap never reads.
- **Secrets:** values assigned to secret-looking names (password, token, api_key, secret...) are
  hidden in every code preview, in all ecosystems.

## What the report shows

| Tab | What you get |
| --- | --- |
| Overview | What each project is (description, README summary), its stack and versions, ports, context path, a **How to run it** table (every command explained, see below) and a clickable architecture diagram |
| Entry points | Where work enters the app: REST endpoints (Spring, Go), UI routes (React), Kafka/Rabbit listeners and scheduled jobs (Spring), Terraform root stacks, modules and API Gateway routes. Searchable and exportable as Markdown |
| Flows | One diagram per entry point, for example `POST /api/v1/orders -> OrderController.create() -> OrderServiceImpl.create() -> OrderRepository.save() -> orders (table)` |
| Environments | Each environment side by side: URLs, hosts, context paths, ports, topics, sizing, deploy URLs, environments found in the pipeline, build/run settings per environment, and the environment variables the project needs. Secrets are hidden |
| Pipeline | The `.gitlab-ci.yml` stages in order with their jobs, like GitLab's pipeline view. Jobs that come from includes or CI/CD components are shown as dashed boxes. Click a job for its file and line, script, rules, needs and variables. Also the Dockerfile: base images, ports, start command |
| Dependencies | Declared libraries, providers and modules with versions |
| Copilot prompt | A ready-made prompt with the extracted facts, for a plain-English summary of what the app does |

### Drill-down

1. In **Overview**, click a box (a controller, page or Terraform stack) to open its flow.
2. In a flow, click a box to see where it is coded: file and line with a copy button, a code
   preview, what calls it, what it calls, and every entry point that reaches it.
3. In Terraform flows, click a module's code box (for example `modules/app`) to open what that
   module creates. Breadcrumbs take you back.

### Reading big flows

- **Diagram or Tree:** every flow can be shown as a diagram or as an indented tree (each line one
  step, with its file and line). The tree is often easier for deep flows.
- **Helper functions are hidden by default:** functions that lead to nothing important (no other
  service, database, API or queue) are folded away and listed under the flow. That covers small
  functions next to their caller (`roundFloat()`, `toDto()`), shared utility code (packages,
  modules or classes named util, helpers, common, logging…) and functions called from many places.
  "Show helper functions" brings them back.
  In the side panel, the Calls list still shows every call and tags the hidden ones
  "helper, hidden".
- **Shared boxes are repeated:** when the same box (an HTTP call, a utility, a shared component)
  is called from different depths, a dashed copy is drawn next to each caller instead of long
  lines across the whole diagram. The solid box, with everything it calls, appears once.
- **Focus:** clicking a box highlights only its path (what leads to it and what it reaches) and
  fades the rest. Click empty space to clear.
- **Full screen:** the "Full screen" button above every diagram opens it over the whole window
  (Esc closes it) and spreads the diagram out to fill the screen. Drag empty space to move around; + / − / fit zoom.
- **Request builders:** when a helper like `BuildRequest(method, url)` sends the HTTP call, the
  method and URL come from each caller, so every client function shows its own call
  (`HTTP GET {BaseURL}/accounts`) instead of one shared box.

The **Flow size** column on Entry points counts the boxes in each flow, for example
"23 + 8 helpers".

### Call order and parallel calls

Every flow shows **the order of the calls**, worked out from the code (not from a live run):

- **Numbers on the arrows** (Diagram and Tree): `1`, `2`, `3`… is the order in which a function
  makes its calls. Boxes called from the same function are listed top to bottom in that order.
  Gaps in the numbers are hidden helper functions.
- **`‖` and purple arrows: run at the same time.** Detected for goroutines (`go func`, `go f()`
  waited for with `wg.Wait()`), `errgroup.Go`, `Promise.all` / `allSettled` / `race`,
  `CompletableFuture.supplyAsync` / `runAsync`, executors and `Mono.zip` / `Flux.merge`.
  Calls that run together share one number.
- **`?` and dashed arrows: only if.** The call sits inside `if` / `else` / `switch` / `catch`, so
  it doesn't always happen.
- **`↻`: in a loop** (`for`, `while`, `forEach`, `map`), so it can run many times.
- **Sequence view:** the third button next to Diagram and Tree. It lists the calls top to bottom,
  numbered, with "called at line N", draws calls that run at the same time side by side in a
  purple box, and lets you open each call to see the steps inside it.

Terraform has no call order: plan/apply creates everything at the same time except where one
block uses another, which the Diagram already shows.

Each flow can be copied as a Mermaid diagram, which GitLab and GitHub render in Markdown.

### How to run it

Every command a developer can run, explained in plain words, with the real command behind it and
the file and line where it is defined:

- React: each `package.json` script (`pre`/`post` scripts, `prepare` and git hooks are marked as
  running automatically)
- Spring Boot: Gradle or Maven commands, one `bootRun` per Spring profile, custom Gradle tasks,
  Maven profiles
- Go: `go run` for every `main` package, tests and build
- Terraform: `init`, `plan` and `apply` for each root stack, with the right `-chdir`,
  `-var-file` and `-backend-config`
- Any project: Makefile targets and shell scripts (described by their first comment line)

## What it understands

| Stack | Entry points | Flow tracing |
| --- | --- | --- |
| Spring Boot (Java, Kotlin) | `@GetMapping` and the other mapping annotations, class-level `@RequestMapping`, `@KafkaListener`, `@RabbitListener`, `@JmsListener`, `@Scheduled` | Injected fields (constructor or field injection), interface to implementation, JPA repositories to tables, Feign clients, `RestTemplate`/`WebClient`, `KafkaTemplate`, `JdbcTemplate` |
| React | React Router v5 and v6 (`<Route>` with `element`, `component`, `render` or child components; `createBrowserRouter`; wrappers like `<RequireAuth>` are skipped to find the real page; `lazy`/`Loadable` imports; import aliases from jsconfig/tsconfig `baseUrl`/`paths`, webpack/vite/craco `alias`), Next.js `pages/` and `app/` routes and API routes | Page to the components it renders, hooks and API modules, then to `fetch`/`axios` calls with their URLs |
| Go | gin, echo, chi, gorilla/mux, fiber and `net/http` (including Go 1.22 `"GET /path"` patterns), route groups and mounted routers | Handler to service to repository through struct fields and interfaces, SQL tables, GORM models, outbound HTTP, Kafka topics |
| Terraform | Root stacks (where you run plan/apply), reusable modules, API Gateway routes, load balancer path rules | Module calls and their inputs, references between resources, local modules and registry modules |

When a URL is built inside a helper function (for example `pollingServiceCaller(relativePath)` in React,
`n.post(ctx, path)` in Go, or `get(path)` in a Spring class), the flow follows each call to that
helper and shows the real path, such as `GET {API_BASE}/events/api/v1/topics via pollingServiceCaller()`.
In React this also works when the helper builds the URL in a local variable first, takes an
object parameter (`{ relativePath }`), is a default export or an object method (`api.request()`),
or is called with a constant such as `ENDPOINTS.LIST`.

Environment information comes from: `application*.yml/.properties` (including Spring
profiles), `.env*`, `values*.yaml`, `config*.yaml/json/toml`, files under `config/`, `deploy/`,
`k8s/`, `helm/` and similar folders, Terraform `*.tfvars` and `backend*.hcl`,
one-folder-per-environment Terraform layouts, maps chosen by `terraform.workspace`, the
`.gitlab-ci.yml` pipeline (environment blocks, stage and job names such as `review_deploy` or
`deploy:app:review`, variables, component inputs), `package.json` scripts, dev-server proxy
settings (webpack, vite and similar), Makefiles, Gradle `bootRun` settings and Maven profiles.

## Limits

- It reads code, it does not run it. In exact mode the compiler resolves every call in the
  project's own code; calls wired at runtime (reflection, generated clients, WebFlux router
  functions) may still not appear in a flow. Without exact mode some calls may be missing; the
  report says which mode was used.
- A URL built from a variable shows the variable name, not its runtime value.
- GraphQL and gRPC services are not listed as entry points yet.
- Jobs that come from CI/CD components, remote includes or other projects are not in the
  repository, so the Pipeline tab shows only their names (from `needs`) and the inputs passed in.
- Only GitLab CI is read (not GitHub Actions or Jenkins yet).
- For Terraform, the report shows what the code declares, not what is deployed (that lives in
  the remote state). Terragrunt is not supported yet.

## Examples

`examples/` holds small sample projects used to test the tool: a Spring Boot service, two React
apps (`replay-console` has a pipeline that uses a CI/CD component), two Go services (gin with a
helper-heavy `/summary` flow, and chi with gorilla/mux and `net/http`) and a Terraform repo. All names and values in them are made up.
Passwords and tokens are obviously fake and are there to check that the report hides them.

Run all of them at once to check a change:

```bash
python projmap.py examples -o examples-report.html
```
