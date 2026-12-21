# environments/batch

Root module for the Stock Sectors batch environment: leader + database VMs, storage,
Service Bus, Bastion and monitoring in Central India; one OCR worker each in South India
and East Asia. See [../../README.md](../../README.md) for prerequisites, remote state, the
plan review checklist and the approval rule. Short version:

```powershell
copy terraform.tfvars.example terraform.tfvars
copy backend.hcl.example backend.hcl
terraform init "-backend-config=backend.hcl"
terraform validate
terraform plan -out tfplan
```

Outputs (no secrets): `vms` (names, private IPs, regions), `app_environment` and
`database_api_url` (values for the install scripts), `bastion_name`, `nat_public_ips`.
