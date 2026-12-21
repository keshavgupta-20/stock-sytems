output "namespace_id" {
  value = azurerm_servicebus_namespace.this.id
}

output "namespace_name" {
  value = azurerm_servicebus_namespace.this.name
}

output "namespace_fqdn" {
  description = "config.yaml azure.service_bus_namespace / AZURE_SERVICEBUS_NAMESPACE"
  value       = "${azurerm_servicebus_namespace.this.name}.servicebus.windows.net"
}

output "tasks_queue_id" {
  value = azurerm_servicebus_queue.tasks.id
}

output "results_queue_id" {
  value = azurerm_servicebus_queue.results.id
}

output "tasks_queue_name" {
  value = azurerm_servicebus_queue.tasks.name
}

output "results_queue_name" {
  value = azurerm_servicebus_queue.results.name
}
