output "vnet_id" {
  value = azurerm_virtual_network.this.id
}

output "vnet_name" {
  value = azurerm_virtual_network.this.name
}

output "leader_subnet_id" {
  value = azurerm_subnet.leader.id
}

output "database_subnet_id" {
  value = azurerm_subnet.database.id
}

output "resource_group_name" {
  value = var.resource_group_name
}

output "bastion_subnet_cidr" {
  description = "Source allowed for SSH in the worker VNets too."
  value       = var.enable_bastion ? var.bastion_subnet_cidr : null
}

output "private_endpoint_subnet_id" {
  value = azurerm_subnet.private_endpoints.id
}

output "bastion_name" {
  value = var.enable_bastion ? azurerm_bastion_host.this[0].name : null
}

output "nat_public_ip" {
  description = "Outbound address of the VMs (for allow-lists of external sites, if any)."
  value       = var.enable_nat_gateway ? azurerm_public_ip.nat[0].ip_address : null
}

output "private_dns_zone_ids" {
  description = "Map blob / servicebus -> private DNS zone id (empty without private endpoints)."
  value       = { for k, z in azurerm_private_dns_zone.this : k => z.id }
}

output "private_dns_zone_names" {
  description = "Map blob / servicebus -> private DNS zone name (linked to the spokes too)."
  value       = { for k, z in azurerm_private_dns_zone.this : k => z.name }
}
