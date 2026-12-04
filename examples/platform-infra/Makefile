plan-review:
	terraform -chdir=envs/review plan

plan-prod:
	terraform -chdir=envs/prod plan

monitoring-prod:
	terraform -chdir=stacks/monitoring init -backend-config=backend-prod.hcl
	terraform -chdir=stacks/monitoring plan -var-file=prod.tfvars
