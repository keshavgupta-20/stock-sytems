# No secrets here: no passwords, keys, connection strings or SAS tokens.

output "resource_group_name" {
  value = azurerm_resource_group.this.name
}

output "storage_account_url" {
  description = "AZURE_STORAGE_ACCOUNT_URL"
  value       = module.storage.blob_endpoint
}

output "service_bus_namespace" {
  description = "AZURE_SERVICEBUS_NAMESPACE"
  value       = module.service_bus.namespace_fqdn
}

output "bastion_name" {
  value = module.networking.bastion_name
}

output "vms" {
  description = "Azure VM name and private IP per role."
  value = merge(
    { leader = { name = module.leader_vm.name, private_ip = module.leader_vm.private_ip, location = var.location } },
    { database = { name = module.database_vm.name, private_ip = module.database_vm.private_ip, location = var.location } },
    { for k, vm in module.worker_vm : k => { name = vm.name, private_ip = vm.private_ip, location = var.workers[k].location } },
  )
}

output "database_api_url" {
  description = "STOCKSECTORS_DATABASE_API on the leader VM."
  value       = "http://${local.database_private_ip}:${var.database_api_port}"
}

output "nat_public_ips" {
  value = merge({ (var.location) = module.networking.nat_public_ip },
  { for k, s in module.spoke : var.workers[k].location => s.nat_public_ip })
}

output "log_analytics_workspace" {
  value = module.monitoring.log_analytics_workspace_name
}

output "role_assignments" {
  value = module.identity.role_assignments
}

output "app_environment" {
  description = "Values for the install scripts (no secrets)."
  value = {
    AZURE_STORAGE_ACCOUNT_URL  = module.storage.blob_endpoint
    AZURE_SERVICEBUS_NAMESPACE = module.service_bus.namespace_fqdn
    STOCKSECTORS_DATABASE_API  = "http://${local.database_private_ip}:${var.database_api_port}"
    STOCKSECTORS_LEADER_IPS    = local.leader_private_ip
  }
}
