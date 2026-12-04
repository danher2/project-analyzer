# projmap

Map a project before you work on it. `projmap.py` reads a **Spring Boot**, **React**, **Go** or
**Terraform** project and writes one HTML page that explains it: what it is, every endpoint or
route, how each request flows through the code, and how the environments (review, test, prod)
differ.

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
| Overview | What each project is (description, README summary), its stack and versions, ports, context path, and a clickable architecture diagram |
| Entry points | Every REST endpoint, UI route, Kafka/Rabbit listener, scheduled job, Terraform stack and module, searchable and exportable as Markdown |
| Flows | One diagram per entry point, for example `POST /api/v1/orders -> OrderController.create() -> OrderServiceImpl.create() -> OrderRepository.save() -> orders (table)` |
| Environments | Each environment side by side: URLs, hosts, context paths, ports, topics, sizing, deploy URLs from `.gitlab-ci.yml`, and the environment variables the project needs. Secrets are hidden |
| Dependencies | Declared libraries, providers and modules with versions |
| Copilot prompt | A ready-made prompt with the extracted facts, for a plain-English summary of what the app does |

### Drill-down

1. In **Overview**, click a box (a controller, page or Terraform stack) to open its flow.
2. In a flow, click a box to see where it is coded: file and line with a copy button, a code
   preview, what calls it, what it calls, and every entry point that reaches it.
3. In Terraform flows, click a module's code box (for example `modules/app`) to open what that
   module creates. Breadcrumbs take you back.

Each flow can be copied as a Mermaid diagram, which GitLab and GitHub render in Markdown.

## What it understands

| Stack | Entry points | Flow tracing |
| --- | --- | --- |
| Spring Boot (Java, Kotlin) | `@GetMapping` and the other mapping annotations, class-level `@RequestMapping`, `@KafkaListener`, `@RabbitListener`, `@JmsListener`, `@Scheduled` | Injected fields (constructor or field injection), interface to implementation, JPA repositories to tables, Feign clients, `RestTemplate`/`WebClient`, `KafkaTemplate`, `JdbcTemplate` |
| React | React Router (`<Route>` and `createBrowserRouter`), Next.js `pages/` and `app/` routes and API routes | Page to hooks, components and API modules, then to `fetch`/`axios` calls with their URLs |
| Go | gin, echo, chi, gorilla/mux, fiber and `net/http` (including Go 1.22 `"GET /path"` patterns), route groups and mounted routers | Handler to service to repository through struct fields and interfaces, SQL tables, GORM models, outbound HTTP, Kafka topics |
| Terraform | Root stacks (where you run plan/apply), reusable modules, API Gateway routes, load balancer path rules | Module calls and their inputs, references between resources, local modules and registry modules |

Environment files it reads: `application*.yml/.properties` (including Spring profiles),
`.env*`, `values*.yaml`, `config*.yaml/json/toml`, files under `config/`, `deploy/`, `k8s/`,
`helm/` and similar folders, Terraform `*.tfvars` and `backend*.hcl`, one-folder-per-environment
Terraform layouts, maps chosen by `terraform.workspace`, and the `environment:` blocks of
`.gitlab-ci.yml`.

## Limits

- It reads code statically. Calls wired at runtime (reflection, generated clients, dynamic
  dependency injection, WebFlux router functions) may not appear in a flow. The page says so
  when a flow stops at the handler.
- A URL built from a variable shows the variable name, not its runtime value.
- GraphQL and gRPC services are not listed as entry points yet.
- For Terraform, the report shows what the code declares, not what is deployed (that lives in
  the remote state). Terragrunt is not supported yet.

## Examples

`examples/` holds small sample projects used to test the tool: a Spring Boot service, a React
app, two Go services (gin, and chi with gorilla/mux and `net/http`) and a Terraform repo. All
values in them are made up. Passwords and tokens are obviously fake and are there to check that
the report hides them.

Run all of them at once to check a change:

```bash
python projmap.py examples -o examples-report.html
```
