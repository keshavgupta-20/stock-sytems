# Monitoring: Log Analytics, platform diagnostics, Azure Monitor Agent with one data
# collection rule for the Linux VMs (all regions), metric alerts and a resource-group budget.

resource "azurerm_log_analytics_workspace" "this" {
  name                = "${var.name_prefix}-law"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "PerGB2018"
  retention_in_days   = var.log_retention_days
  daily_quota_gb      = var.log_daily_quota_gb
  tags                = var.tags
}

# ---------------------------------------------------------------- platform diagnostics
resource "azurerm_monitor_diagnostic_setting" "blob" {
  name                       = "to-law"
  target_resource_id         = "${var.storage_account_id}/blobServices/default"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.this.id

  enabled_log {
    category = "StorageWrite"
  }
  enabled_log {
    category = "StorageDelete"
  }
  enabled_metric {
    category = "Transaction"
  }
}

resource "azurerm_monitor_diagnostic_setting" "servicebus" {
  name                       = "to-law"
  target_resource_id         = var.servicebus_namespace_id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.this.id

  enabled_log {
    category = "OperationalLogs"
  }
  enabled_metric {
    category = "AllMetrics"
  }
}

# ---------------------------------------------------------------- Azure Monitor Agent
resource "azurerm_monitor_data_collection_rule" "linux" {
  name                = "${var.name_prefix}-dcr-linux"
  location            = var.location
  resource_group_name = var.resource_group_name
  kind                = "Linux"
  tags                = var.tags

  destinations {
    log_analytics {
      workspace_resource_id = azurerm_log_analytics_workspace.this.id
      name                  = "law"
    }
  }

  data_flow {
    streams      = ["Microsoft-Syslog", "Microsoft-Perf"]
    destinations = ["law"]
  }

  data_sources {
    syslog {
      name           = "syslog"
      facility_names = ["daemon", "syslog", "user", "kern"]
      log_levels     = ["Warning", "Error", "Critical", "Alert", "Emergency", "Notice", "Info"]
      streams        = ["Microsoft-Syslog"]
    }
    performance_counter {
      name                          = "perf"
      streams                       = ["Microsoft-Perf"]
      sampling_frequency_in_seconds = 60
      counter_specifiers = [
        "Processor(*)\\% Processor Time",
        "Memory(*)\\% Used Memory",
        "Logical Disk(*)\\% Used Space",
      ]
    }
  }
}

resource "azurerm_virtual_machine_extension" "ama_linux" {
  for_each                   = toset(var.vm_names)
  name                       = "AzureMonitorLinuxAgent"
  virtual_machine_id         = var.vm_ids[each.key]
  publisher                  = "Microsoft.Azure.Monitor"
  type                       = "AzureMonitorLinuxAgent"
  type_handler_version       = "1.0"
  auto_upgrade_minor_version = true
  automatic_upgrade_enabled  = true
  tags                       = var.tags
}

resource "azurerm_monitor_data_collection_rule_association" "linux" {
  for_each                = toset(var.vm_names)
  name                    = "dcr-linux"
  target_resource_id      = var.vm_ids[each.key]
  data_collection_rule_id = azurerm_monitor_data_collection_rule.linux.id
  depends_on              = [azurerm_virtual_machine_extension.ama_linux]
}

# ---------------------------------------------------------------- alerts
resource "azurerm_monitor_action_group" "email" {
  count               = length(var.alert_emails) > 0 ? 1 : 0
  name                = "${var.name_prefix}-ag"
  resource_group_name = var.resource_group_name
  short_name          = "stocksect"
  tags                = var.tags

  dynamic "email_receiver" {
    for_each = var.alert_emails
    content {
      name                    = "email-${email_receiver.key}"
      email_address           = email_receiver.value
      use_common_alert_schema = true
    }
  }
}

locals {
  action_group_ids = azurerm_monitor_action_group.email[*].id
}

resource "azurerm_monitor_metric_alert" "tasks_dead_lettered" {
  name                = "${var.name_prefix}-ocr-tasks-deadlettered"
  resource_group_name = var.resource_group_name
  scopes              = [var.servicebus_namespace_id]
  description         = "OCR tasks reached the dead-letter queue: run `python cli.py ocr status` on the database VM."
  severity            = 2
  frequency           = "PT5M"
  window_size         = "PT15M"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.ServiceBus/namespaces"
    metric_name      = "DeadletteredMessages"
    aggregation      = "Maximum"
    operator         = "GreaterThan"
    threshold        = 0
    dimension {
      name     = "EntityName"
      operator = "Include"
      values   = [var.tasks_queue_name]
    }
  }

  dynamic "action" {
    for_each = local.action_group_ids
    content {
      action_group_id = action.value
    }
  }
}

