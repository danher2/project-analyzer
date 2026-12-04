#!/usr/bin/env bash
# Runs terraform fmt and validate on every stack
for d in envs/*; do terraform -chdir=$d validate; done
