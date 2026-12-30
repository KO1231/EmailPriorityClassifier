# Terraform owns these parameters. It does not own their contents.
#
# `terraform.tfstate` stores values in plaintext, so a secret passed through a
# Terraform variable ends up in the state file, in every plan output, and in
# whatever CI logs them. These are created holding a placeholder and filled out
# of band:
#
#   uv run epc login                      # writes the Gmail credential
#   aws ssm put-parameter --overwrite \
#     --name /epc/<env>/openai-api-key --type SecureString --value sk-...
#
# The placeholder is written through `value_wo`, a write-only argument, and that
# is what keeps the real value out of state. With the ordinary `value` argument
# it does not stay out: every refresh reads the parameter back, decrypted, into
# state, and `ignore_changes` only hides the difference from the plan. A
# write-only argument is never read back, so the state holds no value at all.
#
# `value_wo_version` is what makes Terraform write. It stays at 1. Raising it
# writes the placeholder over whatever has been filled in since, so the value
# then has to be filled in again. The same goes for changing any other argument
# of these resources, a description included: an update re-sends the value, and
# without a raised version there is none to send, so the apply fails rather than
# overwrite anything. Raise the version in the same change, and refill.
#
# Moving a parameter that already exists from `value` to `value_wo` is such a
# change too: the apply writes the placeholder. Refill straight after, and
# treat the state from before as holding the old values — remove its earlier
# versions from the state bucket and rotate what was in them.

locals {
  prefix = "${var.path_prefix}/${var.environment}"
}

resource "aws_ssm_parameter" "gmail_credentials" {
  name        = "${local.prefix}/gmail-credentials"
  description = "Durable half of the Gmail OAuth credentials. Written by `epc login`."
  type        = "SecureString"

  value_wo         = "placeholder"
  value_wo_version = 1
}

resource "aws_ssm_parameter" "openai_api_key" {
  name        = "${local.prefix}/openai-api-key"
  description = "Scoped to api.responses.write and api.responses.read; model.request is not needed."
  type        = "SecureString"

  value_wo         = "placeholder"
  value_wo_version = 1
}

resource "aws_ssm_parameter" "anthropic_api_key" {
  name        = "${local.prefix}/anthropic-api-key"
  description = "For llm.backend: anthropic. Stays a placeholder otherwise."
  type        = "SecureString"

  value_wo         = "placeholder"
  value_wo_version = 1
}

# The whole of config.yml and policy.yml, injected into the task as
# EPC_CONFIG_YAML and EPC_POLICY_YAML. The image carries neither — the same
# image serves every deployment — and both hold personal rules, so they are
# encrypted like the credentials. Intelligent-Tiering moves a parameter to the
# Advanced tier only if it outgrows Standard's 4 KB.
#
#   aws ssm put-parameter --overwrite --type SecureString --tier Intelligent-Tiering \
#     --name /epc/<env>/config --value file://config.yml
#
# `--tier` matters. A tier is chosen per write, not remembered from creation, so
# a put without it falls back to the account default — Standard, 4 KB — and a
# config copied from config.yml.example is refused. For the same reason the
# tier is ignored below: once a large value moves a parameter to Advanced, AWS
# reports Advanced, and a plan asking for the downgrade would fail.
resource "aws_ssm_parameter" "config" {
  name        = "${local.prefix}/config"
  description = "config.yml, injected as EPC_CONFIG_YAML."
  type        = "SecureString"
  tier        = "Intelligent-Tiering"

  value_wo         = "placeholder"
  value_wo_version = 1

  lifecycle {
    ignore_changes = [tier]
  }
}

resource "aws_ssm_parameter" "policy" {
  name        = "${local.prefix}/policy"
  description = "policy.yml, injected as EPC_POLICY_YAML. May stay empty ({})."
  type        = "SecureString"
  tier        = "Intelligent-Tiering"

  value_wo         = "{}"
  value_wo_version = 1

  lifecycle {
    ignore_changes = [tier]
  }
}

# Thread IDs of mail that keeps failing, and counters. Not secret, and holding
# no content; encrypting it would add a kms:Decrypt to the task role for
# nothing. Written by the task after every run, so changes to its value are
# ignored. It is the one parameter here whose value does reach state, which is
# fine for the same reason it is not encrypted.
resource "aws_ssm_parameter" "state" {
  name        = "${local.prefix}/state"
  description = "Threads that keep failing, so runs stop retrying them."
  type        = "String"
  value       = jsonencode({})

  lifecycle {
    ignore_changes = [value]
  }
}