resource "azurerm_monitor_metric_alert" "tasks_backlog" {
  name                = "${var.name_prefix}-ocr-tasks-backlog"
  resource_group_name = var.resource_group_name
  scopes              = [var.servicebus_namespace_id]
  description         = "OCR task backlog stayed high: workers may be stopped or unhealthy."
  severity            = 3
  frequency           = "PT15M"
  window_size         = "PT1H"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.ServiceBus/namespaces"
    metric_name      = "ActiveMessages"
    aggregation      = "Minimum"
    operator         = "GreaterThan"
    threshold        = var.backlog_alert_threshold
    dimension {
      name     = "EntityName"
      operator = "Include"
      values   = [var.tasks_queue_name]
    }
  }

  dynamic "action" {
    for_each = local.action_group_ids
    content {
      action_group_id = action.value
    }
  }
}

resource "azurerm_monitor_metric_alert" "vm_unavailable" {
  for_each            = toset(var.vm_names)
  name                = "${var.name_prefix}-vm-unavailable-${each.key}"
  resource_group_name = var.resource_group_name
  scopes              = [var.vm_ids[each.key]]
  description         = "VM availability dropped (expected while the VM is deliberately deallocated)."
  severity            = 2
  frequency           = "PT5M"
  window_size         = "PT15M"
  enabled             = var.vm_availability_alerts_enabled
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.Compute/virtualMachines"
    metric_name      = "VmAvailabilityMetric"
    aggregation      = "Average"
    operator         = "LessThan"
    threshold        = 1
  }

  dynamic "action" {
    for_each = local.action_group_ids
    content {
      action_group_id = action.value
    }
  }
}

resource "azurerm_monitor_metric_alert" "database_cpu" {
  name                = "${var.name_prefix}-database-cpu-high"
  resource_group_name = var.resource_group_name
  scopes              = [var.vm_ids[var.database_vm_name]]
  description         = "Database VM CPU above 90% for 30 minutes."
  severity            = 3
  frequency           = "PT5M"
  window_size         = "PT30M"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.Compute/virtualMachines"
    metric_name      = "Percentage CPU"
    aggregation      = "Average"
    operator         = "GreaterThan"
    threshold        = 90
  }

  dynamic "action" {
    for_each = local.action_group_ids
    content {
      action_group_id = action.value
    }
  }
}

resource "azurerm_monitor_metric_alert" "storage_capacity" {
  name                = "${var.name_prefix}-storage-capacity"
  resource_group_name = var.resource_group_name
  scopes              = [var.storage_account_id]
  description         = "Blob storage above the expected size: check lifecycle rules and cleanup."
  severity            = 3
  frequency           = "PT1H"
  window_size         = "PT6H"
  tags                = var.tags

  criteria {
    metric_namespace = "Microsoft.Storage/storageAccounts"
    metric_name      = "UsedCapacity"
    aggregation      = "Average"
    operator         = "GreaterThan"
    threshold        = var.storage_capacity_alert_bytes
  }

  dynamic "action" {
    for_each = local.action_group_ids
    content {
      action_group_id = action.value
    }
  }
}

# ---------------------------------------------------------------- budget
resource "azurerm_consumption_budget_resource_group" "this" {
  count             = var.monthly_budget_amount > 0 ? 1 : 0
  name              = "${var.name_prefix}-budget"
  resource_group_id = var.resource_group_id
  amount            = var.monthly_budget_amount
  time_grain        = "Monthly"

  time_period {
    start_date = var.budget_start_date
  }

  dynamic "notification" {
    for_each = length(var.alert_emails) > 0 ? [50, 80, 100] : []
    content {
      enabled        = true
      threshold      = notification.value
      operator       = "GreaterThanOrEqualTo"
      threshold_type = "Actual"
      contact_emails = var.alert_emails
    }
  }

  dynamic "notification" {
    for_each = length(var.alert_emails) > 0 ? [100] : []
    content {
      enabled        = true
      threshold      = notification.value
      operator       = "GreaterThanOrEqualTo"
      threshold_type = "Forecasted"
      contact_emails = var.alert_emails
    }
  }

  lifecycle {
    ignore_changes = [time_period] # start_date must not move on every plan
  }
}
