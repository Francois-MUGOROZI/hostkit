# DigitalOcean adapter

Creates one Ubuntu 24.04 droplet with the given SSH keys and nothing else.
`platform/ops/rebuild.sh --create digitalocean` drives it; by hand:

```bash
export DIGITALOCEAN_TOKEN=...   # rebuild.sh needs KIT_DO_CONTEXT=<doctl context> instead, and reads the token from it
terraform init
terraform workspace select -or-create <name>
terraform apply -var name=<name> -var size=s-4vcpu-8gb -var region=fra1 \
  -var 'ssh_key_fingerprints=["aa:bb:…"]'
terraform output -raw ip
terraform destroy -var name=<name> -var 'ssh_key_fingerprints=[]'   # when done
```

State is local, one workspace per server (`terraform.tfstate.d/<name>/`,
git-ignored). Another provider = another folder here with the same inputs and
outputs.
