
provider "azurerm" {
  subscription_id = var.subscription_id

  # Prevent Terraform from automatically registering all Azure providers.
  resource_provider_registrations = "none"

  # Blob containers are managed through Entra ID: shared keys are disabled.
  storage_use_azuread = true

  features {
    resource_group {
      # Refuse to delete a resource group containing unmanaged resources.
      prevent_deletion_if_contains_resources = true
    }

    virtual_machine {
      delete_os_disk_on_deletion     = true
      skip_shutdown_and_force_delete = false
    }
  }
}
