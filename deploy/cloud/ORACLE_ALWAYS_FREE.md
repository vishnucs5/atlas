# Oracle Always Free deployment

Use this guide after creating an Oracle Cloud Free Tier account. It provisions
only the VM needed to run ATLAS; Supabase remains the managed PostgreSQL
service.

## VM selection

In the Oracle console, create a compute instance in your **home region** with:

- Image: Ubuntu 24.04 LTS (aarch64)
- Shape: `VM.Standard.A1.Flex`
- Allocation: 1 OCPU and 6 GB RAM
- Boot volume: 47 GB or greater
- Public IPv4 address: enabled

The console must label the chosen shape as **Always Free eligible**. Do not
select a paid shape or increase the allocation above the account's Always Free
limit. Capacity can be temporarily unavailable; retrying another availability
domain is safer than changing to a paid shape.

## Network rules

Create ingress rules for TCP 80 and TCP 443 from `0.0.0.0/0` so Caddy can
serve HTTPS. Restrict TCP 22 to your own public IP range where possible.
Never add public rules for ports 5432, 6379, or 8000.

## VM preparation

Connect with the SSH key selected during instance creation, then install Docker
from the official Docker repository. Clone the ATLAS repository and follow the
Supabase deployment section in `deploy/cloud/README.md`.

Set an IP-derived no-cost hostname in `.env.supabase`, replacing the example
with the VM's actual public IPv4:

```dotenv
ATLAS_DOMAIN=203-0-113-42.sslip.io
ATLAS_CORS_ORIGINS=https://203-0-113-42.sslip.io
```

Finally run:

```sh
bash deploy/cloud/deploy-supabase-vm.sh
```

The command runs `preflight-vm.sh` first. It refuses missing secrets, insecure
secret-file permissions, less than 4 GiB RAM, less than 20 GiB free disk, or an
invalid Compose configuration. Deployment is successful only after the public
HTTPS `/readyz` endpoint responds.

## Free-tier constraints

This is appropriate for personal or low-volume use. Oracle may reclaim idle
Always Free instances under its published policy, and the Supabase Free project
may pause after a week of insufficient database activity. Treat a paid plan and
a domain you control as prerequisites for a production service with availability
requirements.
