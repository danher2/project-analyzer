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

## Usage

```bash
python projmap.py                      # scan the current folder
python projmap.py path/to/project      # scan another folder
python projmap.py . -o map.html        # choose the output file
python projmap.py . --json map.json    # also write the raw data as JSON
python projmap.py . --open             # open the report when done
```

The terminal shows each step as it runs. The report is written as `projmap-<project>.html`
unless you pass `-o`.

A folder that holds several projects (for example a backend, a frontend and an `infra/` folder)
is scanned in one run, and all of them appear in the same report.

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
  functions next to their caller (`toDto()`), shared utility code (packages,
  modules or classes named util, helpers, common, logging…) and functions called from many places.
  "Show helper functions" brings them back.
- **Shared end boxes are repeated:** when the same box (an HTTP call, a utility function) is
  called from different depths, it is drawn next to each caller with a dashed border instead of
  one box with long lines across the whole diagram.
- **Focus:** clicking a box highlights only its path (what leads to it and what it reaches) and
  fades the rest. Click empty space to clear.
- **Full screen:** the "Full screen" button above every diagram opens it over the whole window
  (Esc closes it). Drag empty space to move around; + / − / fit zoom.
- **Request builders:** when a helper like `BuildRequest(method, url)` sends the HTTP call, the
  method and URL come from each caller, so every client function shows its own call
  (`HTTP GET {BaseURL}/accounts`) instead of one shared box.

The **Flow size** column on Entry points counts the boxes in each flow, for example
"23 + 8 helpers".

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
| React | React Router (`<Route>` and `createBrowserRouter`), Next.js `pages/` and `app/` routes and API routes | Page to the components it renders, hooks and API modules, then to `fetch`/`axios` calls with their URLs |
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

- It reads code statically. Calls wired at runtime (reflection, generated clients, dynamic
  dependency injection, WebFlux router functions) may not appear in a flow. The page says so
  when a flow stops at the handler.
- A URL built from a variable shows the variable name, not its runtime value.
- GraphQL and gRPC services are not listed as entry points yet.
- Jobs that come from CI/CD components, remote includes or other projects are not in the
  repository, so the Pipeline tab shows only their names (from `needs`) and the inputs passed in.
- Only GitLab CI is read (not GitHub Actions or Jenkins yet).
- For Terraform, the report shows what the code declares, not what is deployed (that lives in
  the remote state). Terragrunt is not supported yet.

## Examples

`examples/` holds small sample projects used to test the tool: a Spring Boot service, two React
apps (`replay-console` has a pipeline that uses a CI/CD component), two Go services (gin, and chi
with gorilla/mux and `net/http`) and a Terraform repo. All names and values in them are made up.
Passwords and tokens are obviously fake and are there to check that the report hides them.

Run all of them at once to check a change:

```bash
python projmap.py examples -o examples-report.html
```
