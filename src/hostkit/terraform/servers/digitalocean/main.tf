# One server on DigitalOcean for the platform kit — the adapter
# platform/ops/rebuild.sh uses (`--create digitalocean`). Every provider
# adapter has the same inputs (name, size, region, SSH keys) and outputs (ip,
# user, port); everything after the machine exists is provider-agnostic
# (platform/ansible/bootstrap.yml onwards).
#
# One Terraform workspace per server name, so several servers share this
# folder: terraform workspace select -or-create <name>. The API token comes
# from DIGITALOCEAN_TOKEN. The machine gets only the SSH keys; Ansible does
# the rest (no cloud-init).

terraform {
  required_version = ">= 1.6"
  required_providers {
    digitalocean = {
      source  = "digitalocean/digitalocean"
      version = "2.37.0"
    }
  }
}

provider "digitalocean" {}

variable "name" {
  description = "Droplet name (also the Terraform workspace)"
  type        = string
}

variable "size" {
  description = "Droplet size slug (doctl compute size list)"
  type        = string
  default     = "s-2vcpu-4gb"
}

variable "region" {
  description = "Region slug"
  type        = string
  default     = "fra1"
}

variable "ssh_key_fingerprints" {
  description = "Fingerprints of SSH keys already in the DigitalOcean account; they get root login"
  type        = list(string)
}

variable "tags" {
  description = "Droplet tags (kit-ephemeral marks throwaway servers for test-server.sh sweep)"
  type        = list(string)
  default     = []
}

resource "digitalocean_droplet" "server" {
  name       = var.name
  image      = "ubuntu-24-04-x64" # the server contract: Ubuntu 24.04, amd64
  size       = var.size
  region     = var.region
  ssh_keys   = var.ssh_key_fingerprints
  tags       = var.tags
  ipv6       = false
  monitoring = false
}

output "ip" {
  value = digitalocean_droplet.server.ipv4_address
}

output "user" {
  value = "root"
}

output "port" {
  value = 22
}
