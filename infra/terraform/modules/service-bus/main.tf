# Service Bus: ocr-tasks (coordinator -> workers) and ocr-results (workers -> coordinator).
# Peek-Lock is a client setting; here: lock duration, delivery count before dead-lettering,
# TTL with dead-lettering on expiry. Local (SAS key) auth is disabled: Entra ID only.
#
# Duplicate detection is OFF on purpose: the coordinator republishes a task with the same
# message id after an outage or when it went quiet, and duplicate detection would silently
# drop that republish. Duplicates are made harmless by the application instead (idempotency
# key per task, result blob checked before any OCR, duplicate notifications acknowledged).
#
# Private endpoints for Service Bus exist only in the Premium tier; with the Standard
# baseline the namespace stays on its public endpoint, reachable only with an Entra token
# that has a Data Sender/Receiver role on the queue.

resource "azurerm_servicebus_namespace" "this" {
  name                          = var.namespace_name
  location                      = var.location
  resource_group_name           = var.resource_group_name
  sku                           = var.sku
  capacity                      = var.sku == "Premium" ? var.premium_capacity : 0
  premium_messaging_partitions  = var.sku == "Premium" ? 1 : 0
  local_auth_enabled            = false
  minimum_tls_version           = "1.2"
  public_network_access_enabled = var.sku == "Premium" && var.enable_private_endpoint ? var.public_network_access_enabled : true
  tags                          = var.tags
}

resource "azurerm_servicebus_queue" "tasks" {
  name                                 = var.tasks_queue_name
  namespace_id                         = azurerm_servicebus_namespace.this.id
  lock_duration                        = var.tasks_lock_duration
  max_delivery_count                   = var.tasks_max_delivery_count
  default_message_ttl                  = var.message_ttl
  dead_lettering_on_message_expiration = true
  requires_duplicate_detection         = false
  requires_session                     = false
  partitioning_enabled                 = false
}

resource "azurerm_servicebus_queue" "results" {
  name                                 = var.results_queue_name
  namespace_id                         = azurerm_servicebus_namespace.this.id
  lock_duration                        = "PT1M"
  max_delivery_count                   = var.results_max_delivery_count
  default_message_ttl                  = var.message_ttl
  dead_lettering_on_message_expiration = true
  requires_duplicate_detection         = false
  requires_session                     = false
  partitioning_enabled                 = false
}

resource "azurerm_private_endpoint" "servicebus" {
  count               = var.sku == "Premium" && var.enable_private_endpoint ? 1 : 0
  name                = "${var.name_prefix}-pe-servicebus"
  location            = var.location
  resource_group_name = var.resource_group_name
  subnet_id           = var.private_endpoint_subnet_id
  tags                = var.tags

  private_service_connection {
    name                           = "servicebus"
    private_connection_resource_id = azurerm_servicebus_namespace.this.id
    subresource_names              = ["namespace"]
    is_manual_connection           = false
  }

  private_dns_zone_group {
    name                 = "servicebus"
    private_dns_zone_ids = [var.servicebus_private_dns_zone_id]
  }
}
