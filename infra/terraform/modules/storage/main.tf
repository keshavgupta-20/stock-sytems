# Storage: one private account with three containers.
#   annual-reports      source PDF parts (coordinator writes, workers read)
#   ocr-results         per-task OCR result JSON + worker heartbeats (workers write)
#   processing-backups  SQLite backups and important artefacts (coordinator only)
# Shared keys are disabled: every client authenticates with Entra ID (managed identity).
# The account is protected from `terraform destroy` (prevent_destroy); see README for the
# controlled removal procedure.

resource "azurerm_storage_account" "this" {
  name                     = var.account_name
  resource_group_name      = var.resource_group_name
  location                 = var.location
  account_kind             = "StorageV2"
  account_tier             = "Standard"
  account_replication_type = var.replication_type
  access_tier              = "Hot"

  https_traffic_only_enabled      = true
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
  shared_access_key_enabled       = false # Entra ID only: no account keys, no SAS
  default_to_oauth_authentication = true
  public_network_access_enabled   = var.public_network_access_enabled

  blob_properties {
    versioning_enabled = true
    delete_retention_policy {
      days = var.soft_delete_days
    }
    container_delete_retention_policy {
      days = var.soft_delete_days
    }
  }

  # with private endpoints the public endpoint can be closed (public_network_access_enabled
  # = false); network_rules then only matter for trusted Azure services
  network_rules {
    default_action = var.public_network_access_enabled ? "Allow" : "Deny"
    bypass         = ["AzureServices"]
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = false
  }
}

resource "azurerm_storage_container" "this" {
  for_each              = toset(var.containers)
  name                  = each.value
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

# OCR result JSON is only needed until it is merged into the coordinator's cache; source PDF
# parts until the report is extracted. Backups are kept (no rule).
resource "azurerm_storage_management_policy" "this" {
  storage_account_id = azurerm_storage_account.this.id

  rule {
    name    = "expire-ocr-results"
    enabled = var.ocr_results_retention_days > 0
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["${var.ocr_results_container}/"]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = max(var.ocr_results_retention_days, 1)
      }
      version { # worker heartbeats are rewritten every 30 s: keep their old versions briefly
        delete_after_days_since_creation = 1
      }
    }
  }

  rule {
    name    = "expire-source-pdfs"
    enabled = var.reports_retention_days > 0
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["${var.reports_container}/"]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = max(var.reports_retention_days, 1)
      }
      version {
        delete_after_days_since_creation = 7
      }
    }
  }
}

resource "azurerm_private_endpoint" "blob" {
  count               = var.enable_private_endpoint ? 1 : 0
  name                = "${var.name_prefix}-pe-blob"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "blob"
    private_connection_resource_id = azurerm_storage_account.this.id
    subresource_names              = ["blob"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "blob"
    private_dns_zone_ids = [var.blob_private_dns_zone_id]
  }
}
