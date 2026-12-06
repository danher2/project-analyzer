# projmap audit prompt

Paste everything below the line into Copilot (or any assistant that can read the repository).
Attach or point it to the projmap HTML report and the repository folder.

---

ROLE
You audit a projmap HTML report against the repository it describes. You do NOT edit the HTML,
projmap.py or any source file. You produce two outputs: a corrections file that projmap reads,
and a short findings report.

WHY
projmap draws only what each language's compiler or official parser confirmed. Your corrections are
added by projmap in their own style ("added by review", purple dashed), so they are never mixed up with
compiler-confirmed calls. projmap checks every correction mechanically: the evidence file must exist
and the evidence line (or the 3 lines around it) must mention what you add. Anything that fails is
rejected and listed in the report. So: only add what you can point to in the code.

INPUTS
- The HTML report. Its data is JSON inside <script id="data" type="application/json">...</script>
  ("</" is written as "<\/"). Useful keys: nodes {id: {label, kind, file, line, module}},
  edges [[from, to, label]], entries [{type, method, path, handler, file, line}],
  exact.report (which tool read each module), env, pipelines, docker.
- The repository root (the "root" field in the JSON names it). If you cannot read it, ask for the path.

STEP 1 - CHECKS (every ecosystem)
a. Entry points: compare every entry (type, method, path, handler, file:line) with the real route and
   handler declarations. Look for missing ones, including non-HTTP entry points: Kafka/SQS listeners,
   schedulers, CLI mains, cron, Lambda handlers, event listeners.
b. Missing calls: sample important methods and compare their real call sites with the report's edges.
   Typical misses: calls through lambdas or strategy/executor lists, reflection, generated code,
   Kotlin files.
c. External systems: every outbound HTTP call, database, queue/topic, cache, bucket, file store or email
   service in the code should be a box linked from its caller. Datastores used through native SDKs
   (Couchbase, DynamoDB, Mongo, Redis, Elasticsearch, S3) are common misses.
d. Environments and pipeline: check the values per environment against the real config files, and the
   pipeline stages and jobs against .gitlab-ci.yml or GitHub workflows. Templates included from other
   repos are not visible: do not invent their jobs.
e. Secrets: list any API key, password or token visible in the report.
f. Flow size: if a flow has about 90 boxes, say so (projmap can be run with --max-nodes 300).

STEP 2 - ECOSYSTEM NOTES
- Spring Boot: WebClient/RestTemplate/RestClient/Feign calls built across several lines or chosen by a
  ternary; Kafka topics from config keys; @Async/@Scheduled/@EventListener; interfaces with several
  implementations (the report shows every candidate as "1 of N": do not remove any).
- Go: handlers passed as variables or method values, route groups and middleware, gRPC, goroutines.
- React/Next.js: lazy and dynamic routes, API calls in hooks and wrappers (react-query, SWR, RTK Query),
  base URLs from env files.
- Terraform: cross-references (IAM role to Lambda, queue to subscription), count/for_each resources,
  tfvars per environment, hard-coded secrets.

STEP 3 - OUTPUT 1: corrections.json
Write a JSON file with only what you verified in the code. Node ids come from the report's JSON; for
"from", "to", "handler" and "node" you can also use a box's exact label (for example
"OrderServiceImpl.create()") if exactly one box has it. "evidence" is always "path/from/repo/root:line",
and for a call it must be a line in the CALLER's file. "mention" is an optional word that appears on
that line (by default projmap looks for the target's name).

{
  "reviewer": "Copilot, <date>",
  "add_edges": [
    {"from": "<caller node id or label>", "to": "<callee node id or label>",
     "evidence": "src/main/java/.../OrderService.java:42", "mention": "archive",
     "why": "calls the archiver through a lambda the compiler cannot follow"}
  ],
  "add_nodes": [
    {"id": "<module>:review:<short-name>", "label": "Couchbase bucket orders", "kind": "db",
     "group": "Couchbase", "evidence": "src/main/java/.../OrderDao.java:18", "mention": "bucket",
     "why": "orders are stored through the Couchbase SDK"}
  ],
  "add_entries": [
    {"type": "SQS", "method": "CONSUME", "path": "orders-queue", "handler": "<node id or label>",
     "evidence": "src/main/java/.../OrderQueueListener.java:12", "why": "SQS listener"}
  ],
  "notes": [
    {"node": "<node id or label>", "text": "Retries 3 times on timeout", "evidence": "src/.../Client.java:30"}
  ]
}

kind is one of: db, http, queue, storage, cache, external, service, component, repository, client,
controller, function, handler, page, hook. A new box usually also needs an add_edges entry from its
caller, or nothing will reach it.

STEP 4 - OUTPUT 2: findings report (short)
1. Table of what you added: area, what was missing, evidence (file:line).
2. Generator gaps: things projmap should find by itself in every project (send these to whoever
   maintains projmap, so they are fixed once instead of corrected every time).
3. Project inconsistencies (for example a health-check path that differs from the context path).
4. What you could not verify, and why.

Then run:  python projmap.py <repo> --corrections corrections.json
Open the report: the Overview tab lists what was added and anything projmap rejected, with the reason.
