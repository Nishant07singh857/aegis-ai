# NOT IMPLEMENTED — deliberate fail-fast stub (Phase 45 audit).
# This directory used to hold 1-line placeholder comments, which
# Terraform happily "applies" as an empty configuration — a silent
# no-op that looks like provisioned infrastructure. Until real
# resources are written, plan/apply must fail loudly.
terraform {
  required_version = ">= 1.5"
}

# NOTE: a check-block assert would only WARN on failure, so use a
# resource precondition — that is a hard plan/apply error.
resource "terraform_data" "not_implemented" {
  lifecycle {
    precondition {
      condition     = false
      error_message = "infrastructure/docker/terraform is not implemented — no resources are defined. Deploy with docker compose (see infrastructure/docker/docker-compose.prod.yml)."
    }
  }
}
