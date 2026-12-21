output "vnet_id" {
  value = azurerm_virtual_network.this.id
}

output "worker_subnet_id" {
  value = azurerm_subnet.workers.id
}

output "nat_public_ip" {
  value = var.enable_nat_gateway ? azurerm_public_ip.nat[0].ip_address : null
}
