# DigitalOcean adapter

Creates one Ubuntu 24.04 droplet with the given SSH keys and nothing else.
`hostkit rebuild <server-folder> --create digitalocean` drives it.

The state is local and kept beside the server folder, in
`<server-folder>/.hostkit/terraform/` (git must ignore `.hostkit/`; `--create`
stops when it would not). Each server has its own state; nothing is stored in
hostkit's install folder. `--create` copies `main.tf` there, refreshes the
state first (a machine deleted elsewhere is forgotten) and refuses while the
state still holds a machine: use `--address <ip>` to rebuild it in place, or
`--replace` to destroy and recreate it.

By hand, from that folder:

```bash
cd <server-folder>/.hostkit/terraform
export DIGITALOCEAN_TOKEN=...   # hostkit rebuild needs HOSTKIT_DO_CONTEXT=<doctl context> instead, and reads the token from it
terraform init
terraform apply -var name=<name> -var size=s-4vcpu-8gb -var region=fra1 \
  -var 'ssh_key_fingerprints=["aa:bb:…"]'
terraform output -raw ip
terraform destroy -var name=<name> -var 'ssh_key_fingerprints=[]'   # when done
```

Another provider = another folder here with the same inputs (name, size,
region, SSH keys) and outputs (ip, user, port).
