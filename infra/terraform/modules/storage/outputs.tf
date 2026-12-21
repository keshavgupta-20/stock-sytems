output "account_id" {
  value = azurerm_storage_account.this.id
}

output "account_name" {
  value = azurerm_storage_account.this.name
}

output "blob_endpoint" {
  description = "config.yaml azure.storage_account_url / AZURE_STORAGE_ACCOUNT_URL"
  value       = azurerm_storage_account.this.primary_blob_endpoint
}

output "container_names" {
  value = [for c in azurerm_storage_container.this : c.name]
}

output "container_scopes" {
  description = "Map container name -> Azure RBAC scope of the container."
  value = {
    for name, c in azurerm_storage_container.this :
    name => "${azurerm_storage_account.this.id}/blobServices/default/containers/${c.name}"
  }
}
