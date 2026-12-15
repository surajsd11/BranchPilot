# Picked over Central India (Standard_B2ats_v2 restricted to zone 1 only
# there for this subscription) and East US 2 (matching the Azure OpenAI
# resource's region turned out not to matter -- cross-region LLM calls
# are normal, and most real users are in India, where backend/SSE
# latency actually matters to them). South India has zero restrictions
# on Standard_B2ats_v2 for this Free Account subscription.
variable "location" {
  type    = string
  default = "southindia"
}

variable "resource_group_name" {
  type    = string
  default = "cloudagent-prod-rg"
}

# Free Account 12-months-free VM benefit covers this exact size (AMD,
# 2 vCPU, 4GB) alongside B1s and the ARM B2pts_v2 -- picked over B1s for
# the extra RAM at identical cost, and over B2pts_v2 (ARM) since x86-64
# is the well-trodden path for this stack with no offsetting benefit.
# See claude/deployment-plan.md section 3 for the full reasoning.
variable "vm_size" {
  type    = string
  default = "Standard_B2ats_v2"
}

# The Free Account's 12-month disk allowance only covers 64GB
# Standard/P6 -- Azure's own portal wizard defaults to a 127GB Premium
# disk, which is the actual gotcha this variable exists to avoid.
variable "os_disk_size_gb" {
  type    = number
  default = 64
}

variable "admin_username" {
  type    = string
  default = "azureuser"
}

variable "ssh_public_key_path" {
  type    = string
  default = "~/.ssh/id_rsa.pub"
}

# Restricts inbound SSH (NSG rule in main.tf) to this one IP -- your
# current public IP, not 0.0.0.0/0. No default on purpose: this repo is
# public, and a real IP shouldn't sit in committed source. Supply it via
# a local terraform.tfvars (gitignored, see infra/azure/terraform.tfvars.example)
# or `-var="ssh_source_address_prefix=x.x.x.x/32"`. Re-apply with an
# updated value if your IP changes and SSH stops connecting.
variable "ssh_source_address_prefix" {
  type = string
}

# Must be globally unique across all of Azure within the region -- if
# `terraform apply` fails on the public IP resource with a name conflict,
# change this and re-apply.
variable "dns_label" {
  type    = string
  default = "cloudagent-steve"
}
