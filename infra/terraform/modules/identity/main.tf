# Identity: least-privilege Azure RBAC for the VMs' system-assigned managed identities.
# No keys, connection strings or SAS tokens anywhere: the application uses
# DefaultAzureCredential, which picks up the VM identity.
#
# Database VM (SQLite + API + report files; never touches the queues)
#   - Storage Blob Data Reader      on ocr-results (read results to merge, worker heartbeats)
#   - Storage Blob Data Contributor on processing-backups (SQLite backups)
# Leader VM (UI gateway + OCR leader; no database, no report files)
#   - Storage Blob Data Contributor on annual-reports (upload PDF parts)
#   - Storage Blob Data Reader      on ocr-results (check each result before accepting it)
#   - Azure Service Bus Data Sender   on ocr-tasks (publish tasks)
#   - Azure Service Bus Data Receiver on ocr-results (notifications)
#   - Azure Service Bus Data Receiver on ocr-tasks (its dead-letter queue only, for
#     reconciliation; the leader never takes live tasks)
# Each OCR worker
#   - Storage Blob Data Reader      on annual-reports (download PDF parts)
#   - Storage Blob Data Contributor on ocr-results (write results and heartbeats)
#   - Azure Service Bus Data Receiver on ocr-tasks
#   - Azure Service Bus Data Sender   on ocr-results

locals {
  database_assignments = {
    "database-blob-read-results" = {
      scope = var.container_scopes[var.ocr_results_container]
      role  = "Storage Blob Data Reader"
    }
    "database-blob-backups" = {
      scope = var.container_scopes[var.backup_container]
      role  = "Storage Blob Data Contributor"
    }
  }

  leader_assignments = {
    "leader-blob-reports" = {
      scope = var.container_scopes[var.reports_container]
      role  = "Storage Blob Data Contributor"
    }
    "leader-blob-read-results" = {
      scope = var.container_scopes[var.ocr_results_container]
      role  = "Storage Blob Data Reader"
    }
    "leader-sb-send-tasks" = {
      scope = var.tasks_queue_id
      role  = "Azure Service Bus Data Sender"
    }
    "leader-sb-recv-results" = {
      scope = var.results_queue_id
      role  = "Azure Service Bus Data Receiver"
    }
    "leader-sb-recv-tasks-dlq" = {
      scope = var.tasks_queue_id
      role  = "Azure Service Bus Data Receiver"
    }
  }

  worker_roles = {
    "blob-read-reports" = {
      scope = var.container_scopes[var.reports_container]
      role  = "Storage Blob Data Reader"
    }
    "blob-write-results" = {
      scope = var.container_scopes[var.ocr_results_container]
      role  = "Storage Blob Data Contributor"
    }
    "sb-recv-tasks" = {
      scope = var.tasks_queue_id
      role  = "Azure Service Bus Data Receiver"
    }
    "sb-send-results" = {
      scope = var.results_queue_id
      role  = "Azure Service Bus Data Sender"
    }
  }

  # keys of worker_principal_ids are known at plan time (ocrvm-01..), values are not
  worker_assignments = merge([
    for worker in var.worker_names : {
      for key, r in local.worker_roles : "${worker}-${key}" => {
        worker = worker
        scope  = r.scope
        role   = r.role
      }
    }
  ]...)
}

resource "azurerm_role_assignment" "database" {
  for_each             = local.database_assignments
  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = var.database_principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "leader" {
  for_each             = local.leader_assignments
  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = var.leader_principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "worker" {
  for_each             = local.worker_assignments
  scope                = each.value.scope
  role_definition_name = each.value.role
  principal_id         = var.worker_principal_ids[each.value.worker]
  principal_type       = "ServicePrincipal"
}

# Optional: operators who run the migration/backup scripts from their own machine
# (az login) need data-plane access too. Off unless ids are given.
resource "azurerm_role_assignment" "operator_blob" {
  for_each             = toset(var.operator_principal_ids)
  scope                = var.storage_account_id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = each.value
}
